const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const access = require('../project-access.cjs')

async function withWorkspace(run) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'nova-intel-'))
  try {
    await run(root)
  } finally {
    await fs.rm(root, { recursive: true, force: true })
  }
}

test('detects programming languages and computes distribution percentages', async () => {
  await withWorkspace(async root => {
    await fs.mkdir(path.join(root, 'src'), { recursive: true })
    await fs.mkdir(path.join(root, 'scripts'), { recursive: true })

    await fs.writeFile(path.join(root, 'src', 'index.ts'), 'export const hello = "world"')
    await fs.writeFile(path.join(root, 'src', 'component.tsx'), 'export const Button = () => <button />')
    await fs.writeFile(path.join(root, 'src', 'utils.js'), 'module.exports = {}')
    await fs.writeFile(path.join(root, 'scripts', 'build.py'), 'print("Building")')
    await fs.writeFile(path.join(root, 'README.md'), '# Project')

    const project = await access.scanProject(root)
    assert.equal(project.files.length, 5)

    const intel = access.detectLanguagesAndFrameworks(root, project.files)
    assert.equal(intel.totalFiles, 5)

    const langNames = intel.languages.map(l => l.language)
    assert.ok(langNames.includes('TypeScript'))
    assert.ok(langNames.includes('TypeScript (React)'))
    assert.ok(langNames.includes('JavaScript'))
    assert.ok(langNames.includes('Python'))
    assert.ok(langNames.includes('Markdown'))

    const totalPercentage = intel.languages.reduce((sum, l) => sum + l.percentage, 0)
    assert.ok(Math.abs(totalPercentage - 100) < 1.0, `Expected total percentage near 100%, got ${totalPercentage}`)
  })
})

test('detects frameworks across package.json and requirements.txt', async () => {
  await withWorkspace(async root => {
    await fs.mkdir(path.join(root, 'frontend', 'src'), { recursive: true })
    await fs.mkdir(path.join(root, 'backend', 'app'), { recursive: true })

    await fs.writeFile(
      path.join(root, 'frontend', 'package.json'),
      JSON.stringify({
        dependencies: { react: '^18.3.1', 'react-dom': '^18.3.1' },
        devDependencies: { vite: '^6.0.0', typescript: '^5.0.0', tailwindcss: '^3.0.0' },
      })
    )
    await fs.writeFile(
      path.join(root, 'backend', 'requirements.txt'),
      'fastapi>=0.115.0\nuvicorn>=0.30.0\nsqlalchemy>=2.0.0\npytest>=8.0.0\n'
    )
    await fs.writeFile(path.join(root, 'frontend', 'src', 'main.tsx'), 'console.log("main")')
    await fs.writeFile(path.join(root, 'backend', 'app', 'main.py'), 'print("backend")')

    const project = await access.scanProject(root)
    const intel = access.detectLanguagesAndFrameworks(root, project.files)

    const frameworkNames = intel.frameworks.map(f => f.name)
    assert.ok(frameworkNames.includes('React'), 'Should detect React')
    assert.ok(frameworkNames.includes('Vite'), 'Should detect Vite')
    assert.ok(frameworkNames.includes('Tailwind CSS'), 'Should detect Tailwind CSS')
    assert.ok(frameworkNames.includes('FastAPI'), 'Should detect FastAPI')
    assert.ok(frameworkNames.includes('SQLAlchemy'), 'Should detect SQLAlchemy')

    assert.ok(intel.entryPoints.includes('frontend/src/main.tsx'), 'Should detect frontend entry point')
    assert.ok(intel.entryPoints.includes('backend/app/main.py'), 'Should detect backend entry point')
    assert.ok(intel.topDirectories.includes('frontend'))
    assert.ok(intel.topDirectories.includes('backend'))
  })
})

test('analyzes source files, metrics, and extracts symbols with line coordinates', async () => {
  await withWorkspace(async root => {
    const tsCode = [
      'import { useState, useEffect } from "react"',
      'import axios from "axios"',
      '',
      '// User profile interface',
      'export interface UserProfile {',
      '  id: string',
      '  name: string',
      '}',
      '',
      'export type UserRole = "admin" | "member"',
      '',
      'export class UserManager {',
      '  private users: UserProfile[] = []',
      '}',
      '',
      'export async function fetchUserData(id: string): Promise<UserProfile> {',
      '  return { id, name: "Nova" }',
      '}',
      '',
      'export const computeScore = (val: number) => {',
      '  return val * 2',
      '}',
    ].join('\n')

    await fs.writeFile(path.join(root, 'user.ts'), tsCode)

    const analysis = await access.analyzeSourceFile(root, 'user.ts')
    assert.equal(analysis.language, 'TypeScript')
    assert.equal(analysis.metrics.totalLines, 22)
    assert.ok(analysis.metrics.codeLines > 10)
    assert.ok(analysis.metrics.estimatedTokens > 0)

    // Symbol verification
    const importModules = analysis.symbols.imports.map(i => i.module)
    assert.ok(importModules.includes('react'))
    assert.ok(importModules.includes('axios'))

    const classNames = analysis.symbols.classes.map(c => c.name)
    assert.ok(classNames.includes('UserManager'))

    const fnNames = analysis.symbols.functions.map(f => f.name)
    assert.ok(fnNames.includes('fetchUserData'))
    assert.ok(fnNames.includes('computeScore'))

    const typeNames = analysis.symbols.types.map(t => t.name)
    assert.ok(typeNames.includes('UserProfile'))
    assert.ok(typeNames.includes('UserRole'))

    const exportNames = analysis.symbols.exports.map(e => e.name)
    assert.ok(exportNames.includes('UserProfile'))
    assert.ok(exportNames.includes('UserManager'))
    assert.ok(exportNames.includes('fetchUserData'))
  })
})

test('searches workspace with exact string, regex, case sensitivity and line snippets', async () => {
  await withWorkspace(async root => {
    await fs.mkdir(path.join(root, 'src'), { recursive: true })
    await fs.writeFile(
      path.join(root, 'src', 'app.ts'),
      '// Line 1\nconst APP_NAME = "Nova Desktop"\nconsole.log(APP_NAME)\n// Line 4'
    )
    await fs.writeFile(
      path.join(root, 'src', 'config.ts'),
      'export const app_name = "nova-lowercase"\nexport const port = 8080'
    )

    const project = await access.scanProject(root)

    // 1. Case-sensitive exact search
    const exactSearch = await access.searchWorkspace(root, project.files, {
      query: 'APP_NAME',
      matchCase: true,
      isRegex: false,
    })
    assert.equal(exactSearch.totalMatches, 2)
    assert.equal(exactSearch.results[0].path, 'src/app.ts')
    assert.equal(exactSearch.results[0].line, 2)
    assert.equal(exactSearch.results[1].line, 3)

    // 2. Case-insensitive search
    const ciSearch = await access.searchWorkspace(root, project.files, {
      query: 'app_name',
      matchCase: false,
      isRegex: false,
    })
    assert.equal(ciSearch.totalMatches, 3)

    // 3. Regex search
    const regexSearch = await access.searchWorkspace(root, project.files, {
      query: 'port\\s*=\\s*\\d+',
      matchCase: false,
      isRegex: true,
    })
    assert.equal(regexSearch.totalMatches, 1)
    assert.equal(regexSearch.results[0].path, 'src/config.ts')
    assert.equal(regexSearch.results[0].line, 2)
    assert.match(regexSearch.results[0].lineContent, /port = 8080/)

    // 4. File pattern filter
    const filteredSearch = await access.searchWorkspace(root, project.files, {
      query: 'nova',
      matchCase: false,
      filePattern: 'config.ts',
    })
    assert.equal(filteredSearch.totalMatches, 1)
    assert.equal(filteredSearch.results[0].path, 'src/config.ts')
  })
})

test('generates a comprehensive markdown architecture summary', async () => {
  await withWorkspace(async root => {
    await fs.mkdir(path.join(root, 'src'), { recursive: true })
    await fs.writeFile(path.join(root, 'package.json'), JSON.stringify({ dependencies: { react: '^18.0.0' } }))
    await fs.writeFile(path.join(root, 'src', 'main.tsx'), 'console.log("App")')

    const intel = await access.getWorkspaceIntelligence(root, ['package.json', 'src/main.tsx'])
    assert.ok(intel.summary, 'Summary should be generated')
    assert.match(intel.summary, /# Architecture Summary:/)
    assert.match(intel.summary, /Primary Language:/)
    assert.match(intel.summary, /React/)
    assert.match(intel.summary, /Security & Boundary Guardrails/)
    assert.match(intel.summary, /node_modules/)
  })
})

test('strictly excludes secret files and ignore directories from indexing', async () => {
  await withWorkspace(async root => {
    await fs.mkdir(path.join(root, 'node_modules', 'dep'), { recursive: true })
    await fs.mkdir(path.join(root, '.git', 'objects'), { recursive: true })
    await fs.mkdir(path.join(root, '.venv', 'bin'), { recursive: true })
    await fs.mkdir(path.join(root, 'dist'), { recursive: true })
    await fs.mkdir(path.join(root, 'src'), { recursive: true })

    await fs.writeFile(path.join(root, 'node_modules', 'dep', 'index.js'), 'bad')
    await fs.writeFile(path.join(root, '.git', 'objects', 'blob'), 'bad')
    await fs.writeFile(path.join(root, '.venv', 'bin', 'python.py'), 'bad')
    await fs.writeFile(path.join(root, 'dist', 'bundle.js'), 'bad')
    await fs.writeFile(path.join(root, '.env'), 'SECRET_KEY=12345')
    await fs.writeFile(path.join(root, '.env.local'), 'API_KEY=secret')
    await fs.writeFile(path.join(root, 'id_rsa'), '-----BEGIN RSA PRIVATE KEY-----')
    await fs.writeFile(path.join(root, 'src', 'main.ts'), 'console.log("clean")')

    const project = await access.scanProject(root)
    assert.deepEqual(project.files, ['src/main.ts'], 'Only allowed non-ignored, non-secret files must be indexed')
  })
})
