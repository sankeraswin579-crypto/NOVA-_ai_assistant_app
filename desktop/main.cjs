const { app, BrowserWindow, shell, ipcMain, dialog } = require('electron')
const path = require('path')
const { spawn } = require('child_process')
const http = require('http')
const https = require('https')
const fs = require('fs')
const crypto = require('crypto')
const projectAccess = require('./project-access.cjs')
const { assertProjectId, assertTrustedRenderer } = require('./electron-security.cjs')
const { supportsDesktopCodingCapabilities, waitForBackendReady } = require('./backend-startup.cjs')

// Permit isolated development smoke tests without changing a user's normal profile.
// Production launches do not set this variable and keep Electron's standard data path.
if (process.env.NOVA_USER_DATA_DIR) {
  app.setPath('userData', path.resolve(process.env.NOVA_USER_DATA_DIR))
}

let mainWindow
let backendProcess
let backendStartPromise
let selectedProjectRoot
let selectedProjectId
const activeAgentCommands = new Map()
const isDev = !app.isPackaged
const apiPort = process.env.NOVA_API_PORT ? Number.parseInt(process.env.NOVA_API_PORT, 10) : 8765
if (!Number.isInteger(apiPort) || apiPort < 1024 || apiPort > 65535) {
  throw new Error('NOVA_API_PORT must be a valid TCP port between 1024 and 65535.')
}
const defaultApiUrl = `http://127.0.0.1:${apiPort}`
let apiUrl = defaultApiUrl

function guardProjectAction(event, projectId) {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  if (!selectedProjectRoot || !selectedProjectId) throw new Error('Choose a project folder first.')
  assertProjectId(selectedProjectId, projectId)
  return selectedProjectRoot
}

function loadApiUrl() {
  try {
    const settingsPath = path.join(app.getPath('userData'), 'settings.json')
    const saved = JSON.parse(fs.readFileSync(settingsPath, 'utf8')).apiUrl
    const parsed = new URL(saved)
    if (['http:', 'https:'].includes(parsed.protocol) && parsed.host) apiUrl = saved.replace(/\/+$/, '')
  } catch {}
}

function loadBackendEnvironment() {
  const envPath = isDev
    ? path.join(__dirname, '..', 'backend', '.env')
    : path.join(app.getPath('userData'), '.env')
  try {
    const contents = fs.readFileSync(envPath, 'utf8')
    for (const line of contents.split(/\r?\n/)) {
      const match = line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$/)
      if (!match || match[1] in process.env || match[1].startsWith('NOVA_DATABASE_URL')) continue
      const value = match[2].replace(/^(['"])(.*)\1$/, '$2').trim()
      process.env[match[1]] = value
    }
  } catch (error) {
    if (error.code !== 'ENOENT') console.warn(`Could not read Nova backend settings at ${envPath}:`, error.message)
  }
}

ipcMain.handle('nova:get-api-url', event => {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  return apiUrl
})
ipcMain.handle('nova:set-api-url', async (event, value) => {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  const url = typeof value === 'string' ? value.trim().replace(/\/+$/, '') : ''
  let parsed
  try { parsed = new URL(url) } catch { throw new Error('Enter a valid URL starting with http:// or https://') }
  if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.host) throw new Error('Enter a valid URL starting with http:// or https://')
  apiUrl = url
  fs.mkdirSync(app.getPath('userData'), { recursive: true })
  fs.writeFileSync(path.join(app.getPath('userData'), 'settings.json'), JSON.stringify({ apiUrl }, null, 2))
  return url
})

ipcMain.handle('nova:discover-ollama-models', async event => {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  const url = new URL('/api/ai/ollama/models', defaultApiUrl)
  return new Promise((resolve, reject) => {
    const request = http.get(url, { timeout: 8000 }, response => {
      let body = ''
      response.setEncoding('utf8')
      response.on('data', chunk => { body += chunk })
      response.on('end', () => {
        let data
        try { data = JSON.parse(body) } catch { return reject(new Error(`Local Nova API returned an invalid model list (HTTP ${response.statusCode}).`)) }
        if (response.statusCode < 200 || response.statusCode >= 300) {
          return reject(new Error(data.detail || `Local Nova API rejected Ollama model discovery (HTTP ${response.statusCode}).`))
        }
        resolve(data)
      })
    })
    request.on('timeout', () => request.destroy(new Error('Local Ollama model discovery timed out after 8 seconds.')))
    request.on('error', error => reject(new Error(`Could not reach local Nova API at ${defaultApiUrl}: ${error.message}`)))
  })
})

ipcMain.handle('nova:ensure-local-api', async event => {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  const ready = await startBackend()
  return { ready, url: defaultApiUrl, message: ready ? 'Local Nova API is ready.' : 'Local Nova API could not start. Check the desktop backend logs and packaged sidecar.' }
})

function findOllamaExecutable() {
  const candidates = process.platform === 'win32'
    ? [
        path.join(process.env.LOCALAPPDATA || '', 'Programs', 'Ollama', 'ollama.exe'),
        path.join(process.env.PROGRAMFILES || '', 'Ollama', 'ollama.exe'),
      ]
    : ['/usr/local/bin/ollama', '/opt/homebrew/bin/ollama', '/usr/bin/ollama']
  for (const candidate of candidates) {
    if (candidate && fs.existsSync(candidate)) return candidate
  }
  return 'ollama'
}

function checkLocalOllamaTags(baseUrl = 'http://127.0.0.1:11434') {
  return new Promise(resolve => {
    let target
    try { target = new URL('/api/tags', baseUrl) } catch { resolve(false); return }
    const client = target.protocol === 'https:' ? https : http
    const req = client.get(target, { timeout: 1500 }, res => {
      res.resume()
      resolve(res.statusCode >= 200 && res.statusCode < 300)
    })
    req.on('error', () => resolve(false))
    req.on('timeout', () => { req.destroy(); resolve(false) })
  })
}

ipcMain.handle('nova:start-ollama', async event => {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  const ollamaUrl = process.env.OLLAMA_BASE_URL || 'http://127.0.0.1:11434'
  let parsed
  try { parsed = new URL(ollamaUrl) } catch { return { started: false, ready: false, message: 'Configured OLLAMA_BASE_URL is invalid.' } }
  if (!['127.0.0.1', 'localhost', '[::1]'].includes(parsed.hostname)) {
    return { started: false, ready: false, message: 'Local Ollama startup only supports loopback URLs.' }
  }
  if (await checkLocalOllamaTags(ollamaUrl)) {
    return { started: false, ready: true, message: 'Local Ollama is already running.' }
  }
  const exe = findOllamaExecutable()
  let spawnErr = null
  try {
    const child = spawn(exe, ['serve'], {
      detached: true,
      windowsHide: true,
      stdio: 'ignore',
      shell: false,
    })
    child.on('error', err => { spawnErr = err })
    child.unref()
  } catch (err) {
    return { started: false, ready: false, message: `Could not launch Ollama: ${err.message}` }
  }
  const deadline = Date.now() + 8000
  while (Date.now() < deadline) {
    if (spawnErr) {
      return { started: false, ready: false, message: `Ollama executable not found or failed to launch (${spawnErr.message}). Install Ollama from ollama.com.` }
    }
    if (await checkLocalOllamaTags(ollamaUrl)) {
      return { started: true, ready: true, message: 'Started local Ollama service.' }
    }
    await new Promise(r => setTimeout(r, 350))
  }
  return { started: true, ready: false, message: 'Launched Ollama, but it is still warming up. Retry model discovery in a moment.' }
})

ipcMain.handle('nova:test-provider-generation', async (event, provider, model, apiBase, mode = 'cloud-only') => {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  if (!['ollama', 'gemini', 'automatic'].includes(provider)) throw new Error('Invalid AI provider.')
  if (!['local-only', 'cloud-only', 'automatic'].includes(mode)) throw new Error('Invalid provider mode.')
  if (typeof apiBase !== 'string') throw new Error('Invalid Nova API address.')
  let base
  try { base = new URL(apiBase) } catch { throw new Error('Invalid Nova API address.') }
  if (!['http:', 'https:'].includes(base.protocol) || !base.hostname) throw new Error('Invalid Nova API address.')
  if ((provider === 'ollama' || mode === 'automatic') && !['127.0.0.1', 'localhost', '[::1]'].includes(base.hostname)) {
    throw new Error('Ollama generation tests must use the local Nova API.')
  }
  const url = new URL('/api/ai/generation-test', base)
  const body = JSON.stringify({
    message: 'Reply with exactly: Nova connection test passed.',
    mode, provider: provider === 'automatic' ? undefined : provider,
    ...(typeof model === 'string' && model.trim() ? { model: model.trim() } : {}),
  })
  return new Promise((resolve, reject) => {
    const transport = url.protocol === 'https:' ? https : http
    const request = transport.request(url, {
      method: 'POST', timeout: 180000,
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream', 'Content-Length': Buffer.byteLength(body) },
    }, response => {
      let responseBody = ''
      response.setEncoding('utf8')
      response.on('data', chunk => { responseBody += chunk })
      response.on('end', () => {
        let result
        try { result = JSON.parse(responseBody) } catch { return reject(new Error(`Nova API returned an invalid generation-test response (HTTP ${response.statusCode}).`)) }
        if (response.statusCode < 200 || response.statusCode >= 300) return reject(new Error(result.detail || `Nova API rejected generation (HTTP ${response.statusCode}).`))
        if (!result.reply) return reject(new Error('Nova API completed without a generated response.'))
        resolve({ provider: result.provider, model: result.model, text: result.reply })
      })
    })
    request.on('timeout', () => request.destroy(new Error('Provider generation test timed out.')))
    request.on('error', error => reject(new Error(`Could not reach Nova API at ${url.origin}: ${error.message}`)))
    request.end(body)
  })
})

ipcMain.handle('nova:choose-project', async event => {
  assertTrustedRenderer(event, mainWindow, isDev, process.resourcesPath)
  const result = await dialog.showOpenDialog(mainWindow, { properties: ['openDirectory'] })
  if (result.canceled || !result.filePaths[0]) return null
  const projectRoot = await fs.promises.realpath(result.filePaths[0])
  const project = await projectAccess.scanProject(projectRoot)
  selectedProjectRoot = projectRoot
  selectedProjectId = crypto.randomUUID()
  return { ...project, id: selectedProjectId, rootPath: projectRoot }
})

ipcMain.handle('nova:refresh-project', async (event, projectId) => {
  const projectRoot = guardProjectAction(event, projectId)
  return { ...await projectAccess.scanProject(projectRoot), id: projectId, rootPath: projectRoot }
})

ipcMain.handle('nova:read-project-files', async (event, projectId, paths) => {
  const projectRoot = guardProjectAction(event, projectId)
  return projectAccess.readProjectFiles(projectRoot, paths)
})

ipcMain.handle('nova:search-project-files', async (event, projectId, files, query) => {
  const projectRoot = guardProjectAction(event, projectId)
  if (!Array.isArray(files) || files.length > 1000 || typeof query !== 'string' || query.length > 1000) {
    throw new Error('Invalid project search request.')
  }
  return projectAccess.searchProjectFiles(projectRoot, files, query)
})

ipcMain.handle('nova:retrieve-project-context', async (event, projectId, files, query, selectedPaths) => {
  const projectRoot = guardProjectAction(event, projectId)
  if (!Array.isArray(files) || files.length > 1000 || !Array.isArray(selectedPaths) || selectedPaths.length > 8 ||
      typeof query !== 'string' || query.length > 12000) {
    throw new Error('Invalid project context request.')
  }
  return projectAccess.retrieveRelevantFiles(projectRoot, files, query, selectedPaths)
})

ipcMain.handle('nova:index-project', async (event, projectId) => {
  const projectRoot = guardProjectAction(event, projectId)
  const project = await projectAccess.scanProject(projectRoot)
  const files = await projectAccess.collectIndexFiles(projectRoot, project.files)
  return { name: project.name, fileCount: project.files.length, files }
})

ipcMain.handle('nova:sanitize-project-text', (event, projectId, text) => {
  guardProjectAction(event, projectId)
  if (typeof text !== 'string' || text.length > 100000) throw new Error('Text is too large to sanitize.')
  return projectAccess.sanitizeContent(text).content
})

ipcMain.handle('nova:get-workspace-intelligence', async (event, projectId) => {
  const projectRoot = guardProjectAction(event, projectId)
  const project = await projectAccess.scanProject(projectRoot)
  return projectAccess.getWorkspaceIntelligence(projectRoot, project.files)
})

ipcMain.handle('nova:analyze-source-file', async (event, projectId, relativePath) => {
  const projectRoot = guardProjectAction(event, projectId)
  if (typeof relativePath !== 'string' || !relativePath.trim()) {
    throw new Error('Invalid project file path.')
  }
  return projectAccess.analyzeSourceFile(projectRoot, relativePath)
})

ipcMain.handle('nova:search-workspace', async (event, projectId, options) => {
  const projectRoot = guardProjectAction(event, projectId)
  if (!options || typeof options !== 'object' || typeof options.query !== 'string') {
    throw new Error('Invalid workspace search options.')
  }
  const project = await projectAccess.scanProject(projectRoot)
  return projectAccess.searchWorkspace(projectRoot, project.files, options)
})

ipcMain.handle('nova:generate-architecture-summary', async (event, projectId) => {
  const projectRoot = guardProjectAction(event, projectId)
  const project = await projectAccess.scanProject(projectRoot)
  const intel = projectAccess.detectLanguagesAndFrameworks(projectRoot, project.files)
  return projectAccess.generateArchitectureSummary(projectRoot, intel)
})

ipcMain.handle('nova:apply-project-change', async (event, projectId, change, approved) => {
  const projectRoot = guardProjectAction(event, projectId)
  if (approved !== true) throw new Error('File changes require explicit approval.')
  await projectAccess.validateProposedChange(projectRoot, change)
  const result = await dialog.showMessageBox(mainWindow, {
    type: 'warning',
    buttons: ['Cancel', 'Create backup and apply'],
    defaultId: 0,
    cancelId: 0,
    message: `Apply Nova's proposed change to ${change?.path || 'this file'}?`,
    detail: 'Nova will create a backup first. The write will be cancelled if the file changed since the proposal.',
  })
  if (result.response !== 1) return { applied: false }
  assertProjectId(selectedProjectId, projectId)
  const backupRoot = path.join(app.getPath('userData'), 'project-backups')
  const applied = await projectAccess.applyApprovedChange(projectRoot, backupRoot, change, approved)
  return { applied: true, ...applied }
})

ipcMain.handle('nova:read-editor-file', async (event, projectId, relativePath) => {
  const projectRoot = guardProjectAction(event, projectId)
  return projectAccess.readEditorFile(projectRoot, relativePath)
})

ipcMain.handle('nova:save-editor-file', async (event, projectId, change) => {
  const projectRoot = guardProjectAction(event, projectId)
  await projectAccess.validateProposedChange(projectRoot, change)
  assertProjectId(selectedProjectId, projectId)
  const backupRoot = path.join(app.getPath('userData'), 'project-backups')
  const applied = await projectAccess.applyApprovedChange(projectRoot, backupRoot, change, true)
  return { saved: true, ...applied }
})

ipcMain.handle('nova:create-project-file', async (event, projectId, relativePath, content) => {
  const projectRoot = guardProjectAction(event, projectId)
  const created = await projectAccess.createProjectFile(projectRoot, relativePath, content || '')
  return { created: true, ...created }
})

ipcMain.handle('nova:delete-project-file', async (event, projectId, relativePath) => {
  const projectRoot = guardProjectAction(event, projectId)
  const confirmation = await dialog.showMessageBox(mainWindow, {
    type: 'warning',
    buttons: ['Cancel', 'Back up and delete'],
    defaultId: 0,
    cancelId: 0,
    message: `Delete ${relativePath} from this project?`,
    detail: 'Nova will save a backup under user data before deleting the file.',
  })
  if (confirmation.response !== 1) return { deleted: false }
  assertProjectId(selectedProjectId, projectId)
  const backupRoot = path.join(app.getPath('userData'), 'project-backups')
  return projectAccess.deleteProjectFile(projectRoot, backupRoot, relativePath, true)
})

ipcMain.handle('nova:rename-project-file', async (event, projectId, relativePath, newName) => {
  const projectRoot = guardProjectAction(event, projectId)
  await projectAccess.readEditorFile(projectRoot, relativePath)
  if (typeof newName !== 'string' || newName.length > 255) throw new Error('Enter a valid file name.')
  const confirmation = await dialog.showMessageBox(mainWindow, {
    type: 'warning',
    buttons: ['Cancel', 'Back up and rename'],
    defaultId: 0,
    cancelId: 0,
    message: `Rename ${relativePath} to ${newName}?`,
    detail: 'Nova will save a backup under user data before moving the file. The rename stays in the same project folder.',
  })
  if (confirmation.response !== 1) return { renamed: false }
  assertProjectId(selectedProjectId, projectId)
  const backupRoot = path.join(app.getPath('userData'), 'project-backups')
  return projectAccess.renameProjectFile(projectRoot, backupRoot, relativePath, newName, true)
})

function resolveWorkspaceCommand(executable, args) {
  if (process.platform !== 'win32' || !['npm', 'npm.cmd', 'npx', 'npx.cmd'].includes(executable.toLowerCase())) {
    return { executable, args }
  }
  const commandName = executable.toLowerCase().startsWith('npx') ? 'npx' : 'npm'
  const pathEntries = (process.env.PATH || '').split(path.delimiter).filter(Boolean)
  for (const directory of pathEntries) {
    const commandPath = path.join(directory, `${commandName}.cmd`)
    const cliName = commandName === 'npm' ? 'npm-cli.js' : 'npx-cli.js'
    const cliPath = path.join(directory, 'node_modules', 'npm', 'bin', cliName)
    const nodePath = path.join(directory, 'node.exe')
    if (fs.existsSync(commandPath) && fs.existsSync(cliPath) && fs.existsSync(nodePath)) {
      return { executable: nodePath, args: [cliPath, ...args] }
    }
  }
  throw new Error(`Could not resolve a safe Node.js entry point for ${commandName}. Install Node.js and restart Nova Desktop.`)
}

function runWorkspaceSpawn(projectRoot, executable, args, {
  timeoutMs = 15000,
  maxBytes = 512000,
  commandId,
  commandProjectId,
} = {}) {
  return new Promise((resolve, reject) => {
    const windows = process.platform === 'win32'
    const resolved = resolveWorkspaceCommand(executable, args)
    const child = spawn(resolved.executable, resolved.args, {
      cwd: projectRoot,
      windowsHide: true,
      shell: false,
      env: projectAccess.testEnvironment(process.env),
    })
    let output = ''
    let settled = false
    let truncated = false
    let stopReason = ''
    const terminate = reason => {
      if (stopReason) return
      stopReason = reason || 'terminated'
      if (windows && child.pid) {
        const killer = spawn('taskkill.exe', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
        killer.on('error', () => child.kill())
      } else {
        child.kill()
      }
    }
    const append = chunk => {
      if (truncated) return
      output += chunk.toString()
      if (output.length > maxBytes) {
        output = `${output.slice(0, maxBytes)}\n[Output truncated at ${Math.round(maxBytes / 1024)} KB.]`
        truncated = true
        terminate('output limit')
      }
    }
    const timer = setTimeout(() => {
      append(`\n[Command timed out after ${Math.round(timeoutMs / 1000)}s.]`)
      terminate('timeout')
    }, timeoutMs)
    if (commandId) {
      activeAgentCommands.set(commandId, {
        projectId: commandProjectId,
        cancel: () => {
          append('\n[Command cancelled by user.]')
          terminate('cancelled')
        },
      })
    }
    child.stdout.on('data', append)
    child.stderr.on('data', append)
    child.on('error', err => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (commandId) activeAgentCommands.delete(commandId)
      reject(err)
    })
    child.on('close', code => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (commandId) activeAgentCommands.delete(commandId)
      const exitCode = code ?? (stopReason === 'timeout' ? 124 : stopReason === 'cancelled' ? 130 : 1)
      resolve({ exitCode, output: projectAccess.sanitizeContent(output).content })
    })
  })
}

ipcMain.handle('nova:git-status', async (event, projectId) => {
  const projectRoot = guardProjectAction(event, projectId)
  const res = await runWorkspaceSpawn(projectRoot, 'git', ['status', '--porcelain=v1', '-b'], { timeoutMs: 15000 })
  if (res.exitCode !== 0) {
    return { isRepo: false, branch: '', files: [], raw: res.output }
  }
  return { isRepo: true, ...projectAccess.parseGitStatusOutput(res.output), raw: res.output }
})

ipcMain.handle('nova:git-diff', async (event, projectId, filePath, staged) => {
  const projectRoot = guardProjectAction(event, projectId)
  const args = ['diff']
  if (staged) args.push('--cached')
  if (typeof filePath === 'string' && filePath.trim()) {
    projectAccess.resolveProjectPath(projectRoot, filePath.trim())
    args.push('--', filePath.trim())
  }
  const res = await runWorkspaceSpawn(projectRoot, 'git', args, { timeoutMs: 20000 })
  return { exitCode: res.exitCode, diff: res.output }
})

ipcMain.handle('nova:git-log', async (event, projectId, limit = 15) => {
  const projectRoot = guardProjectAction(event, projectId)
  const count = Math.max(1, Math.min(50, Number(limit) || 15))
  const res = await runWorkspaceSpawn(projectRoot, 'git', ['log', `-n${count}`, '--oneline'], { timeoutMs: 15000 })
  return { exitCode: res.exitCode, commits: res.exitCode === 0 ? res.output.split(/\r?\n/).filter(Boolean) : [], raw: res.output }
})

ipcMain.handle('nova:run-terminal-command', async (event, projectId, commandString) => {
  const projectRoot = guardProjectAction(event, projectId)
  const parsed = projectAccess.splitCommandArgs(commandString)
  const confirmation = await dialog.showMessageBox(mainWindow, {
    type: 'warning',
    buttons: ['Cancel', 'Approve and run'],
    defaultId: 0,
    cancelId: 0,
    message: `Run command in ${path.basename(projectRoot)}?`,
    detail: `${commandString.trim()}\n\nAll terminal commands require explicit approval and run inside the selected workspace with a reduced environment.`,
  })
  if (confirmation.response !== 1) return { approved: false, exitCode: null, output: '' }
  assertProjectId(selectedProjectId, projectId)
  const res = await runWorkspaceSpawn(projectRoot, parsed.executable, parsed.args, { timeoutMs: 120000 })
  return { approved: true, command: commandString.trim(), exitCode: res.exitCode, output: res.output }
})

ipcMain.handle('nova:run-agent-command', async (event, projectId, commandString, timeoutSeconds, commandId) => {
  const projectRoot = guardProjectAction(event, projectId)
  const parsed = projectAccess.validateAgentCommand(commandString)
  if (!Number.isInteger(timeoutSeconds) || timeoutSeconds < 5 || timeoutSeconds > 180) {
    throw new Error('Agent command timeout must be between 5 and 180 seconds.')
  }
  if (typeof commandId !== 'string' || !/^[A-Za-z0-9._-]{8,100}$/.test(commandId) || activeAgentCommands.has(commandId)) {
    throw new Error('Invalid or duplicate agent command identifier.')
  }
  const confirmation = await dialog.showMessageBox(mainWindow, {
    type: 'warning',
    buttons: ['Cancel', 'Approve and run'],
    defaultId: 0,
    cancelId: 0,
    message: `Approve development command in ${path.basename(projectRoot)}?`,
    detail: `${commandString.trim()}\n\nThis command runs only in the selected workspace. Nova will not push or deploy.`,
  })
  if (confirmation.response !== 1) return { approved: false, exitCode: null, output: '' }
  assertProjectId(selectedProjectId, projectId)
  const result = await runWorkspaceSpawn(projectRoot, parsed.executable, parsed.args, {
    timeoutMs: timeoutSeconds * 1000,
    maxBytes: 512000,
    commandId,
    commandProjectId: projectId,
  })
  const output = result.output.length > 12000
    ? `[Output truncated to the last 12,000 characters.]\n${result.output.slice(-11960)}`
    : result.output
  return { approved: true, command: commandString.trim(), exitCode: result.exitCode, output }
})

ipcMain.handle('nova:cancel-agent-command', async (event, projectId, commandId) => {
  guardProjectAction(event, projectId)
  const command = activeAgentCommands.get(commandId)
  if (!command || command.projectId !== projectId) return false
  command.cancel()
  return true
})

ipcMain.handle('nova:list-project-tests', async (event, projectId) => {
  const projectRoot = guardProjectAction(event, projectId)
  const project = await projectAccess.scanProject(projectRoot)
  return projectAccess.detectTestCommands(projectRoot, project.files)
})

ipcMain.handle('nova:run-project-test', async (event, projectId, commandId, approved) => {
  const projectRoot = guardProjectAction(event, projectId)
  const project = await projectAccess.scanProject(projectRoot)
  const commands = projectAccess.detectTestCommands(projectRoot, project.files)
  const command = projectAccess.approvedTestCommand(commands, commandId, approved)
  const confirmation = await dialog.showMessageBox(mainWindow, {
    type: 'warning',
    buttons: ['Cancel', 'Run approved test'],
    defaultId: 0,
    cancelId: 0,
    message: `Run ${command.label}?`,
    detail: 'Project test commands may execute project code. Nova does not run commands automatically.',
  })
  if (confirmation.response !== 1) return { approved: false, output: '' }
  assertProjectId(selectedProjectId, projectId)

  return new Promise((resolve, reject) => {
    const windows = process.platform === 'win32'
    const child = spawn(windows ? `${command.executable}.cmd` : command.executable, command.args, {
      cwd: projectRoot,
      windowsHide: true,
      shell: windows,
      env: projectAccess.testEnvironment(process.env),
    })
    let output = ''
    let settled = false
    let outputTruncated = false
    const terminate = () => {
      if (windows && child.pid) {
        const killer = spawn('taskkill.exe', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
        killer.on('error', error => {
          console.error('Could not terminate the test process tree:', error.message)
          child.kill()
        })
      } else {
        child.kill()
      }
    }
    const append = chunk => {
      if (outputTruncated) return
      output += chunk.toString()
      if (output.length > 1_000_000) {
        output = `${output.slice(0, 1_000_000)}\n[Output truncated at 1 MB.]`
        outputTruncated = true
        terminate()
      }
    }
    const timeout = setTimeout(() => {
      append('\n[Test command timed out after 5 minutes.]')
      terminate()
    }, 5 * 60 * 1000)
    child.stdout.on('data', append)
    child.stderr.on('data', append)
    child.on('error', error => {
      if (settled) return
      settled = true
      clearTimeout(timeout)
      reject(error)
    })
    child.on('close', code => {
      if (settled) return
      settled = true
      clearTimeout(timeout)
      resolve({ approved: true, command: command.label, exitCode: code, output: projectAccess.sanitizeContent(output).content })
    })
  })
})

function inspectLocalApi(url = defaultApiUrl) {
  return new Promise(resolve => {
    let target
    try { target = new URL(`${url}/api/health`) } catch { resolve('unavailable'); return }
    const client = target.protocol === 'https:' ? https : http
    const req = client.get(target, res => {
      let body = ''
      res.on('data', chunk => {
        if (body.length < 4096) body += chunk.toString()
      })
      res.on('end', () => {
        if (res.statusCode !== 200) {
          resolve('incompatible')
          return
        }
        try {
          const health = JSON.parse(body)
          resolve(supportsDesktopCodingCapabilities(health) ? 'ready' : 'incompatible')
        } catch {
          resolve('incompatible')
        }
      })
    })
    req.on('error', () => resolve('unavailable'))
    req.setTimeout(1000, () => { req.destroy(); resolve('unavailable') })
  })
}

async function startBackend() {
  if (backendStartPromise) return backendStartPromise
  backendStartPromise = startBackendOnce()
  try {
    return await backendStartPromise
  } finally {
    backendStartPromise = null
  }
}

async function startBackendOnce() {
  const existingApi = await inspectLocalApi(defaultApiUrl)
  if (existingApi === 'ready') return true
  if (existingApi === 'incompatible') {
    console.error(
      `An outdated or incompatible service is responding at ${defaultApiUrl}. Close it and restart Nova Desktop to launch the current local API.`,
    )
    return false
  }
  const executable = isDev
    ? path.join(__dirname, '..', 'backend', '.venv', 'Scripts', 'python.exe')
    : path.join(process.resourcesPath, 'backend', 'nova-api', 'nova-api.exe')
  const args = isDev
    ? ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(apiPort)]
    : []
  const cwd = isDev ? path.join(__dirname, '..', 'backend') : path.join(app.getPath('userData'))
  if (isDev && !fs.existsSync(executable)) {
    console.error(`Nova backend Python environment not found at ${executable}`)
    return false
  }
  if (!isDev && !fs.existsSync(executable)) {
    console.error(`Nova backend sidecar not found at ${executable}`)
    return false
  }
  if (!isDev) {
    // Keep user data and SQLite DB in the user's application data directory.
    process.env.NOVA_DATABASE_URL = `sqlite:///${path.join(app.getPath('userData'), 'nova.db').replace(/\\/g, '/')}`
  }
  const child = spawn(executable, args, {
    cwd,
    windowsHide: true,
    // Keep both streams for startup diagnostics; the backend must not inherit
    // Electron's stdout handles, which can keep packaged launches alive on quit.
    stdio: ['ignore', 'pipe', 'pipe'],
    env: {
      ...process.env,
      NOVA_DATABASE_URL: process.env.NOVA_DATABASE_URL || `sqlite:///${path.join(app.getPath('userData'), 'nova.db').replace(/\\/g, '/')}`,
      NOVA_LOCAL_PROJECT_TOOLS: '1',
    },
  })
  backendProcess = child
  let spawnError = null
  let startupLog = ''
  child.stderr.on('data', chunk => {
    const line = chunk.toString().replace(/(api[_ -]?key\s*[:=]\s*)\S+/ig, '$1[redacted]')
    startupLog = `${startupLog}${line}`.slice(-12000)
    console.error('Nova backend:', line.trimEnd())
  })
  child.stdout.on('data', chunk => {
    const line = chunk.toString().replace(/(api[_ -]?key\s*[:=]\s*)\S+/ig, '$1[redacted]')
    startupLog = `${startupLog}${line}`.slice(-12000)
    console.info('Nova backend:', line.trimEnd())
  })
  child.on('error', error => {
    spawnError = error
    console.error('Nova backend could not start:', error.message)
  })
  child.on('exit', (code, signal) => {
    console.error(`Nova local API process exited (code=${code}, signal=${signal || 'none'}).`)
    if (backendProcess === child) backendProcess = null
  })
  try {
    await waitForBackendReady({
      url: defaultApiUrl,
      healthCheck: async url => (await inspectLocalApi(url)) === 'ready',
      child,
      getSpawnError: () => spawnError,
    })
    console.info(`Nova local API is ready at ${defaultApiUrl}.`)
    return true
  } catch (error) {
    console.error(`Nova local API startup failed at ${defaultApiUrl}:`, error.message, startupLog)
    if (backendProcess === child && !child.killed) child.kill()
    if (backendProcess === child) backendProcess = null
    return false
  }
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1440, height: 920, minWidth: 900, minHeight: 620,
    backgroundColor: '#080b14',
    title: 'Nova AI Desktop',
    webPreferences: { preload: path.join(__dirname, 'preload.cjs'), contextIsolation: true, nodeIntegration: false }
  })
  if (isDev) mainWindow.loadURL('http://127.0.0.1:5173')
  else mainWindow.loadFile(path.join(process.resourcesPath, 'frontend', 'index.html'))
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://')) shell.openExternal(url)
    return { action: 'deny' }
  })
}
app.whenReady().then(async () => {
  loadApiUrl()
  loadBackendEnvironment()
  await startBackend()
  createWindow()
  app.on('activate', () => { if (BrowserWindow.getAllWindows().length === 0) createWindow() })
})
app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit() })
app.on('before-quit', () => {
  // Do not leave project test/build processes running after Nova closes.
  for (const command of activeAgentCommands.values()) {
    try { command.cancel() } catch (error) {
      console.error('Could not cancel an active agent command during shutdown:', error.message)
    }
  }
  activeAgentCommands.clear()

  if (backendProcess && !backendProcess.killed) {
    backendProcess.kill('SIGTERM')
    const child = backendProcess
    const forceStop = setTimeout(() => {
      if (backendProcess === child && !child.killed) child.kill('SIGKILL')
    }, 5000)
    forceStop.unref()
  }
})
