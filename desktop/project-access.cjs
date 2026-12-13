const fs = require('fs')
const path = require('path')
const crypto = require('crypto')

const extensions = new Set([
  '.c', '.cc', '.cpp', '.cs', '.css', '.go', '.h', '.hpp', '.html', '.java',
  '.ini', '.js', '.jsx', '.json', '.md', '.mod', '.mjs', '.py', '.rs', '.sh', '.sql', '.toml',
  '.ts', '.tsx', '.txt', '.vue', '.xml', '.yaml', '.yml',
  '.cjs', '.mts', '.cts', '.svelte', '.astro', '.graphql', '.gql', '.prisma', '.proto',
  '.swift', '.kt', '.kts', '.rb', '.php', '.dart', '.scala', '.zig', '.lua',
  '.bash', '.zsh', '.ps1', '.bat', '.cmd', '.less', '.scss', '.sass', '.svg', '.dockerfile'
])
const allowedExactFilenames = new Set([
  'dockerfile', 'makefile', 'rakefile', 'gemfile', 'procfile', 'license'
])
const ignoredDirectories = new Set([
  '.git', '.hg', '.svn', '.venv', 'venv', 'env', 'build', 'coverage', 'dist', 'node_modules',
  'out', 'target', 'vendor', '__pycache__', '.pytest_cache', '.cache', '.next', '.nuxt',
  '.turbo', '.idea', '.vscode', '.gradle', '.cargo', 'bin', 'obj', '.codex-build', '.codex-finalizer'
])
const sensitiveName = /(secret|credential|token|password|private[._ -]?key|\.pem$|\.p12$|\.pfx$)/i
const sensitiveValuePatterns = [
  /-----BEGIN (?:(?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----[\s\S]*?-----END (?:(?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----/g,
  /(^|[,{]\s*)(?:(?:export\s+)?(?:const|let|var)\s+)?(["']?(?:process\.env\.)?[A-Za-z0-9_.-]*(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD|PRIVATE[_-]?KEY|CLIENT[_-]?SECRET|AUTHORIZATION)[A-Za-z0-9_.-]*["']?\s*[:=]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n,}]+)/gim,
  /^(\s*["']?(?:PATH|PATHEXT|SYSTEMROOT|WINDIR|COMSPEC|TEMP|TMP|USERPROFILE|HOMEDRIVE|HOMEPATH|APPDATA|LOCALAPPDATA|PROGRAMDATA|PROGRAMFILES(?:\(X86\))?|HOME|NOVA_[A-Z0-9_]+|OLLAMA_[A-Z0-9_]+)["']?\s*[:=]\s*)[^\r\n]+/gim,
  /\b(?:sk[-_](?:live|test)?[-_]?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b/g,
  /(Authorization\s*:\s*Bearer\s+)[A-Za-z0-9._~+/-]+=*/gi,
  /(https?:\/\/)[^/\s:@]+:[^/\s@]+@/gi,
]

function sanitizeContent(content) {
  let sanitized = content
  for (const pattern of sensitiveValuePatterns) sanitized = sanitized.replace(pattern, (...matches) => {
    const match = matches[0]
    if (pattern === sensitiveValuePatterns[1]) return `${matches[1]}${matches[2]}"[REDACTED]"`
    if (pattern === sensitiveValuePatterns[4]) return match.replace(/(Bearer\s+).+/i, '$1[REDACTED]')
    if (pattern === sensitiveValuePatterns[5]) return match.replace(/\/\/[^/]+@/, '//[REDACTED]@')
    return '[REDACTED]'
  })
  return { content: sanitized, containsSensitiveData: sanitized !== content }
}

function isAllowedDirectory(relativePath) {
  return relativePath.split(/[\\/]/).every(segment =>
    segment && !ignoredDirectories.has(segment.toLowerCase()) &&
    !segment.toLowerCase().startsWith('.env') && !sensitiveName.test(segment)
  )
}

function isAllowedFile(relativePath) {
  const segments = relativePath.split(/[\\/]/)
  const filename = path.posix.basename(relativePath.replace(/\\/g, '/')).toLowerCase()
  return (
    (segments.length === 1 || isAllowedDirectory(segments.slice(0, -1).join(path.sep))) &&
    !filename.startsWith('.env') &&
    !sensitiveName.test(filename) &&
    !/(^|[-.])(lock|lockfile)([-.]|$)/i.test(filename) &&
    (extensions.has(path.extname(filename)) || allowedExactFilenames.has(filename))
  )
}

function resolveProjectPath(root, relativePath) {
  if (typeof relativePath !== 'string' || !relativePath.trim() || path.isAbsolute(relativePath)) {
    throw new Error('Invalid project file path.')
  }
  const segments = relativePath.split(/[\\/]/)
  if (segments.some(segment => !segment || segment === '.' || segment === '..' || segment.includes(':'))) {
    throw new Error('Project file path traversal is not allowed.')
  }
  const absolutePath = path.resolve(root, ...segments)
  const relative = path.relative(root, absolutePath)
  if (!relative || relative.startsWith(`..${path.sep}`) || relative === '..' || path.isAbsolute(relative)) {
    throw new Error('Project file must stay inside the selected folder.')
  }
  if (!isAllowedFile(relative)) throw new Error('Unsupported or sensitive project file.')
  return absolutePath
}

async function assertRegularProjectFile(root, relativePath, { maxSize = 20000 } = {}) {
  const absolutePath = resolveProjectPath(root, relativePath)
  let current = root
  for (const segment of relativePath.split(/[\\/]/)) {
    current = path.join(current, segment)
    const component = await fs.promises.lstat(current)
    if (component.isSymbolicLink()) throw new Error('Symbolic links are not allowed in project files.')
  }
  const rootRealPath = await fs.promises.realpath(root)
  const fileRealPath = await fs.promises.realpath(absolutePath)
  const relativeRealPath = path.relative(rootRealPath, fileRealPath)
  if (!relativeRealPath || relativeRealPath.startsWith(`..${path.sep}`) || relativeRealPath === '..' || path.isAbsolute(relativeRealPath)) {
    throw new Error('Project file must stay inside the selected folder.')
  }
  const metadata = await fs.promises.lstat(absolutePath)
  if (!metadata.isFile() || metadata.isSymbolicLink() || metadata.size > maxSize) {
    throw new Error(`Project files must be regular files smaller than ${Math.round(maxSize / 1024)} KB.`)
  }
  return { absolutePath, relativePath: relativeRealPath }
}

async function scanProject(root) {
  const files = []
  let directoriesVisited = 0
  async function collect(directory, depth) {
    if (depth > 10 || files.length >= 1000 || directoriesVisited >= 2000) return
    directoriesVisited += 1
    const entries = []
    const handle = await fs.promises.opendir(directory)
    for await (const entry of handle) {
      entries.push(entry)
      if (entries.length >= 5000) break
    }
    entries.sort((a, b) => a.name.localeCompare(b.name))
    for (const entry of entries) {
      if (files.length >= 1000) break
      const absolutePath = path.join(directory, entry.name)
      const relativePath = path.relative(root, absolutePath)
      if (entry.isDirectory()) {
        if (isAllowedDirectory(relativePath)) await collect(absolutePath, depth + 1)
      } else if (entry.isFile() && isAllowedFile(relativePath)) {
        files.push(relativePath.split(path.sep).join('/'))
      }
    }
  }
  await collect(root, 0)
  const intelligence = detectLanguagesAndFrameworks(root, files)
  return { name: path.basename(root), files, intelligence }
}

async function readProjectFiles(root, paths, { maxFiles = 8, maxCharacters = 40000 } = {}) {
  if (!Array.isArray(paths) || paths.length > maxFiles) {
    throw new Error(`Select no more than ${maxFiles} project files.`)
  }
  const files = []
  let totalCharacters = 0
  for (const relativePath of paths) {
    const { absolutePath, relativePath: safePath } = await assertRegularProjectFile(root, relativePath)
    const rawContent = await fs.promises.readFile(absolutePath, 'utf8')
    const sanitized = sanitizeContent(rawContent)
    const truncated = sanitized.content.slice(0, Math.min(10000, maxCharacters - totalCharacters))
    totalCharacters += truncated.length
    if (totalCharacters > maxCharacters) throw new Error('Selected project files exceed the context limit.')
    files.push({
      path: safePath.split(path.sep).join('/'),
      content: truncated,
      containsSensitiveData: sanitized.containsSensitiveData,
      truncated: truncated.length < sanitized.content.length,
    })
  }
  return files
}

async function collectIndexFiles(root, files, { maxFiles = 400, maxCharactersPerFile = 8000, maxTotalCharacters = 1_200_000, maxFileSize = 2_000_000 } = {}) {
  if (!Array.isArray(files) || files.length > 1000) throw new Error('Invalid project file list.')
  const collected = []
  let totalCharacters = 0
  for (const relativePath of files.slice(0, maxFiles)) {
    try {
      const { absolutePath, relativePath: safePath } = await assertRegularProjectFile(root, relativePath, {
        maxSize: maxFileSize,
      })
      const { content } = sanitizeContent(await fs.promises.readFile(absolutePath, 'utf8'))
      const truncated = content.slice(0, maxCharactersPerFile)
      if (totalCharacters + truncated.length > maxTotalCharacters) break
      totalCharacters += truncated.length
      collected.push({
        path: safePath.split(path.sep).join('/'),
        content: truncated,
        truncated: truncated.length < content.length,
      })
    } catch {
      // Indexing is best-effort: skip files that vanished, grew past the read cap,
      // or are symlinked instead of failing the whole repository scan.
    }
  }
  return collected
}

function searchScore(query, relativePath, content) {
  const terms = [...new Set(query.toLowerCase().split(/[^\p{L}\p{N}_-]+/u).filter(term => term.length > 1))]
  const filename = relativePath.toLowerCase()
  const body = content.toLowerCase()
  return terms.reduce((score, term) => {
    const fileHits = filename.split(term).length - 1
    const bodyHits = body.split(term).length - 1
    return score + fileHits * 5 + Math.min(bodyHits, 10)
  }, 0)
}

async function searchProjectFiles(root, files, query) {
  if (typeof query !== 'string' || !query.trim()) return []
  const matches = []
  for (const relativePath of files.slice(0, 1000)) {
    if (!isAllowedFile(relativePath)) continue
    try {
      const { absolutePath } = await assertRegularProjectFile(root, relativePath)
      const { content } = sanitizeContent(await fs.promises.readFile(absolutePath, 'utf8'))
      const score = searchScore(query, relativePath, content)
      if (score > 0) {
        const terms = query.toLowerCase().split(/[^\p{L}\p{N}_-]+/u).filter(term => term.length > 1)
        const lowerContent = content.toLowerCase()
        const positions = terms.map(term=>lowerContent.indexOf(term)).filter(index=>index>=0)
        const index = positions.length ? Math.min(...positions) : -1
        const start = index < 0 ? 0 : Math.max(0, index - 120)
        matches.push({
          path: relativePath,
          score,
          snippet: content.slice(start, start + 320).replace(/\s+/g, ' ').trim(),
        })
      }
    } catch (error) {
      if (error.code !== 'ENOENT') throw error
    }
  }
  return matches.sort((a, b) => b.score - a.score || a.path.localeCompare(b.path)).slice(0, 100)
}

function importPaths(content) {
  const imports = new Set()
  const patterns = [
    /(?:from\s+|import\s*)['"](\.[^'"]+)['"]/g,
    /require\(\s*['"](\.[^'"]+)['"]\s*\)/g,
    /^\s*from\s+([a-zA-Z_][\w.]*)\s+import\s+/gm,
    /^\s*from\s+(\.+[a-zA-Z_][\w.]*)\s+import\s+/gm,
    /^\s*import\s+([a-zA-Z_][\w.]*)/gm,
  ]
  for (const pattern of patterns) {
    for (const match of content.matchAll(pattern)) imports.add(match[1])
  }
  return [...imports]
}

function relatedProjectPaths(files, selectedPath, availablePaths = files.map(file => file.path)) {
  const normalized = selectedPath.replace(/\\/g, '/')
  const directory = path.posix.dirname(normalized)
  const related = new Set([normalized])
  const selected = files.find(file => file.path.replace(/\\/g, '/') === normalized)
  if (!selected) return []
  const available = new Set(availablePaths.map(file => file.replace(/\\/g, '/')))
  for (const imported of importPaths(selected.content)) {
    let base
    if (imported.startsWith('.')) {
      const dots = imported.match(/^\.+/)[0].length
      const modulePath = imported.slice(dots).replace(/\./g, '/')
      base = path.posix.normalize(path.posix.join(directory, '../'.repeat(Math.max(0, dots - 1)), modulePath))
    } else {
      base = imported.replace(/\./g, '/')
    }
    for (const candidate of [base, ...['.ts', '.tsx', '.js', '.jsx', '.py', '.json'].map(ext => `${base}${ext}`), ...['index.ts', 'index.tsx', 'index.js', 'index.jsx', '__init__.py'].map(name => `${base}/${name}`)]) {
      if (available.has(candidate)) { related.add(candidate); break }
    }
  }
  return [...related]
}

async function retrieveRelevantFiles(root, paths, query, selectedPaths = []) {
  const queryMatches = await searchProjectFiles(root, paths, query)
  const selectedFiles = await readProjectFiles(root, selectedPaths.slice(0, 4), { maxFiles: 4, maxCharacters: 20000 })
  const matchingFiles = await readProjectFiles(root, queryMatches.slice(0, 8).map(match => match.path), { maxFiles: 8, maxCharacters: 30000 })
  const seeds = [...selectedFiles, ...matchingFiles]
  const selectedRelated = selectedFiles.flatMap(file => relatedProjectPaths(seeds, file.path, paths))
  const matchingRelated = matchingFiles.flatMap(file => relatedProjectPaths(seeds, file.path, paths))
  const chosen = [...new Set([
    ...selectedFiles.map(file => file.path),
    ...selectedRelated,
    ...matchingFiles.slice(0, 4).map(file => file.path),
    ...matchingRelated,
  ])].slice(0, 8)
  return readProjectFiles(root, chosen, { maxFiles: 8, maxCharacters: 40000 })
}

async function validateProposedChange(root, change) {
  if (!change || typeof change !== 'object' ||
      typeof change.path !== 'string' ||
      typeof change.originalContent !== 'string' ||
      change.originalContent.length > 200000 ||
      typeof change.proposedContent !== 'string' ||
      change.proposedContent.length > 200000) {
    throw new Error('Invalid proposed file change.')
  }
  if (sanitizeContent(change.proposedContent).containsSensitiveData) {
    throw new Error('Proposed content contains sensitive values.')
  }
  const { absolutePath, relativePath } = await assertRegularProjectFile(root, change.path, { maxSize: 200000 })
  const currentContent = await fs.promises.readFile(absolutePath, 'utf8')
  if (sanitizeContent(currentContent).containsSensitiveData) {
    throw new Error('Files containing sensitive values cannot be modified by a proposal.')
  }
  if (currentContent !== change.originalContent) throw new Error('File changed since the proposal; refresh before applying.')
  return { absolutePath, relativePath }
}

async function ensureSafeBackupDirectory(backupRoot, targetDirectory) {
  const base = path.resolve(backupRoot)
  const destination = path.resolve(targetDirectory)
  const relative = path.relative(base, destination)
  if (relative.startsWith(`..${path.sep}`) || relative === '..' || path.isAbsolute(relative)) {
    throw new Error('Backup path must stay inside the application backup folder.')
  }
  await fs.promises.mkdir(base, { recursive: true })
  const baseMetadata = await fs.promises.lstat(base)
  if (!baseMetadata.isDirectory() || baseMetadata.isSymbolicLink()) {
    throw new Error('Backup folder must be a regular directory.')
  }
  let current = base
  for (const segment of relative.split(path.sep).filter(Boolean)) {
    current = path.join(current, segment)
    try {
      await fs.promises.mkdir(current)
    } catch (error) {
      if (error.code !== 'EEXIST') throw error
    }
    const metadata = await fs.promises.lstat(current)
    if (!metadata.isDirectory() || metadata.isSymbolicLink()) {
      throw new Error('Backup path cannot contain symbolic links.')
    }
  }
}

async function applyApprovedChange(root, backupRoot, change, approved) {
  if (approved !== true) throw new Error('File changes require explicit approval.')
  const { absolutePath, relativePath } = await validateProposedChange(root, change)
  const backupPath = path.join(backupRoot, new Date().toISOString().replace(/[:.]/g, '-'), ...relativePath.split(path.sep))
  await ensureSafeBackupDirectory(backupRoot, path.dirname(backupPath))
  await fs.promises.copyFile(absolutePath, backupPath, fs.constants.COPYFILE_EXCL)
  if (await fs.promises.readFile(backupPath, 'utf8') !== change.originalContent) {
    throw new Error('File changed while its backup was being created; no changes were applied.')
  }
  const temporaryPath = `${absolutePath}.nova-${crypto.randomBytes(8).toString('hex')}.tmp`
  try {
    await fs.promises.writeFile(temporaryPath, change.proposedContent, { encoding: 'utf8', flag: 'wx' })
    await validateProposedChange(root, change)
    await fs.promises.rename(temporaryPath, absolutePath)
  } catch (error) {
    await fs.promises.rm(temporaryPath, { force: true })
    throw error
  }
  return { path: relativePath.split(path.sep).join('/'), backupPath }
}

function detectTestCommands(root, projectFiles) {
  const basenames = new Set(projectFiles.map(file => path.posix.basename(file).toLowerCase()))
  const commands = []
  if (basenames.has('package.json') && fs.existsSync(path.join(root, 'package.json'))) {
    try {
      const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'))
      if (manifest.scripts && typeof manifest.scripts.test === 'string') {
        commands.push({ id: 'npm-test', label: 'npm test', executable: 'npm', args: ['test'] })
      }
    } catch {}
  }
  if (basenames.has('pyproject.toml') || basenames.has('pytest.ini') || projectFiles.some(file => /(^|\/)tests?\/.*\.py$/i.test(file))) {
    commands.push({ id: 'python-pytest', label: 'python -m pytest -q', executable: 'python', args: ['-m', 'pytest', '-q'] })
  }
  if (basenames.has('cargo.toml')) commands.push({ id: 'cargo-test', label: 'cargo test', executable: 'cargo', args: ['test'] })
  if (basenames.has('go.mod')) commands.push({ id: 'go-test', label: 'go test ./...', executable: 'go', args: ['test', './...'] })
  return commands
}

function approvedTestCommand(commands, commandId, approved) {
  if (approved !== true) throw new Error('Test execution requires explicit approval.')
  const command = commands.find(candidate => candidate.id === commandId)
  if (!command) throw new Error('Unknown or no longer available test command.')
  return command
}

function testEnvironment(environment) {
  const allowed = new Set([
    'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP',
    'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'APPDATA', 'LOCALAPPDATA',
    'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)',
  ])
  return Object.fromEntries(Object.entries(environment).filter(([name]) =>
    allowed.has(name.toUpperCase()) && !/(SECRET|TOKEN|PASSWORD|CREDENTIAL|API_KEY|PRIVATE_KEY)/i.test(name)
  ))
}

const languageMap = {
  '.ts': 'TypeScript',
  '.tsx': 'TypeScript (React)',
  '.js': 'JavaScript',
  '.jsx': 'JavaScript (React)',
  '.mjs': 'JavaScript',
  '.cjs': 'JavaScript',
  '.mts': 'TypeScript',
  '.cts': 'TypeScript',
  '.py': 'Python',
  '.rs': 'Rust',
  '.go': 'Go',
  '.java': 'Java',
  '.cs': 'C#',
  '.c': 'C',
  '.cc': 'C++',
  '.cpp': 'C++',
  '.h': 'C/C++ Header',
  '.hpp': 'C++ Header',
  '.html': 'HTML',
  '.css': 'CSS',
  '.scss': 'SCSS',
  '.sass': 'Sass',
  '.less': 'LESS',
  '.json': 'JSON',
  '.toml': 'TOML',
  '.yaml': 'YAML',
  '.yml': 'YAML',
  '.xml': 'XML',
  '.sql': 'SQL',
  '.sh': 'Shell',
  '.bash': 'Bash',
  '.zsh': 'Zsh',
  '.ps1': 'PowerShell',
  '.md': 'Markdown',
  '.vue': 'Vue',
  '.svelte': 'Svelte',
  '.astro': 'Astro',
  '.proto': 'Protocol Buffers',
  '.graphql': 'GraphQL',
  '.gql': 'GraphQL',
  '.prisma': 'Prisma',
  '.rb': 'Ruby',
  '.php': 'PHP',
  '.dart': 'Dart',
  '.swift': 'Swift',
  '.kt': 'Kotlin',
  '.kts': 'Kotlin Script',
  '.scala': 'Scala',
  '.zig': 'Zig',
  '.lua': 'Lua',
  '.dockerfile': 'Dockerfile',
}

function detectLanguagesAndFrameworks(root, files) {
  const languageCounts = new Map()
  let totalClassified = 0

  for (const file of files) {
    const ext = path.posix.extname(file).toLowerCase()
    const base = path.posix.basename(file).toLowerCase()
    let lang = languageMap[ext]
    if (!lang) {
      if (base === 'dockerfile') lang = 'Dockerfile'
      else if (base === 'makefile') lang = 'Makefile'
    }
    if (lang) {
      languageCounts.set(lang, (languageCounts.get(lang) || 0) + 1)
      totalClassified += 1
    }
  }

  const languages = [...languageCounts.entries()]
    .map(([language, fileCount]) => ({
      language,
      fileCount,
      percentage: totalClassified > 0 ? Math.round((fileCount / totalClassified) * 1000) / 10 : 0,
    }))
    .sort((a, b) => b.fileCount - a.fileCount)

  const primaryLanguage = languages[0]?.language || 'Unknown'

  const frameworks = []

  function tryRead(relPath) {
    try {
      const full = path.join(root, relPath)
      if (fs.existsSync(full)) {
        return fs.readFileSync(full, 'utf8')
      }
    } catch {}
    return null
  }

  // 1. Node.js manifests
  const packageJsonCandidates = ['package.json', 'frontend/package.json', 'desktop/package.json', 'app/package.json']
  for (const pkgRel of packageJsonCandidates) {
    const raw = tryRead(pkgRel)
    if (raw) {
      try {
        const pkg = JSON.parse(raw)
        const allDeps = { ...(pkg.dependencies || {}), ...(pkg.devDependencies || {}) }
        const check = (pkgName, fwName, category) => {
          if (allDeps[pkgName] && !frameworks.some(f => f.name === fwName)) {
            frameworks.push({ name: fwName, version: allDeps[pkgName], category })
          }
        }
        check('react', 'React', 'frontend')
        check('next', 'Next.js', 'frontend')
        check('vue', 'Vue', 'frontend')
        check('@angular/core', 'Angular', 'frontend')
        check('svelte', 'Svelte', 'frontend')
        check('vite', 'Vite', 'tooling')
        check('electron', 'Electron', 'desktop')
        check('express', 'Express', 'backend')
        check('@nestjs/core', 'NestJS', 'backend')
        check('fastify', 'Fastify', 'backend')
        check('tailwindcss', 'Tailwind CSS', 'frontend')
        check('typescript', 'TypeScript', 'tooling')
        check('jest', 'Jest', 'testing')
        check('vitest', 'Vitest', 'testing')
        check('redux', 'Redux', 'frontend')
        check('zustand', 'Zustand', 'frontend')
        check('prisma', 'Prisma', 'database')
        check('@prisma/client', 'Prisma', 'database')
      } catch {}
    }
  }

  // 2. Python manifests
  const pythonReqCandidates = ['requirements.txt', 'backend/requirements.txt', 'pyproject.toml', 'backend/pyproject.toml', 'Pipfile', 'setup.py']
  for (const pyRel of pythonReqCandidates) {
    const raw = tryRead(pyRel)
    if (raw) {
      const lower = raw.toLowerCase()
      const checkPy = (term, fwName, category) => {
        if (new RegExp(`(?:^|[\\s,=<>~])${term}(?:$|[\\s,=<>~])`, 'm').test(lower)) {
          if (!frameworks.some(f => f.name === fwName)) {
            frameworks.push({ name: fwName, category })
          }
        }
      }
      checkPy('fastapi', 'FastAPI', 'backend')
      checkPy('django', 'Django', 'backend')
      checkPy('flask', 'Flask', 'backend')
      checkPy('sqlalchemy', 'SQLAlchemy', 'database')
      checkPy('pydantic', 'Pydantic', 'tooling')
      checkPy('alembic', 'Alembic', 'database')
      checkPy('pytest', 'pytest', 'testing')
      checkPy('uvicorn', 'Uvicorn', 'backend')
      checkPy('celery', 'Celery', 'backend')
      checkPy('torch', 'PyTorch', 'ai/ml')
      checkPy('tensorflow', 'TensorFlow', 'ai/ml')
    }
  }

  // 3. Rust manifests
  const cargoCandidates = ['Cargo.toml', 'src-tauri/Cargo.toml']
  for (const cargoRel of cargoCandidates) {
    const raw = tryRead(cargoRel)
    if (raw) {
      const lower = raw.toLowerCase()
      if (lower.includes('tokio')) frameworks.push({ name: 'Tokio', category: 'backend' })
      if (lower.includes('axum')) frameworks.push({ name: 'Axum', category: 'backend' })
      if (lower.includes('actix-web')) frameworks.push({ name: 'Actix Web', category: 'backend' })
      if (lower.includes('tauri')) frameworks.push({ name: 'Tauri', category: 'desktop' })
      if (lower.includes('serde')) frameworks.push({ name: 'Serde', category: 'tooling' })
    }
  }

  // 4. Go manifest
  const goMod = tryRead('go.mod')
  if (goMod) {
    const lower = goMod.toLowerCase()
    if (lower.includes('github.com/gin-gonic/gin')) frameworks.push({ name: 'Gin', category: 'backend' })
    if (lower.includes('github.com/gofiber/fiber')) frameworks.push({ name: 'Fiber', category: 'backend' })
    if (lower.includes('github.com/labstack/echo')) frameworks.push({ name: 'Echo', category: 'backend' })
    if (lower.includes('gorm.io/gorm')) frameworks.push({ name: 'GORM', category: 'database' })
  }

  // Entry point identification
  const candidateEntryPoints = [
    'src/main.tsx', 'src/main.ts', 'src/index.tsx', 'src/index.ts', 'src/App.tsx', 'index.html',
    'frontend/src/main.tsx', 'frontend/src/App.tsx',
    'backend/app/main.py', 'app/main.py', 'main.py', 'app.py', 'server.py', 'backend/launcher.py',
    'desktop/main.cjs', 'main.cjs', 'main.js', 'index.js',
    'src/main.rs', 'src/lib.rs', 'main.go', 'cmd/main.go'
  ]
  const filesSet = new Set(files.map(f => f.replace(/\\/g, '/')))
  const entryPoints = candidateEntryPoints.filter(entry => filesSet.has(entry))

  // Top directories
  const topDirs = [...new Set(
    files
      .filter(f => f.includes('/'))
      .map(f => f.split('/')[0])
  )].sort()

  return {
    languages,
    primaryLanguage,
    frameworks,
    entryPoints,
    topDirectories: topDirs,
    totalFiles: files.length,
  }
}

async function analyzeSourceFile(root, relativePath) {
  const { absolutePath, relativePath: safePath } = await assertRegularProjectFile(root, relativePath)
  const raw = await fs.promises.readFile(absolutePath, 'utf8')
  const sanitized = sanitizeContent(raw)
  const content = sanitized.content
  const lines = content.split(/\r?\n/)
  const ext = path.posix.extname(safePath).toLowerCase()
  const language = languageMap[ext] || 'Text'

  let blankLines = 0
  let commentLines = 0
  for (const line of lines) {
    const trimmed = line.trim()
    if (!trimmed) {
      blankLines += 1
    } else if (
      trimmed.startsWith('//') ||
      trimmed.startsWith('#') ||
      trimmed.startsWith('/*') ||
      trimmed.startsWith('*') ||
      trimmed.startsWith('<!--')
    ) {
      commentLines += 1
    }
  }
  const totalLines = lines.length
  const codeLines = Math.max(0, totalLines - blankLines - commentLines)
  const characterCount = content.length
  const estimatedTokens = Math.ceil(characterCount / 4)

  const symbols = {
    imports: [],
    classes: [],
    functions: [],
    types: [],
    exports: [],
  }

  for (let i = 0; i < lines.length; i++) {
    const lineNum = i + 1
    const line = lines[i]

    // Imports
    const jsImportMatch = line.match(/(?:import\s+(?:(?:\*\s+as\s+\w+)|(?:\{[^}]+\})|(?:[A-Za-z0-9_$,\s]+))\s+from\s+['"]([^'"]+)['"])|(?:(?:const|let|var)\s+.*?=\s*require\(['"]([^'"]+)['"]\))/)
    if (jsImportMatch) {
      symbols.imports.push({ module: jsImportMatch[1] || jsImportMatch[2], line: lineNum })
    }
    const pyImportMatch = line.match(/^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import\s+([^#]+)|import\s+([^#]+))/)
    if (pyImportMatch) {
      symbols.imports.push({ module: pyImportMatch[1] || pyImportMatch[3]?.trim(), line: lineNum })
    }

    // Classes
    const classMatch = line.match(/^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z0-9_$]+)/) ||
                       line.match(/^\s*class\s+([A-Za-z0-9_]+)(?:\(([^)]*)\))?:/) ||
                       line.match(/^\s*(?:pub\s+)?(?:struct|enum|trait)\s+([A-Za-z0-9_]+)/)
    if (classMatch) {
      symbols.classes.push({ name: classMatch[1], line: lineNum })
    }

    // Functions
    const fnMatch = line.match(/^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\(/) ||
                    line.match(/^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_$]+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z0-9_$]+)\s*=>/) ||
                    line.match(/^\s*(?:async\s+)?def\s+([A-Za-z0-9_]+)\s*\(/) ||
                    line.match(/^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z0-9_]+)\s*\(/) ||
                    line.match(/^\s*func\s+(?:\([^)]+\)\s+)?([A-Za-z0-9_]+)\s*\(/)
    if (fnMatch) {
      symbols.functions.push({ name: fnMatch[1], line: lineNum })
    }

    // TS Types / Interfaces
    const typeMatch = line.match(/^\s*(?:export\s+)?interface\s+([A-Za-z0-9_$]+)/)
    if (typeMatch) {
      symbols.types.push({ name: typeMatch[1], kind: 'interface', line: lineNum })
    }
    const typeAliasMatch = line.match(/^\s*(?:export\s+)?type\s+([A-Za-z0-9_$]+)\s*=/)
    if (typeAliasMatch) {
      symbols.types.push({ name: typeAliasMatch[1], kind: 'type', line: lineNum })
    }

    // Exports
    const exportMatch = line.match(/^\s*export\s+(?:default\s+)?(?:async\s+)?(?:const|function|class|type|interface|let|var)\s+([A-Za-z0-9_$]+)/)
    if (exportMatch) {
      symbols.exports.push({ name: exportMatch[1], line: lineNum })
    }
  }

  return {
    path: safePath.split(path.sep).join('/'),
    language,
    metrics: {
      totalLines,
      codeLines,
      commentLines,
      blankLines,
      characterCount,
      estimatedTokens,
    },
    symbols,
    containsSensitiveData: sanitized.containsSensitiveData,
  }
}

async function searchWorkspace(root, files, { query, isRegex = false, matchCase = false, filePattern = '', maxResults = 100 } = {}) {
  if (typeof query !== 'string' || !query.trim()) {
    return { query: query || '', totalMatches: 0, results: [] }
  }

  let regex
  try {
    if (isRegex) {
      regex = new RegExp(query, matchCase ? 'g' : 'gi')
    } else {
      const escaped = query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      regex = new RegExp(escaped, matchCase ? 'g' : 'gi')
    }
  } catch (err) {
    throw new Error(`Invalid regular expression: ${err.message}`)
  }

  let patternMatcher = null
  if (filePattern && typeof filePattern === 'string' && filePattern.trim()) {
    const rawPattern = filePattern.trim()
    patternMatcher = (p) => p.toLowerCase().includes(rawPattern.toLowerCase())
  }

  const results = []
  for (const relativePath of files.slice(0, 1000)) {
    if (!isAllowedFile(relativePath)) continue
    if (patternMatcher && !patternMatcher(relativePath)) continue

    try {
      const { absolutePath } = await assertRegularProjectFile(root, relativePath)
      const raw = await fs.promises.readFile(absolutePath, 'utf8')
      const { content } = sanitizeContent(raw)
      const lines = content.split(/\r?\n/)

      for (let i = 0; i < lines.length; i++) {
        const lineText = lines[i]
        regex.lastIndex = 0
        let match
        while ((match = regex.exec(lineText)) !== null) {
          const col = match.index + 1
          const startLine = Math.max(0, i - 1)
          const endLine = Math.min(lines.length - 1, i + 1)
          const snippet = lines.slice(startLine, endLine + 1).join('\n')

          results.push({
            path: relativePath.split(path.sep).join('/'),
            line: i + 1,
            column: col,
            lineContent: lineText.trim(),
            snippet,
            matchLength: match[0].length,
          })

          if (results.length >= maxResults) break
          if (!regex.global) break
        }
        if (results.length >= maxResults) break
      }
    } catch (err) {
      if (err.code !== 'ENOENT') throw err
    }
    if (results.length >= maxResults) break
  }

  return {
    query,
    totalMatches: results.length,
    results,
  }
}

function generateArchitectureSummary(root, workspaceIntel) {
  const projectName = path.basename(root)
  const intel = workspaceIntel || detectLanguagesAndFrameworks(root, [])

  const langTable = intel.languages && intel.languages.length
    ? intel.languages.map(l => `| ${l.language} | ${l.fileCount} | ${l.percentage}% |`).join('\n')
    : '| None detected | 0 | 0% |'

  const frameworksList = intel.frameworks && intel.frameworks.length
    ? intel.frameworks.map(f => `- **${f.name}** (${f.category})${f.version ? ` \`${f.version}\`` : ''}`).join('\n')
    : '- None detected'

  const entryPointsList = intel.entryPoints && intel.entryPoints.length
    ? intel.entryPoints.map(e => `- \`${e}\``).join('\n')
    : '- No standard entry points detected'

  const topDirsList = intel.topDirectories && intel.topDirectories.length
    ? intel.topDirectories.map(d => `- \`${d}/\``).join('\n')
    : '- Flat directory structure'

  return `# Architecture Summary: ${projectName}

## 1. Project Overview
- **Name:** ${projectName}
- **Root Path:** \`${root}\`
- **Total Indexed Files:** ${intel.totalFiles || 0}
- **Primary Language:** ${intel.primaryLanguage || 'Unknown'}

## 2. Technology Stack
### Languages
| Language | File Count | Share |
| :--- | :--- | :--- |
${langTable}

### Detected Frameworks & Libraries
${frameworksList}

## 3. Structural Breakdown
### Core Directories
${topDirsList}

### Key Entry Points
${entryPointsList}

## 4. Verification & Testing Infrastructure
- Automated test runners and commands are detected dynamically via configuration manifests.

## 5. Security & Boundary Guardrails
- **Excluded Directories:** \`node_modules\`, \`.git\`, \`.venv\`, \`build\`, \`dist\`, \`target\`, \`__pycache__\`, and caches.
- **Sensitive File Policy:** \`.env*\`, private keys (\`*.pem\`, \`*.key\`), and credentials are automatically excluded and redacted.
- **Filesystem Isolation:** All reads and writes are restricted strictly to the workspace root with symlink protection.
`
}

async function getWorkspaceIntelligence(root, files) {
  const intel = detectLanguagesAndFrameworks(root, files)
  const summary = generateArchitectureSummary(root, intel)
  const testCommands = detectTestCommands(root, files)
  return {
    ...intel,
    testCommands,
    summary,
  }
}

async function readEditorFile(root, relativePath) {
  const { absolutePath, relativePath: safePath } = await assertRegularProjectFile(root, relativePath, { maxSize: 200000 })
  const rawContent = await fs.promises.readFile(absolutePath, 'utf8')
  const sanitized = sanitizeContent(rawContent)
  return {
    path: safePath.split(path.sep).join('/'),
    content: sanitized.content,
    containsSensitiveData: sanitized.containsSensitiveData,
    truncated: false,
  }
}

async function createProjectFile(root, relativePath, content = '') {
  if (typeof content !== 'string' || content.length > 200000) {
    throw new Error('Invalid file content.')
  }
  if (sanitizeContent(content).containsSensitiveData) {
    throw new Error('File content cannot contain sensitive values.')
  }
  const absolutePath = resolveProjectPath(root, relativePath)
  const segments = relativePath.split(/[\\/]/)
  let current = root
  for (const segment of segments.slice(0, -1)) {
    current = path.join(current, segment)
    try {
      const stat = await fs.promises.lstat(current)
      if (stat.isSymbolicLink() || !stat.isDirectory()) {
        throw new Error('Target folder cannot contain symbolic links or non-directory segments.')
      }
    } catch (err) {
      if (err.code === 'ENOENT') {
        await fs.promises.mkdir(current)
      } else {
        throw err
      }
    }
  }
  const rootRealPath = await fs.promises.realpath(root)
  const parentRealPath = await fs.promises.realpath(path.dirname(absolutePath))
  const relParent = path.relative(rootRealPath, parentRealPath)
  if (relParent.startsWith(`..${path.sep}`) || relParent === '..' || path.isAbsolute(relParent)) {
    throw new Error('File must stay inside the selected folder.')
  }
  await fs.promises.writeFile(absolutePath, content, { encoding: 'utf8', flag: 'wx' })
  return { path: path.relative(root, absolutePath).split(path.sep).join('/') }
}

async function deleteProjectFile(root, backupRoot, relativePath, approved) {
  if (approved !== true) throw new Error('Deleting a project file requires explicit approval.')
  const { absolutePath, relativePath: safePath } = await assertRegularProjectFile(root, relativePath, { maxSize: 200000 })
  const backupPath = path.join(backupRoot, new Date().toISOString().replace(/[:.]/g, '-'), ...safePath.split(path.sep))
  await ensureSafeBackupDirectory(backupRoot, path.dirname(backupPath))
  await fs.promises.copyFile(absolutePath, backupPath, fs.constants.COPYFILE_EXCL)
  await fs.promises.unlink(absolutePath)
  return { deleted: true, path: safePath.split(path.sep).join('/'), backupPath }
}

async function renameProjectFile(root, backupRoot, relativePath, newName, approved) {
  if (approved !== true) throw new Error('Renaming a project file requires explicit approval.')
  if (typeof newName !== 'string' || !newName.trim() || /[\\/:]/.test(newName) || newName === '.' || newName === '..') {
    throw new Error('Enter a valid file name without a path.')
  }
  const source = await assertRegularProjectFile(root, relativePath, { maxSize: 20_000_000 })
  const normalizedName = newName.trim()
  const destinationRelative = path.posix.join(path.posix.dirname(source.relativePath.split(path.sep).join('/')), normalizedName)
  const destinationPath = resolveProjectPath(root, destinationRelative)
  if (path.dirname(source.absolutePath) !== path.dirname(destinationPath)) {
    throw new Error('Renaming must keep the file in its current project folder.')
  }
  try {
    await fs.promises.lstat(destinationPath)
    throw new Error('A file with that name already exists.')
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
  }

  const original = await fs.promises.readFile(source.absolutePath)
  const backupPath = path.join(backupRoot, new Date().toISOString().replace(/[:.]/g, '-'), ...source.relativePath.split(path.sep))
  await ensureSafeBackupDirectory(backupRoot, path.dirname(backupPath))
  await fs.promises.copyFile(source.absolutePath, backupPath, fs.constants.COPYFILE_EXCL)
  const backup = await fs.promises.readFile(backupPath)
  if (!backup.equals(original)) throw new Error('File changed while its backup was being created; no rename was applied.')
  const current = await fs.promises.readFile(source.absolutePath)
  if (!current.equals(original)) throw new Error('File changed before it could be renamed; refresh and retry.')
  try {
    await fs.promises.lstat(destinationPath)
    throw new Error('A file with that name already exists.')
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
  }
  await fs.promises.rename(source.absolutePath, destinationPath)
  return {
    renamed: true,
    path: destinationRelative,
    previousPath: source.relativePath.split(path.sep).join('/'),
    backupPath,
  }
}

const READONLY_TERMINAL_PREFIXES = [
  'git status',
  'git diff',
  'git log',
  'git show',
  'python --version',
  'node --version',
  'npm --version',
]

const ALLOWED_TERMINAL_BINARIES = new Set([
  'git',
  'npm',
  'npx',
  'node',
  'python',
  'python3',
  'pytest',
  'ruff',
  'cargo',
  'go',
])

const AGENT_COMMAND_PREFIXES = [
  'pytest',
  'python -m pytest',
  'python3 -m pytest',
  'python -m unittest',
  'python3 -m unittest',
  'python -m py_compile',
  'python3 -m py_compile',
  'python -m mypy',
  'python -m ruff',
  'ruff check',
  'python -m flake8',
  'npm test',
  'npm run test',
  'npm install',
  'npm run dev',
  'npm run build',
  'npm run lint',
  'npm run check',
  'npm run typecheck',
  'npm run type-check',
  'npx tsc',
  'npx vitest',
  'npx jest',
  'npx eslint',
  'node --test',
  'cargo test',
  'cargo check',
  'go test',
  'git status',
  'git diff',
  'git log',
  'git branch',
  'git commit',
  'git show',
]

function validateGitCommand(args) {
  const subcommand = (args[0] || '').toLowerCase()
  if (!['status', 'diff', 'log', 'branch', 'commit', 'show'].includes(subcommand)) {
    throw new Error(`Git subcommand '${subcommand || '(empty)'}' is not permitted.`)
  }
  if (subcommand === 'branch') {
    if (args.length === 1) return
    const name = args[1]
    if (args.length !== 2 || !/^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$/.test(name) || name.includes('..') || name.endsWith('/')) {
      throw new Error('Only listing branches or creating one new branch is permitted; branch deletion and option flags are blocked.')
    }
  }
  if (subcommand === 'commit') {
    if (args.length !== 3 || args[1] !== '-m' || !args[2].trim()) {
      throw new Error('Only `git commit -m "message"` is permitted; amend, reset, and other commit options are blocked.')
    }
  }
}

function splitCommandArgs(commandString) {
  if (typeof commandString !== 'string' || !commandString.trim() || commandString.length > 1000) {
    throw new Error('Enter a valid command (max 1,000 characters).')
  }
  if (/[;&|`$><%!\^\u0000\r\n]/.test(commandString)) {
    throw new Error('Shell chaining, pipes, and redirections are not permitted.')
  }
  const args = []
  let current = ''
  let quote = null
  for (let i = 0; i < commandString.length; i += 1) {
    const ch = commandString[i]
    if (quote) {
      if (ch === quote) quote = null
      else current += ch
    } else if (ch === '"' || ch === "'") {
      quote = ch
    } else if (/\s/.test(ch)) {
      if (current) {
        args.push(current)
        current = ''
      }
    } else {
      current += ch
    }
  }
  if (quote) throw new Error('Unclosed quote in command.')
  if (current) args.push(current)
  if (!args.length) throw new Error('Empty command.')

  const binary = path.basename(args[0]).toLowerCase().replace(/\.(exe|cmd|bat)$/, '')
  if (!ALLOWED_TERMINAL_BINARIES.has(binary)) {
    throw new Error(`Command '${args[0]}' is not permitted. Supported: ${[...ALLOWED_TERMINAL_BINARIES].join(', ')}`)
  }
  if (binary === 'git') validateGitCommand(args.slice(1))
  const normalized = commandString.trim().toLowerCase()
  const isReadOnly = READONLY_TERMINAL_PREFIXES.some(prefix => normalized === prefix || normalized.startsWith(`${prefix} `))
  return { executable: args[0], binary, args: args.slice(1), isReadOnly }
}

function validateAgentCommand(commandString) {
  const parsed = splitCommandArgs(commandString)
  const normalized = commandString.trim()
  if (!AGENT_COMMAND_PREFIXES.some(prefix => normalized === prefix || normalized.startsWith(`${prefix} `))) {
    throw new Error('This development command is not on Nova’s agent allow-list.')
  }
  return parsed
}

function parseGitStatusOutput(rawOutput) {
  const lines = (rawOutput || '').split(/\r?\n/).filter(Boolean)
  let branch = ''
  const files = []
  for (const line of lines) {
    if (line.startsWith('## ')) {
      branch = line.slice(3).trim()
      continue
    }
    if (line.length >= 4) {
      const x = line[0]
      const y = line[1]
      const filePath = line.slice(3).trim()
      files.push({
        path: filePath,
        indexStatus: x,
        worktreeStatus: y,
        status: `${x}${y}`.trim() || 'M',
      })
    }
  }
  return { branch, files }
}

module.exports = {
  analyzeSourceFile,
  applyApprovedChange,
  approvedTestCommand,
  collectIndexFiles,
  createProjectFile,
  deleteProjectFile,
  detectLanguagesAndFrameworks,
  detectTestCommands,
  generateArchitectureSummary,
  getWorkspaceIntelligence,
  isAllowedFile,
  parseGitStatusOutput,
  readEditorFile,
  readProjectFiles,
  renameProjectFile,
  relatedProjectPaths,
  resolveProjectPath,
  scanProject,
  sanitizeContent,
  searchProjectFiles,
  searchWorkspace,
  splitCommandArgs,
  testEnvironment,
  validateAgentCommand,
  validateProposedChange,
  retrieveRelevantFiles,
}
