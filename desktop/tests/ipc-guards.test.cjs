const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

// Every IPC handler in main.cjs must prove the caller is the Nova renderer before it does
// anything. `nova:get-api-url` and `nova:set-api-url` used to skip that check, which let a
// compromised renderer repoint the app at an attacker-controlled API. This test keeps the
// rule enforced for handlers added later.
const MAIN_PATH = path.join(__dirname, '..', 'main.cjs')
const GUARDS = ['assertTrustedRenderer(', 'guardProjectAction(']

function registeredHandlers(source) {
  const handlers = []
  const marker = 'ipcMain.handle('
  let index = source.indexOf(marker)
  while (index !== -1) {
    const next = source.indexOf(marker, index + marker.length)
    const block = source.slice(index, next === -1 ? source.length : next)
    const channel = block.slice(marker.length).match(/^['"]([^'"]+)['"]/)
    handlers.push({ channel: channel ? channel[1] : '<unparsed>', block })
    index = next
  }
  return handlers
}

test('every IPC handler asserts a trusted renderer', () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8')
  const handlers = registeredHandlers(source)
  assert.ok(handlers.length >= 10, `expected the IPC surface to be discovered, found ${handlers.length}`)
  const unguarded = handlers
    .filter(handler => !GUARDS.some(guard => handler.block.includes(guard)))
    .map(handler => handler.channel)
  assert.deepEqual(unguarded, [], `IPC handlers missing a trusted-renderer guard: ${unguarded.join(', ')}`)
})

test('the API URL handlers are registered and guarded', () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8')
  const handlers = registeredHandlers(source)
  for (const channel of ['nova:get-api-url', 'nova:set-api-url']) {
    const handler = handlers.find(candidate => candidate.channel === channel)
    assert.ok(handler, `${channel} is not registered`)
    assert.ok(
      handler.block.includes('assertTrustedRenderer('),
      `${channel} must call assertTrustedRenderer`,
    )
  }
})

test('local API recovery and Ollama discovery IPC handlers are guarded', () => {
  const handlers = registeredHandlers(fs.readFileSync(MAIN_PATH, 'utf8'))
  for (const channel of ['nova:ensure-local-api', 'nova:discover-ollama-models', 'nova:start-ollama']) {
    const handler = handlers.find(candidate => candidate.channel === channel)
    assert.ok(handler, `${channel} is not registered`)
    assert.ok(handler.block.includes('assertTrustedRenderer('), `${channel} must guard its caller`)
  }
})

test('project file rename is exposed through a guarded IPC handler', () => {
  const handlers = registeredHandlers(fs.readFileSync(MAIN_PATH, 'utf8'))
  const handler = handlers.find(candidate => candidate.channel === 'nova:rename-project-file')
  assert.ok(handler, 'rename IPC handler must be registered')
  assert.ok(handler.block.includes('guardProjectAction('), 'rename handler must validate the selected project')
  assert.match(handler.block, /Back up and rename/)
})

test('backend settings are loaded from the private development or user-data environment file', () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8')
  assert.match(source, /function loadBackendEnvironment\(/)
  assert.match(source, /path\.join\(__dirname, '\.\.', 'backend', '\.env'\)/)
  assert.match(source, /path\.join\(app\.getPath\('userData'\), '\.env'\)/)
  assert.match(source, /loadBackendEnvironment\(\)/)
  assert.match(source, /const args = isDev/)
  assert.match(source, /stdio: \['ignore', 'pipe', 'pipe'\]/)
  assert.match(source, /child\.stdout\.on\('data'/)
  assert.match(source, /backendProcess\.kill\('SIGTERM'\)/)
})

test('an explicit development user-data directory is selected before app startup', () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8')
  const override = source.indexOf("app.setPath('userData', path.resolve(process.env.NOVA_USER_DATA_DIR))")
  const startup = source.indexOf('app.whenReady()')
  assert.notEqual(override, -1, 'isolated user-data override is missing')
  assert.ok(override < startup, 'user-data override must be applied before Electron is ready')
})

test('the local sidecar port can be isolated without changing the production default', () => {
  const mainSource = fs.readFileSync(MAIN_PATH, 'utf8')
  const preloadSource = fs.readFileSync(path.join(__dirname, '..', 'preload.cjs'), 'utf8')
  assert.match(mainSource, /process\.env\.NOVA_API_PORT\s*\?\s*Number\.parseInt\(process\.env\.NOVA_API_PORT,\s*10\)\s*:\s*8765/)
  assert.match(preloadSource, /localApiBaseUrl:\s*`http:\/\/127\.0\.0\.1:\$\{process\.env\.NOVA_API_PORT\s*\|\|\s*8765\}`/)
})


test('active native agent commands are cancelled when the desktop exits', () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8')
  const shutdown = source.slice(source.indexOf("app.on('before-quit'"))
  assert.match(shutdown, /for \(const command of activeAgentCommands\.values\(\)\)/)
  assert.match(shutdown, /command\.cancel\(\)/)
  assert.match(shutdown, /activeAgentCommands\.clear\(\)/)
})


test('the desktop refuses to reuse an API without approval-gated coding capabilities', () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8')
  assert.match(source, /supportsDesktopCodingCapabilities\(health\)/)
})

test('Ollama readiness uses the configured HTTP or HTTPS transport', () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8')
  assert.match(source, /const client = target\.protocol === 'https:' \? https : http/)
})
