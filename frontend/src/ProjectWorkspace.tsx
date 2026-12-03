import { useEffect, useMemo, useState } from 'react'
import {
  Activity, Check, ChevronDown, ChevronRight, Copy, Edit3, FileCode2, FilePlus2,
  Folder, FolderOpen, GitBranch, Play, RefreshCw, Save, Search, ShieldCheck, Sparkles,
  Terminal, Trash2, WandSparkles, X
} from 'lucide-react'
import {
  apiAtBaseUrl, fetchProjectMemory, fetchRepositoryIndex, getApiBaseUrl, isLocalApiBaseUrl,
  saveProjectMemory, type ProjectMemoryRecord, type RepositoryIndex,
} from './api'
import { DiffViewer } from './CodingAgentPanel'

// NOTE: if these three types are already declared globally (e.g. in a .d.ts for window.novaDesktop),
// delete them here so there is one source of truth.
type WorkspaceIntelligence = {
  primaryLanguage?: string
  frameworks: { name: string; category: string; version?: string }[]
  entryPoints: string[]
}
type WorkspaceSearchMatch = { path: string; line: number; column: number; lineContent: string }
type SourceFileAnalysis = {
  language: string
  metrics: { totalLines: number; codeLines: number; estimatedTokens: number }
  symbols: {
    functions: { name: string; line: number }[]
    classes: { name: string; line: number }[]
    types: { name: string; line: number; kind: string }[]
  }
}

type Project = { id: string; name: string; files: string[]; intelligence?: WorkspaceIntelligence }
type ProjectFile = { path: string; content: string; containsSensitiveData?: boolean; truncated?: boolean }
type Proposal = { path: string; original_content: string; proposed_content: string; summary: string }
type TestCommand = { id: string; label: string }
type Props = {
  project: Project | null
  selectedPaths: string[]
  onChooseProject: () => void
  onAttachToChat: () => void
  onRefresh: () => Promise<void>
  onTogglePath: (path: string) => void
  onSendToCodingAgent?: (prompt: string) => void
}
type TreeNode = { name: string; path: string; files: string[]; folders: Map<string, TreeNode> }

function splitLines(value: string): string[] {
  return value.split('\n').map(line => line.trim()).filter(Boolean).slice(0, 50)
}

function makeTree(files: string[]): TreeNode {
  const root: TreeNode = { name: '', path: '', files: [], folders: new Map() }
  for (const file of files) {
    const segments = file.split('/')
    let node = root
    for (const folder of segments.slice(0, -1)) {
      if (!node.folders.has(folder)) {
        node.folders.set(folder, {
          name: folder,
          path: node.path ? `${node.path}/${folder}` : folder,
          files: [],
          folders: new Map(),
        })
      }
      node = node.folders.get(folder)!
    }
    node.files.push(segments[segments.length - 1])
  }
  return root
}

function buildArchitectureSummary(
  project: Project,
  tree: TreeNode,
  intelligence: WorkspaceIntelligence | null,
  intel: RepositoryIndex | null,
  conventions: string,
  decisions: string,
  knownIssues: string,
): string {
  const lines: string[] = []
  lines.push(`# ${project.name} – Architecture Summary`, '')
  lines.push(`- Supported files: ${project.files.length}`)
  if (intelligence?.primaryLanguage) lines.push(`- Primary language: ${intelligence.primaryLanguage}`)
  if (intelligence?.frameworks.length) {
    lines.push(`- Frameworks: ${intelligence.frameworks.map(f => f.name).join(', ')}`)
  }
  if (intelligence?.entryPoints.length) {
    lines.push(`- Entry points: ${intelligence.entryPoints.join(', ')}`)
  }

  const folders = [...tree.folders.values()].sort((a, b) => a.name.localeCompare(b.name))
  if (folders.length) {
    lines.push('', '## Top-level folders')
    for (const folder of folders) lines.push(`- ${folder.name}/`)
  }

  if (intel) {
    lines.push('', '## Repository index')
    lines.push(`- Modules: ${intel.indexed_files}`)
    lines.push(`- Lines: ${intel.total_lines}`)
    lines.push(`- Languages: ${Object.keys(intel.languages).join(', ')}`)
    if (intel.frameworks.length) lines.push(`- Detected frameworks: ${intel.frameworks.join(', ')}`)
    if (intel.entry_points.length) lines.push(`- Index entry points: ${intel.entry_points.join(', ')}`)
    if (intel.hotspots.length) {
      lines.push('', '### Most imported modules')
      for (const item of intel.hotspots.slice(0, 5)) lines.push(`- ${item.path} (${item.imported_by})`)
    }
  } else {
    lines.push('', '_Run "Analyse repository" in Code Explorer for module and import details._')
  }

  if (conventions.trim()) lines.push('', '## Conventions', conventions.trim())
  const decisionList = splitLines(decisions)
  if (decisionList.length) {
    lines.push('', '## Decisions')
    for (const item of decisionList) lines.push(`- ${item}`)
  }
  const issueList = splitLines(knownIssues)
  if (issueList.length) {
    lines.push('', '## Known issues')
    for (const item of issueList) lines.push(`- ${item}`)
  }
  return lines.join('\n')
}

function ProjectTree({
  node,
  depth,
  activePath,
  selectedPaths,
  onSelect,
  onTogglePath,
}: {
  node: TreeNode
  depth: number
  activePath: string
  selectedPaths: string[]
  onSelect: (path: string) => void
  onTogglePath: (path: string) => void
}) {
  const [expanded, setExpanded] = useState(true)
  return (
    <div>
      {node.path && (
        <button
          className="project-tree-folder"
          style={{ paddingLeft: `${12 + depth * 14}px` }}
          onClick={() => setExpanded(value => !value)}
        >
          {expanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          <Folder size={14} />
          <span>{node.name}</span>
        </button>
      )}
      {(expanded || !node.path) && (
        <>
          {[...node.folders.values()]
            .sort((a, b) => a.name.localeCompare(b.name))
            .map(folder => (
              <ProjectTree
                key={folder.path}
                node={folder}
                depth={depth + 1}
                activePath={activePath}
                selectedPaths={selectedPaths}
                onSelect={onSelect}
                onTogglePath={onTogglePath}
              />
            ))}
          {[...node.files].sort().map(name => {
            const path = node.path ? `${node.path}/${name}` : name
            return (
              <div
                className={`project-tree-file ${activePath === path ? 'active' : ''}`}
                style={{ paddingLeft: `${24 + depth * 14}px` }}
                key={path}
              >
                <input
                  type="checkbox"
                  checked={selectedPaths.includes(path)}
                  onChange={() => onTogglePath(path)}
                  aria-label={`Select ${path} for AI context`}
                />
                <button onClick={() => onSelect(path)}>
                  <FileCode2 size={13} />
                  <span>{name}</span>
                </button>
              </div>
            )
          })}
        </>
      )}
    </div>
  )
}

export default function ProjectWorkspace({
  project,
  selectedPaths,
  onChooseProject,
  onAttachToChat,
  onRefresh,
  onTogglePath,
  onSendToCodingAgent,
}: Props) {
  const [activeTab, setActiveTab] = useState<'explorer' | 'git' | 'terminal' | 'architecture'>('explorer')

  // Search states
  const [searchMode, setSearchMode] = useState<'quick' | 'advanced'>('quick')
  const [query, setQuery] = useState('')
  const [isRegex, setIsRegex] = useState(false)
  const [matchCase, setMatchCase] = useState(false)
  const [filePattern, setFilePattern] = useState('')
  const [results, setResults] = useState<{ path: string; score: number; snippet: string }[]>([])
  const [advancedMatches, setAdvancedMatches] = useState<WorkspaceSearchMatch[]>([])

  // File viewing, editing & analysis states
  const [activePath, setActivePath] = useState('')
  const [activeFile, setActiveFile] = useState<ProjectFile | null>(null)
  const [isEditingFile, setIsEditingFile] = useState(false)
  const [editorText, setEditorText] = useState('')
  const [newFilePath, setNewFilePath] = useState('')
  const [showNewFileRow, setShowNewFileRow] = useState(false)
  const [editorBusy, setEditorBusy] = useState(false)
  const [editorNotice, setEditorNotice] = useState('')
  const [fileAnalysis, setFileAnalysis] = useState<SourceFileAnalysis | null>(null)
  const [showSymbols, setShowSymbols] = useState(true)

  // Git integration states
  const [gitStatusData, setGitStatusData] = useState<GitStatusResult | null>(null)
  const [gitDiffText, setGitDiffText] = useState('')
  const [gitCommits, setGitCommits] = useState<string[]>([])
  const [gitSelectedPath, setGitSelectedPath] = useState<string | undefined>(undefined)
  const [gitBusy, setGitBusy] = useState(false)
  const [gitReview, setGitReview] = useState<{ summary: string; overall_risk: string; findings: any[] } | null>(null)

  // Terminal states
  const [termCommand, setTermCommand] = useState('git status')
  const [termRunning, setTermRunning] = useState(false)
  const [termHistory, setTermHistory] = useState<{ command: string; exitCode: number | null; output: string }[]>([])

  // Proposals & tests
  const [task, setTask] = useState('')
  const [proposals, setProposals] = useState<Proposal[]>([])
  const [busy, setBusy] = useState(false)
  const [commands, setCommands] = useState<TestCommand[]>([])
  const [testResult, setTestResult] = useState('')
  const [testOutput, setTestOutput] = useState('')
  const [explanation, setExplanation] = useState('')
  const [error, setError] = useState('')

  // Repository intelligence & project memory
  const [intel, setIntel] = useState<RepositoryIndex | null>(null)
  const [intelFiles, setIntelFiles] = useState<ProjectFile[]>([])
  const [memory, setMemory] = useState<ProjectMemoryRecord | null>(null)
  const [conventions, setConventions] = useState('')
  const [decisions, setDecisions] = useState('')
  const [knownIssues, setKnownIssues] = useState('')
  const [intelBusy, setIntelBusy] = useState(false)
  const [copiedSummary, setCopiedSummary] = useState(false)

  const tree = useMemo(() => makeTree(project?.files || []), [project?.files])
  const intelligence = project?.intelligence ?? null
  const archSummary = useMemo(
    () => (project ? buildArchitectureSummary(project, tree, intelligence, intel, conventions, decisions, knownIssues) : ''),
    [project, tree, intelligence, intel, conventions, decisions, knownIssues],
  )

  // Reset file/test state and load test commands when project changes
  useEffect(() => {
    setActivePath('')
    setActiveFile(null)
    setFileAnalysis(null)
    setProposals([])
    setTestResult('')
    setTestOutput('')
    setExplanation('')
    if (!project || !window.novaDesktop?.listProjectTests) { setCommands([]); return }
    void window.novaDesktop.listProjectTests(project.id)
      .then(setCommands)
      .catch(e => setError(e instanceof Error ? e.message : 'Could not inspect test commands'))
  }, [project?.name, project?.files])

  // Load stored project memory when project changes
  useEffect(() => {
    setIntel(null)
    setIntelFiles([])
    setMemory(null)
    setConventions('')
    setDecisions('')
    setKnownIssues('')
    if (!project) return
    let cancelled = false
    void (async () => {
      try {
        const base = await getApiBaseUrl()
        if (!isLocalApiBaseUrl(base)) return
        const stored = await fetchProjectMemory(base, project.name)
        if (cancelled || !stored) return
        setMemory(stored)
        setConventions(stored.conventions)
        setDecisions(stored.decisions.join('\n'))
        setKnownIssues(stored.known_issues.join('\n'))
        if (stored.index && 'files' in stored.index) setIntel(stored.index as RepositoryIndex)
      } catch { /* stored project memory is optional */ }
    })()
    return () => { cancelled = true }
  }, [project?.name])

  // Quick / advanced search (debounced)
  useEffect(() => {
    let cancelled = false
    if (!project || !query.trim() || !window.novaDesktop) {
      setResults([])
      setAdvancedMatches([])
      return
    }

    const timer = window.setTimeout(() => {
      if (searchMode === 'advanced' && window.novaDesktop?.searchWorkspace) {
        void window.novaDesktop
          .searchWorkspace(project.id, { query, isRegex, matchCase, filePattern })
          .then(data => {
            if (!cancelled) setAdvancedMatches(data.results || [])
          })
          .catch(e => {
            if (!cancelled) setError(e instanceof Error ? e.message : 'Advanced workspace search failed')
          })
      } else if (window.novaDesktop?.searchProjectFiles) {
        void window.novaDesktop
          .searchProjectFiles(project.id, project.files, query)
          .then(items => {
            if (!cancelled) setResults(items)
          })
          .catch(e => {
            if (!cancelled) setError(e instanceof Error ? e.message : 'Project search failed')
          })
      }
    }, 180)

    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [project, query, searchMode, isRegex, matchCase, filePattern])

  async function openFile(path: string) {
    if (!window.novaDesktop || !project) return
    setActivePath(path)
    setIsEditingFile(false)
    setEditorNotice('')
    setError('')
    try {
      const file = window.novaDesktop.readEditorFile
        ? await window.novaDesktop.readEditorFile(project.id, path)
        : (await window.novaDesktop.readProjectFiles(project.id, [path]))[0]
      setActiveFile(file || null)
      setEditorText(file?.content || '')

      if (window.novaDesktop.analyzeSourceFile) {
        try {
          const analysis = await window.novaDesktop.analyzeSourceFile(project.id, path)
          setFileAnalysis(analysis)
        } catch {
          setFileAnalysis(null)
        }
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not read project file')
    }
  }

  async function saveActiveFile() {
    if (!window.novaDesktop?.saveEditorFile || !project || !activePath || !activeFile) return
    setEditorBusy(true)
    setError('')
    setEditorNotice('')
    try {
      const res = await window.novaDesktop.saveEditorFile(project.id, {
        path: activePath,
        originalContent: activeFile.content,
        proposedContent: editorText,
      })
      if (res.saved) {
        setActiveFile({ ...activeFile, content: editorText })
        setIsEditingFile(false)
        setEditorNotice('Saved with backup.')
        await onRefresh()
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not save file')
    } finally {
      setEditorBusy(false)
    }
  }

  async function createNewFile() {
    if (!window.novaDesktop?.createProjectFile || !project || !newFilePath.trim()) return
    setEditorBusy(true)
    setError('')
    try {
      const res = await window.novaDesktop.createProjectFile(project.id, newFilePath.trim(), '')
      setNewFilePath('')
      setShowNewFileRow(false)
      await onRefresh()
      await openFile(res.path)
      setIsEditingFile(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not create file')
    } finally {
      setEditorBusy(false)
    }
  }

  async function deleteActiveFile() {
    if (!window.novaDesktop?.deleteProjectFile || !project || !activePath) return
    setEditorBusy(true)
    setError('')
    try {
      const res = await window.novaDesktop.deleteProjectFile(project.id, activePath)
      if (res.deleted) {
        setActivePath('')
        setActiveFile(null)
        setFileAnalysis(null)
        setIsEditingFile(false)
        await onRefresh()
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not delete file')
    } finally {
      setEditorBusy(false)
    }
  }

  async function renameActiveFile() {
    if (!window.novaDesktop?.renameProjectFile || !project || !activePath) return
    if (isEditingFile && activeFile && editorText !== activeFile.content) {
      setError('Save or discard the current edits before renaming this file.')
      return
    }
    const currentName = activePath.split('/').pop() || activePath
    const newName = window.prompt('New file name (same project folder)', currentName)?.trim()
    if (!newName || newName === currentName) return
    setEditorBusy(true)
    setError('')
    try {
      const result = await window.novaDesktop.renameProjectFile(project.id, activePath, newName)
      if (result.renamed && result.path) {
        setEditorNotice(`Renamed with backup: ${result.previousPath} → ${result.path}`)
        await onRefresh()
        await openFile(result.path)
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not rename file')
    } finally {
      setEditorBusy(false)
    }
  }

  async function refreshGit(targetPath?: string) {
    if (!window.novaDesktop?.gitStatus || !project) return
    setGitBusy(true)
    setError('')
    setGitReview(null)
    try {
      const [statusRes, diffRes, logRes] = await Promise.all([
        window.novaDesktop.gitStatus(project.id),
        window.novaDesktop.gitDiff ? window.novaDesktop.gitDiff(project.id, targetPath) : Promise.resolve({ exitCode: 0, diff: '' }),
        window.novaDesktop.gitLog ? window.novaDesktop.gitLog(project.id, 15) : Promise.resolve({ exitCode: 0, commits: [], raw: '' }),
      ])
      setGitStatusData(statusRes)
      setGitSelectedPath(targetPath)
      setGitDiffText(diffRes.diff || '')
      setGitCommits(logRes.commits || [])
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not inspect Git status')
    } finally {
      setGitBusy(false)
    }
  }

  async function reviewGitDiff() {
    if (!gitDiffText.trim() || gitBusy) return
    setGitBusy(true)
    setError('')
    try {
      const base = await getApiBaseUrl()
      if (!isLocalApiBaseUrl(base)) throw new Error('Code review is restricted to a local Nova API.')
      const result = await apiAtBaseUrl<{ summary: string; overall_risk: string; findings: any[] }>(
        base,
        '/api/projects/review-diff',
        {
          method: 'POST',
          body: JSON.stringify({
            diff: gitDiffText.slice(0, 75000),
            goal: gitSelectedPath ? `Review changes in ${gitSelectedPath}` : 'Review workspace git diff',
            mode: 'local-only',
          }),
          redirect: 'error',
        },
      )
      setGitReview(result)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'AI code review failed')
    } finally {
      setGitBusy(false)
    }
  }

  async function runTerminal(cmdOverride?: string) {
    const cmd = (cmdOverride ?? termCommand).trim()
    if (!cmd || !project || !window.novaDesktop?.runTerminalCommand || termRunning) return
    setTermRunning(true)
    setError('')
    try {
      const res = await window.novaDesktop.runTerminalCommand(project.id, cmd)
      if (!res.approved) {
        setTermHistory(h => [{ command: cmd, exitCode: null, output: '[Command cancelled by user.]' }, ...h])
        return
      }
      setTermHistory(h => [{ command: res.command || cmd, exitCode: res.exitCode, output: res.output || '(no output)' }, ...h])
      await onRefresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Terminal command failed')
    } finally {
      setTermRunning(false)
    }
  }

  async function analyseRepository() {
    if (!project || intelBusy || !window.novaDesktop?.indexProject) return
    setIntelBusy(true)
    setError('')
    try {
      const base = await getApiBaseUrl()
      if (!isLocalApiBaseUrl(base)) throw new Error('Repository intelligence is restricted to a local Nova API.')
      const bundle = await window.novaDesktop.indexProject(project.id)
      if (!bundle.files.length) throw new Error('No supported source files were found to index.')
      const index = await fetchRepositoryIndex(
        base,
        project.name,
        bundle.files.map(({ path, content }) => ({ path, content })),
      )
      setIntelFiles(bundle.files)
      setIntel(index)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not index this repository')
    } finally {
      setIntelBusy(false)
    }
  }

  async function persistMemory() {
    if (!project || intelBusy || !window.novaDesktop?.indexProject) return
    setIntelBusy(true)
    setError('')
    try {
      const base = await getApiBaseUrl()
      if (!isLocalApiBaseUrl(base)) throw new Error('Project memory is restricted to a local Nova API.')
      const files = intelFiles.length ? intelFiles : (await window.novaDesktop.indexProject(project.id)).files
      if (!files.length) throw new Error('No supported source files were found to index.')
      const stored = await saveProjectMemory(base, project.name, {
        project_name: project.name,
        conventions: conventions.trim(),
        decisions: splitLines(decisions),
        known_issues: splitLines(knownIssues),
        project_files: files.map(({ path, content }) => ({ path, content })),
      })
      setMemory(stored)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not save project memory')
    } finally {
      setIntelBusy(false)
    }
  }

  async function copyArchitectureSummary() {
    if (!archSummary) return
    try {
      await navigator.clipboard.writeText(archSummary)
      setCopiedSummary(true)
      window.setTimeout(() => setCopiedSummary(false), 1500)
    } catch {
      setError('Could not copy to clipboard')
    }
  }

  async function proposeChanges() {
    if (!project || !task.trim() || busy || !window.novaDesktop) return
    setBusy(true)
    setError('')
    setProposals([])
    try {
      const base = await getApiBaseUrl()
      if (!isLocalApiBaseUrl(base)) throw new Error('Code proposals are restricted to a local Nova API.')
      const paths = selectedPaths.length ? selectedPaths.slice(0, 8) : activePath ? [activePath] : []
      if (!paths.length) throw new Error('Select at least one source file for the proposal.')
      const files = await window.novaDesktop.readProjectFiles(project.id, paths)
      if (files.some(file => file.containsSensitiveData)) {
        throw new Error('Selected files contain redacted sensitive values. Remove them from the proposal context.')
      }
      if (files.some(file => file.truncated)) {
        throw new Error('A selected file exceeds the safe proposal context limit. Select smaller files.')
      }
      const response = await apiAtBaseUrl<{ changes: Proposal[] }>(base, '/api/projects/proposals', {
        method: 'POST',
        body: JSON.stringify({ task: task.trim(), project_files: files.map(({ path, content }) => ({ path, content })) }),
        redirect: 'error',
      })
      setProposals(response.changes)
      if (!response.changes.length) setError('Nova did not propose any file changes.')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not create a code proposal')
    } finally {
      setBusy(false)
    }
  }

  async function applyProposal(proposal: Proposal) {
    if (!window.novaDesktop || !project) return
    setError('')
    setBusy(true)
    try {
      const result = await window.novaDesktop.applyProjectChange(
        project.id,
        {
          path: proposal.path,
          originalContent: proposal.original_content,
          proposedContent: proposal.proposed_content,
        },
        true
      )
      if (result.applied) {
        setProposals(current => current.filter(item => item !== proposal))
        await onRefresh()
        if (activePath === proposal.path) await openFile(proposal.path)
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not apply the approved change')
    } finally {
      setBusy(false)
    }
  }

  async function runTest(command: TestCommand) {
    if (!window.novaDesktop || !project) return
    setBusy(true)
    setError('')
    setTestResult('Waiting for approval…')
    setTestOutput('')
    setExplanation('')
    try {
      const result = await window.novaDesktop.runProjectTest(project.id, command.id, true)
      if (!result.approved) {
        setTestResult('Test execution cancelled.')
        return
      }
      setTestResult(`${result.command} · ${result.exitCode === 0 ? 'Passed' : 'Failed'} (exit ${result.exitCode ?? 'unknown'})`)
      setTestOutput(result.output)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Test command failed')
      setTestResult('Test could not be completed.')
    } finally {
      setBusy(false)
    }
  }

  async function explainFailure() {
    if (!testOutput || !window.novaDesktop || !project) return
    setBusy(true)
    setError('')
    setExplanation('')
    try {
      const base = await getApiBaseUrl()
      if (!isLocalApiBaseUrl(base)) throw new Error('Test explanations are restricted to a local Nova API.')
      const safeOutput = await window.novaDesktop.sanitizeProjectText(project.id, testOutput.slice(0, 10000))
      const contextPaths = selectedPaths.length ? selectedPaths.slice(0, 8) : activePath ? [activePath] : []
      const files = await window.novaDesktop.readProjectFiles(project.id, contextPaths)
      if (!files.length) throw new Error('Select at least one source file so Nova can explain the failure.')
      const safeFiles = files.filter(file => !file.containsSensitiveData)
      if (!safeFiles.length) throw new Error('No safe source files are selected for the explanation.')
      const response = await apiAtBaseUrl<{ reply: string }>(base, '/api/projects/explain-tests', {
        method: 'POST',
        body: JSON.stringify({ task: safeOutput, project_files: safeFiles.map(({ path, content }) => ({ path, content })) }),
        redirect: 'error',
      })
      setExplanation(response.reply)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not explain test output')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="content-view project-workspace">
      <div className="page-intro">
        <div className="eyebrow"><span /> LOCAL PROJECT INTELLIGENCE</div>
        <h1>
          Explore your
          <br />
          <span>codebase.</span>
        </h1>
        <p>Browse structure, detect frameworks, inspect symbols, search across files, and review AI proposals.</p>
      </div>

      {!project ? (
        <div className="panel project-empty">
          <FolderOpen size={24} />
          <strong>No project selected</strong>
          <span>Choose a folder to explore supported source files locally.</span>
          <button className="primary-button" onClick={onChooseProject}>
            Choose project folder
          </button>
        </div>
      ) : (
        <>
          {/* Project header toolbar */}
          <div className="project-toolbar panel">
            <div>
              <div className="panel-title">
                <FolderOpen size={17} />
                <strong>{project.name}</strong>
              </div>
              <span>
                {project.files.length} supported files · {intelligence?.primaryLanguage ? `${intelligence.primaryLanguage} primary` : 'local-first'} · read-only by default
              </span>
            </div>
            <div>
              <div className="project-view-tabs" style={{ display: 'flex', gap: '6px', marginRight: '8px' }}>
                <button
                  className={`subtle-button ${activeTab === 'explorer' ? 'active' : ''}`}
                  onClick={() => setActiveTab('explorer')}
                >
                  <FileCode2 size={13} /> Code Explorer
                </button>
                <button
                  className={`subtle-button ${activeTab === 'git' ? 'active' : ''}`}
                  onClick={() => { setActiveTab('git'); void refreshGit() }}
                >
                  <GitBranch size={13} /> Git
                </button>
                <button
                  className={`subtle-button ${activeTab === 'terminal' ? 'active' : ''}`}
                  onClick={() => setActiveTab('terminal')}
                >
                  <Terminal size={13} /> Terminal
                </button>
                <button
                  className={`subtle-button ${activeTab === 'architecture' ? 'active' : ''}`}
                  onClick={() => setActiveTab('architecture')}
                >
                  <Sparkles size={13} /> Architecture
                </button>
              </div>
              <button className="subtle-button" onClick={() => void onRefresh()}>
                <RefreshCw size={13} /> Refresh
              </button>
              <button className="primary-button" disabled={!selectedPaths.length} onClick={onAttachToChat}>
                Attach {selectedPaths.length} to chat
              </button>
            </div>
          </div>

          {/* Detected stack badges */}
          {intelligence && (
            <div className="panel" style={{ padding: '10px 14px', marginBottom: '12px', display: 'flex', flexWrap: 'wrap', gap: '8px', alignItems: 'center' }}>
              <span style={{ fontSize: '10px', color: '#8898b8', fontWeight: 600, textTransform: 'uppercase', letterSpacing: '0.05em' }}>
                Detected Stack:
              </span>
              {intelligence.primaryLanguage && (
                <span className="badge" style={{ padding: '3px 8px', borderRadius: '6px', background: '#1c2738', color: '#67e8f9', fontSize: '10px', fontWeight: 500, border: '1px solid #67e8f933' }}>
                  {intelligence.primaryLanguage}
                </span>
              )}
              {intelligence.frameworks.slice(0, 6).map(fw => (
                <span
                  key={fw.name}
                  className="badge"
                  style={{ padding: '3px 8px', borderRadius: '6px', background: '#162030', color: '#c4d3eb', fontSize: '10px', border: '1px solid #ffffff12' }}
                  title={`${fw.name} (${fw.category}) ${fw.version || ''}`}
                >
                  {fw.name}
                </span>
              ))}
              {intelligence.entryPoints.length > 0 && (
                <span style={{ marginLeft: 'auto', fontSize: '10px', color: '#7a8ba8' }}>
                  Entry: <code>{intelligence.entryPoints[0]}</code>
                </span>
              )}
            </div>
          )}

          {activeTab === 'architecture' ? (
            <div className="panel" style={{ padding: '24px' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '16px' }}>
                <div className="panel-title" style={{ margin: 0 }}>
                  <Sparkles size={18} />
                  <strong>Project Architecture Summary</strong>
                </div>
                <button className="subtle-button" onClick={() => void copyArchitectureSummary()}>
                  {copiedSummary ? <Check size={13} /> : <Copy size={13} />}
                  {copiedSummary ? 'Copied' : 'Copy markdown'}
                </button>
              </div>
              <pre
                style={{
                  maxHeight: '62vh',
                  overflow: 'auto',
                  background: '#090e18',
                  border: '1px solid #ffffff12',
                  borderRadius: '8px',
                  padding: '16px',
                  color: '#cad6eb',
                  font: '11px/1.6 Consolas, monospace',
                  whiteSpace: 'pre-wrap',
                }}
              >
                {archSummary || 'Generating architecture summary...'}
              </pre>
            </div>
          ) : activeTab === 'git' ? (
            <div className="panel" style={{ padding: '20px', display: 'flex', flexDirection: 'column', gap: '14px' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <div className="panel-title" style={{ margin: 0 }}>
                  <GitBranch size={18} />
                  <strong>Git Integration {gitStatusData?.branch ? `· ${gitStatusData.branch}` : ''}</strong>
                </div>
                <div style={{ display: 'flex', gap: '8px' }}>
                  <button className="subtle-button" disabled={gitBusy || !gitDiffText.trim()} onClick={() => void reviewGitDiff()}>
                    <Sparkles size={13} /> {gitBusy ? 'Reviewing…' : 'AI Review Diff'}
                  </button>
                  <button className="subtle-button" disabled={gitBusy} onClick={() => void refreshGit()}>
                    <RefreshCw size={13} /> Refresh
                  </button>
                </div>
              </div>

              {gitStatusData && !gitStatusData.isRepo ? (
                <div className="empty-panel">This workspace is not a Git repository (or Git is unavailable).</div>
              ) : (
                <div style={{ display: 'grid', gridTemplateColumns: '280px 1fr', gap: '14px' }}>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
                    <strong style={{ fontSize: '12px', color: '#94a3b8' }}>
                      Changed Files ({gitStatusData?.files.length || 0})
                    </strong>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', maxHeight: '260px', overflow: 'auto' }}>
                      <button
                        className={`subtle-button ${!gitSelectedPath ? 'active' : ''}`}
                        style={{ justifyContent: 'space-between', textAlign: 'left' }}
                        onClick={() => void refreshGit(undefined)}
                      >
                        <span>All working tree changes</span>
                      </button>
                      {(gitStatusData?.files || []).map(f => (
                        <button
                          key={f.path}
                          className={`subtle-button ${gitSelectedPath === f.path ? 'active' : ''}`}
                          style={{ justifyContent: 'space-between', textAlign: 'left', fontSize: '11px' }}
                          onClick={() => void refreshGit(f.path)}
                        >
                          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{f.path}</span>
                          <code style={{ color: '#38bdf8' }}>{f.status}</code>
                        </button>
                      ))}
                    </div>

                    <strong style={{ fontSize: '12px', color: '#94a3b8', marginTop: '6px' }}>
                      Recent Commits
                    </strong>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', maxHeight: '220px', overflow: 'auto', fontSize: '11px', color: '#cbd5e1' }}>
                      {gitCommits.length ? gitCommits.map((c, idx) => (
                        <div key={idx} style={{ padding: '4px 8px', background: '#090e18', borderRadius: '6px', fontFamily: 'monospace' }}>{c}</div>
                      )) : <span style={{ color: '#64748b' }}>No commits found.</span>}
                    </div>
                  </div>

                  <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', minWidth: 0 }}>
                    <strong style={{ fontSize: '12px', color: '#94a3b8' }}>
                      Unified Diff {gitSelectedPath ? `— ${gitSelectedPath}` : '(workspace)'}
                    </strong>
                    <DiffViewer diff={gitDiffText || 'No uncommitted working-tree diff.'} />

                    {gitReview && (
                      <div className="agent-review-card">
                        <div className="agent-review-header">
                          <strong>AI Code Review</strong>
                          <span className={`review-risk-badge review-risk--${gitReview.overall_risk}`}>
                            Risk: {gitReview.overall_risk.toUpperCase()}
                          </span>
                        </div>
                        <p className="agent-review-summary">{gitReview.summary}</p>
                        {gitReview.findings.map((f, idx) => (
                          <div key={idx} className={`review-finding review-finding--${f.severity || 'info'}`}>
                            <div className="review-finding-head">
                              <span className="review-sev">{String(f.severity || 'info').toUpperCase()}</span>
                              <strong>{f.title}</strong>
                              {f.file && <code>{f.file}</code>}
                            </div>
                            <p>{f.detail}</p>
                            {f.suggestion && <small>Suggestion: {f.suggestion}</small>}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}
            </div>
          ) : activeTab === 'terminal' ? (
            <div className="panel" style={{ padding: '20px', display: 'flex', flexDirection: 'column', gap: '14px' }}>
              <div className="panel-title" style={{ margin: 0 }}>
                <Terminal size={18} />
                <strong>Workspace Terminal Agent</strong>
              </div>
              <p style={{ margin: 0, fontSize: '12px', color: '#94a3b8' }}>
                Run git, npm, python, pytest, cargo, go, or PowerShell commands locally inside <strong>{project.name}</strong>. Mutating commands ask for OS confirmation.
              </p>

              <div style={{ display: 'flex', gap: '8px' }}>
                <input
                  value={termCommand}
                  onChange={e => setTermCommand(e.target.value)}
                  onKeyDown={e => { if (e.key === 'Enter') void runTerminal() }}
                  placeholder="e.g. pytest -q, npm run build, git status, powershell -Command Get-ChildItem"
                  style={{ flex: 1, padding: '8px 12px', borderRadius: '8px', background: '#090e18', border: '1px solid #ffffff1a', color: '#e2e8f0', fontFamily: 'monospace', fontSize: '12px' }}
                />
                <button className="primary-button" disabled={termRunning || !termCommand.trim()} onClick={() => void runTerminal()}>
                  <Play size={13} /> {termRunning ? 'Running…' : 'Run'}
                </button>
              </div>

              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                {['git status', 'git diff --stat', 'pytest -q', 'npm test', 'npm run build', 'python --version'].map(preset => (
                  <button
                    key={preset}
                    className="subtle-button"
                    style={{ fontSize: '11px', fontFamily: 'monospace', padding: '4px 8px' }}
                    disabled={termRunning}
                    onClick={() => { setTermCommand(preset); void runTerminal(preset) }}
                  >
                    {preset}
                  </button>
                ))}
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
                {termHistory.map((entry, idx) => (
                  <div key={idx} style={{ background: '#050811', border: '1px solid #ffffff14', borderRadius: '8px', padding: '12px' }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
                      <code style={{ color: '#38bdf8', fontSize: '12px' }}>$ {entry.command}</code>
                      <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
                        {entry.exitCode !== null && (
                          <span style={{ fontSize: '11px', color: entry.exitCode === 0 ? '#4ade80' : '#f87171', fontWeight: 600 }}>
                            exit {entry.exitCode}
                          </span>
                        )}
                        {entry.exitCode !== null && entry.exitCode !== 0 && onSendToCodingAgent && (
                          <button
                            className="subtle-button"
                            style={{ fontSize: '11px', padding: '3px 8px' }}
                            onClick={() => onSendToCodingAgent(
                              `Fix the error from running \`${entry.command}\`:\n\n${entry.output.slice(0, 4000)}`
                            )}
                          >
                            <WandSparkles size={12} /> Fix with Coding Agent
                          </button>
                        )}
                      </div>
                    </div>
                    <pre style={{ margin: 0, maxHeight: '280px', overflow: 'auto', fontSize: '11px', color: '#cbd5e1', whiteSpace: 'pre-wrap' }}>
                      {entry.output}
                    </pre>
                  </div>
                ))}
                {!termHistory.length && (
                  <div className="empty-panel">No commands run in this session yet.</div>
                )}
              </div>
            </div>
          ) : (
            <>
              {/* Search toolbar */}
              <div className="project-search panel">
                <Search size={16} />
                <input
                  value={query}
                  onChange={e => setQuery(e.target.value)}
                  placeholder={
                    searchMode === 'advanced'
                      ? 'Advanced search: pattern across all source files...'
                      : 'Search filenames and file contents...'
                  }
                />
                <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                  <button
                    className={`subtle-button ${searchMode === 'advanced' ? 'active' : ''}`}
                    style={{ padding: '2px 7px', fontSize: '9px' }}
                    onClick={() => setSearchMode(m => (m === 'quick' ? 'advanced' : 'quick'))}
                    title="Toggle Advanced Regex/Case Search"
                  >
                    Advanced
                  </button>
                  {searchMode === 'advanced' && (
                    <>
                      <button
                        className={`subtle-button ${isRegex ? 'active' : ''}`}
                        style={{ padding: '2px 6px', fontSize: '9px', fontFamily: 'monospace' }}
                        onClick={() => setIsRegex(r => !r)}
                        title="Regex mode"
                      >
                        .*
                      </button>
                      <button
                        className={`subtle-button ${matchCase ? 'active' : ''}`}
                        style={{ padding: '2px 6px', fontSize: '9px', fontFamily: 'monospace' }}
                        onClick={() => setMatchCase(c => !c)}
                        title="Match case"
                      >
                        Aa
                      </button>
                      <input
                        value={filePattern}
                        onChange={e => setFilePattern(e.target.value)}
                        placeholder="Filter e.g. *.ts"
                        style={{
                          width: '90px',
                          padding: '2px 6px',
                          fontSize: '9px',
                          background: '#0a101c',
                          border: '1px solid #ffffff18',
                          borderRadius: '4px',
                          color: '#c4d3eb',
                        }}
                      />
                    </>
                  )}
                  <span>
                    {query
                      ? `${searchMode === 'advanced' ? advancedMatches.length : results.length} matches`
                      : 'Search stays on this device'}
                  </span>
                </div>
              </div>

              <div className="project-explorer-layout">
                {/* Left column: file tree or search results */}
                <div className="panel project-file-panel">
                  <div className="panel-title" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                      <FolderOpen size={16} />
                      <strong>Project files</strong>
                    </span>
                    {window.novaDesktop?.createProjectFile && (
                      <button
                        className="subtle-button"
                        style={{ padding: '2px 7px', fontSize: '10px' }}
                        onClick={() => setShowNewFileRow(s => !s)}
                        title="Create new file"
                      >
                        <FilePlus2 size={12} /> New file
                      </button>
                    )}
                  </div>
                  {showNewFileRow && (
                    <div style={{ display: 'flex', gap: '6px', marginBottom: '8px' }}>
                      <input
                        value={newFilePath}
                        onChange={e => setNewFilePath(e.target.value)}
                        onKeyDown={e => { if (e.key === 'Enter') void createNewFile() }}
                        placeholder="src/new_file.ts"
                        style={{ flex: 1, padding: '4px 8px', fontSize: '11px', background: '#090e18', border: '1px solid #ffffff1f', borderRadius: '6px', color: '#e2e8f0' }}
                      />
                      <button className="primary-button" style={{ padding: '4px 10px', fontSize: '11px' }} disabled={editorBusy || !newFilePath.trim()} onClick={() => void createNewFile()}>
                        Create
                      </button>
                    </div>
                  )}

                  {query.trim() ? (
                    <div className="project-search-results">
                      {searchMode === 'advanced' ? (
                        <>
                          {advancedMatches.map((m, idx) => (
                            <button key={`${m.path}:${m.line}:${idx}`} onClick={() => void openFile(m.path)}>
                              <strong>{m.path}:{m.line}:{m.column}</strong>
                              <span>{m.lineContent}</span>
                            </button>
                          ))}
                          {!advancedMatches.length && <div className="empty-panel">No matching results found.</div>}
                        </>
                      ) : (
                        <>
                          {results.map(result => (
                            <button key={result.path} onClick={() => void openFile(result.path)}>
                              <strong>{result.path}</strong>
                              <span>{result.snippet}</span>
                            </button>
                          ))}
                          {!results.length && <div className="empty-panel">No matching files.</div>}
                        </>
                      )}
                    </div>
                  ) : (
                    <div className="project-tree">
                      <ProjectTree
                        node={tree}
                        depth={0}
                        activePath={activePath}
                        selectedPaths={selectedPaths}
                        onSelect={path => void openFile(path)}
                        onTogglePath={onTogglePath}
                      />
                      {!project.files.length && <div className="empty-panel">No supported source files found.</div>}
                    </div>
                  )}

                  <div className="project-security-note">
                    <ShieldCheck size={14} /> Excludes node_modules, .git, .venv, secrets & binaries. Sensitive values are redacted.
                  </div>
                </div>

                {/* Right column: preview, intelligence, proposals, tests */}
                <div className="project-tools-column">
                  {/* File preview & code editor */}
                  <div className="panel project-preview">
                    <div
                      className="panel-title"
                      style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0 }}>
                        <FileCode2 size={16} />
                        <strong>{activePath || 'File preview'}</strong>
                      </div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                        {fileAnalysis && (
                          <div style={{ display: 'flex', gap: '6px', fontSize: '9px', color: '#7e8fae' }}>
                            <span>{fileAnalysis.language}</span>
                            <span>·</span>
                            <span>{fileAnalysis.metrics.totalLines} lines</span>
                            <span>·</span>
                            <span>~{fileAnalysis.metrics.estimatedTokens} tokens</span>
                          </div>
                        )}
                        {activeFile && !activeFile.containsSensitiveData && window.novaDesktop?.saveEditorFile && (
                          <>
                            {isEditingFile ? (
                              <>
                                <button className="primary-button" style={{ padding: '3px 9px', fontSize: '11px' }} disabled={editorBusy || editorText === activeFile.content} onClick={() => void saveActiveFile()}>
                                  <Save size={12} /> {editorBusy ? 'Saving…' : 'Save'}
                                </button>
                                <button className="subtle-button" style={{ padding: '3px 9px', fontSize: '11px' }} disabled={editorBusy} onClick={() => { setEditorText(activeFile.content); setIsEditingFile(false) }}>
                                  Cancel
                                </button>
                              </>
                            ) : (
                              <button className="subtle-button" style={{ padding: '3px 9px', fontSize: '11px' }} onClick={() => { setEditorText(activeFile.content); setIsEditingFile(true); setEditorNotice('') }}>
                                <Edit3 size={12} /> Edit
                              </button>
                            )}
                          </>
                        )}
                        {activePath && window.novaDesktop?.renameProjectFile && (
                          <button className="subtle-button" style={{ padding: '3px 8px', fontSize: '11px' }} disabled={editorBusy} onClick={() => void renameActiveFile()} title="Rename file (with backup)">
                            <Edit3 size={12} /> Rename
                          </button>
                        )}
                        {activePath && window.novaDesktop?.deleteProjectFile && (
                          <button className="subtle-button" style={{ padding: '3px 8px', fontSize: '11px', color: '#fca5a5' }} disabled={editorBusy} onClick={() => void deleteActiveFile()} title="Delete file (with backup)">
                            <Trash2 size={12} />
                          </button>
                        )}
                      </div>
                    </div>
                    {editorNotice && <div style={{ fontSize: '11px', color: '#6ee7b7', marginBottom: '6px' }}>{editorNotice}</div>}

                    {activeFile?.containsSensitiveData && (
                      <div className="project-redaction">
                        Sensitive values are redacted; this file cannot be used for code proposals.
                      </div>
                    )}
                    {activeFile?.truncated && (
                      <div className="project-redaction">Preview truncated at the safe 10,000 character limit.</div>
                    )}

                    {fileAnalysis && (
                      <div style={{ marginBottom: '8px' }}>
                        <button
                          className="subtle-button"
                          style={{ padding: '2px 8px', fontSize: '9px' }}
                          onClick={() => setShowSymbols(s => !s)}
                        >
                          {showSymbols ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
                          Symbols ({fileAnalysis.symbols.functions.length} functions,{' '}
                          {fileAnalysis.symbols.classes.length} classes,{' '}
                          {fileAnalysis.symbols.types.length} types)
                        </button>

                        {showSymbols && (
                          <div
                            style={{
                              marginTop: '6px',
                              padding: '8px',
                              background: '#090d16',
                              borderRadius: '6px',
                              border: '1px solid #ffffff0d',
                              fontSize: '9px',
                              display: 'flex',
                              flexWrap: 'wrap',
                              gap: '5px',
                              maxHeight: '120px',
                              overflow: 'auto',
                            }}
                          >
                            {fileAnalysis.symbols.functions.map(fn => (
                              <span
                                key={`fn-${fn.name}-${fn.line}`}
                                style={{ padding: '2px 6px', background: '#1a2333', borderRadius: '4px', color: '#a8d1ff' }}
                              >
                                fn {fn.name}:{fn.line}
                              </span>
                            ))}
                            {fileAnalysis.symbols.classes.map(cl => (
                              <span
                                key={`cl-${cl.name}-${cl.line}`}
                                style={{ padding: '2px 6px', background: '#231c33', borderRadius: '4px', color: '#d1a8ff' }}
                              >
                                class {cl.name}:{cl.line}
                              </span>
                            ))}
                            {fileAnalysis.symbols.types.map(ty => (
                              <span
                                key={`ty-${ty.name}-${ty.line}`}
                                style={{ padding: '2px 6px', background: '#1c2e28', borderRadius: '4px', color: '#8be0c2' }}
                              >
                                {ty.kind} {ty.name}:{ty.line}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    )}

                    {isEditingFile ? (
                      <textarea
                        value={editorText}
                        onChange={e => setEditorText(e.target.value)}
                        rows={18}
                        spellCheck={false}
                        style={{
                          width: '100%',
                          minHeight: '320px',
                          background: '#060a12',
                          color: '#e2e8f0',
                          border: '1px solid #38bdf844',
                          borderRadius: '8px',
                          padding: '12px',
                          fontFamily: 'Consolas, monospace',
                          fontSize: '12px',
                          lineHeight: 1.5,
                          resize: 'vertical',
                        }}
                      />
                    ) : (
                      <pre>{activeFile?.content || 'Select a file to preview or edit it locally.'}</pre>
                    )}
                  </div>

                  {/* Repository intelligence + project memory */}
                  <div className="panel project-intelligence">
                    <div className="panel-title">
                      <GitBranch size={16} />
                      <strong>Repository intelligence</strong>
                    </div>
                    {intel ? (
                      <>
                        <div className="intel-summary">
                          <span>{intel.indexed_files} modules</span>
                          <span>{intel.total_lines} lines</span>
                          <span>{Object.keys(intel.languages).length} languages</span>
                        </div>
                        {!!intel.frameworks.length && (
                          <p className="intel-line"><strong>Frameworks</strong>{intel.frameworks.join(', ')}</p>
                        )}
                        {!!intel.entry_points.length && (
                          <p className="intel-line"><strong>Entry points</strong>{intel.entry_points.join(', ')}</p>
                        )}
                        {!!intel.hotspots.length && (
                          <p className="intel-line">
                            <strong>Most imported</strong>
                            {intel.hotspots.slice(0, 3).map(item => `${item.path} (${item.imported_by})`).join(', ')}
                          </p>
                        )}
                        <details className="intel-modules">
                          <summary>Module map · {intel.files.length} files</summary>
                          <ul>
                            {intel.files.slice(0, 20).map(file => (
                              <li key={file.path}>
                                <code>{file.path}</code>
                                <span>
                                  {file.language} · {file.lines} lines · {file.symbols.length} symbols · {file.internal_dependencies.length} internal imports
                                </span>
                              </li>
                            ))}
                          </ul>
                        </details>
                      </>
                    ) : (
                      <p>Index the project structure, symbols and imports so Nova's agents plan against the real module layout instead of guessing.</p>
                    )}

                    <button className="subtle-button" disabled={intelBusy} onClick={() => void analyseRepository()}>
                      {intelBusy ? (
                        <><Activity size={13} /> Working…</>
                      ) : (
                        <><GitBranch size={13} /> {intel ? 'Re-index repository' : 'Analyse repository'}</>
                      )}
                    </button>

                    <label className="intel-field">
                      Project conventions
                      <textarea
                        rows={2}
                        maxLength={4000}
                        value={conventions}
                        onChange={e => setConventions(e.target.value)}
                        placeholder="Naming, structure and constraints agents must follow..."
                      />
                    </label>
                    <label className="intel-field">
                      Decisions (one per line)
                      <textarea
                        rows={2}
                        maxLength={3000}
                        value={decisions}
                        onChange={e => setDecisions(e.target.value)}
                        placeholder="Choices already made for this project..."
                      />
                    </label>
                    <label className="intel-field">
                      Known issues (one per line)
                      <textarea
                        rows={2}
                        maxLength={3000}
                        value={knownIssues}
                        onChange={e => setKnownIssues(e.target.value)}
                        placeholder="Open bugs, risks or gaps..."
                      />
                    </label>

                    <button className="primary-button" disabled={intelBusy} onClick={() => void persistMemory()}>
                      Save to project memory
                    </button>
                    <p className="project-security-note">
                      <ShieldCheck size={13} />{' '}
                      {memory
                        ? `Saved ${new Date(memory.updated_at).toLocaleString()} · agents receive this brief`
                        : 'Stored locally: only the derived index and your notes are saved.'}
                    </p>
                  </div>

                  {/* AI code proposal */}
                  <div className="panel project-proposal">
                    <div className="panel-title">
                      <WandSparkles size={16} />
                      <strong>AI code proposal</strong>
                    </div>
                    <textarea
                      value={task}
                      onChange={e => setTask(e.target.value)}
                      rows={3}
                      maxLength={4000}
                      placeholder="Describe a small change for the selected files..."
                    />
                    <button
                      className="primary-button"
                      disabled={busy || !task.trim()}
                      onClick={() => void proposeChanges()}
                    >
                      {busy ? (
                        <><Activity size={14} /> Working…</>
                      ) : (
                        <>Generate proposal</>
                      )}
                    </button>
                    <p>Nova only proposes changes. Each file requires a separate approval and backup before writing.</p>
                  </div>

                  {/* Proposal review cards */}
                  {proposals.map(proposal => (
                    <article className="panel proposal-card" key={proposal.path}>
                      <div className="proposal-heading">
                        <div>
                          <strong>{proposal.path}</strong>
                          <span>{proposal.summary}</span>
                        </div>
                        <button
                          className="subtle-button"
                          onClick={() => setProposals(current => current.filter(item => item !== proposal))}
                        >
                          <X size={13} /> Reject
                        </button>
                      </div>
                      <div className="proposal-diff">
                        <div>
                          <strong>Before</strong>
                          <pre>{proposal.original_content}</pre>
                        </div>
                        <div>
                          <strong>After</strong>
                          <pre>{proposal.proposed_content}</pre>
                        </div>
                      </div>
                      <button className="primary-button" onClick={() => void applyProposal(proposal)}>
                        <Check size={14} /> Approve, back up & apply
                      </button>
                    </article>
                  ))}

                  {/* Test runner */}
                  <div className="panel project-tests">
                    <div className="panel-title">
                      <Play size={16} />
                      <strong>Testing assistant</strong>
                    </div>
                    {commands.length ? (
                      commands.map(command => (
                        <div className="test-command" key={command.id}>
                          <code>{command.label}</code>
                          <button className="subtle-button" disabled={busy} onClick={() => void runTest(command)}>
                            <Play size={12} /> Review & run
                          </button>
                        </div>
                      ))
                    ) : (
                      <p>No recognised test runner or project test script found.</p>
                    )}
                    <p>Running tests can execute code defined by the project. Nova always asks for approval first.</p>
                    {testResult && (
                      <strong className={`test-result ${testResult.includes('Passed') ? 'success' : ''}`}>
                        {testResult}
                      </strong>
                    )}
                    {testOutput && (
                      <>
                        <pre className="test-output">{testOutput}</pre>
                        <button className="subtle-button" disabled={busy} onClick={() => void explainFailure()}>
                          Ask Nova to explain failure
                        </button>
                      </>
                    )}
                    {explanation && <div className="test-explanation">{explanation}</div>}
                  </div>
                </div>
              </div>
            </>
          )}
        </>
      )}

      {error && (
        <div className="project-error">
          {error}
          <button onClick={() => setError('')} aria-label="Dismiss error">
            <X size={14} />
          </button>
        </div>
      )}
    </section>
  )
}
