import { useEffect, useRef, useState } from 'react'
import { Activity, AlertCircle, Check, ChevronDown, ChevronRight, FileCode, FolderOpen, Play, RefreshCw, RotateCcw, Search, Shield, Terminal, X, Zap } from 'lucide-react'
import { apiAtBaseUrl, isNovaDesktopApp, streamApi, type OllamaModel } from './api'
import type { ProviderMode } from './providerRouting'
import { codingProviderSelection } from './codingProvider'
import './CodingAgentPanel.css'

// ─── Types ───────────────────────────────────────────────────────────────────

type TaskStatus = 'queued' | 'planning' | 'planned' | 'executing' | 'awaiting_approval' | 'applying' | 'completed' | 'failed' | 'cancelled' | 'rolled_back'

type PlanStep = { id: number; description: string; status: 'pending' | 'in_progress' | 'completed' | 'failed' }

type Proposal = {
  path: string
  action: 'create' | 'edit' | 'delete'
  unified_diff: string
  additions: number
  deletions: number
  summary: string
  _applied_in_loop?: boolean
}

type AgentEvent = {
  id: number
  event_type: string
  agent_role: string
  message: string
  tool_name?: string
  tool_input?: string
  tool_output?: string
  created_at: string
  iteration?: number
}

type Checkpoint = {
  id: string
  status: string
  created_at: string
}

type CodingTask = {
  id: number
  task: string
  permission_mode?: 'read_only' | 'workspace_write'
  project_name: string
  workspace_path: string
  status: TaskStatus
  plan: PlanStep[]
  proposals: Proposal[]
  checkpoints?: Checkpoint[]
  summary?: string
  error_message?: string
  execution_state?: {
    provider?: string | null
    model?: string | null
    pending_approval?: {
      approval_id: string
      tool: string
      parameters: { command?: string; timeout?: number }
    } | null
  }
  cloud_context_consent?: boolean
  events: AgentEvent[]
  created_at: string
}

type CodeReviewFinding = {
  severity: 'info' | 'warning' | 'critical'
  file?: string
  title: string
  detail: string
  suggestion?: string
}

type CodeReviewResult = {
  summary: string
  overall_risk: 'low' | 'medium' | 'high'
  findings: CodeReviewFinding[]
  provider?: string
  model?: string
}

type ProjectSelection = {
  id: string
  name: string
  rootPath?: string
  files: string[]
  intelligence?: WorkspaceIntelligence
}

type CodingAgentPanelProps = {
  apiBase: string
  providerMode: ProviderMode
  ollamaModel: string
  ollamaModels?: OllamaModel[]
  ollamaStatus?: string
  onSelectOllamaModel?: (model: string) => void
  onRefreshOllama?: () => Promise<void>
  onStartOllama?: () => Promise<void>
  project?: ProjectSelection | null
  onChooseProject?: () => void
  onRefreshProject?: () => Promise<void>
  initialTask?: string
  onClearInitialTask?: () => void
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

function statusColor(status: TaskStatus): string {
  switch (status) {
    case 'completed': return 'var(--accent-mint)'
    case 'failed': return 'var(--accent-red, #f87171)'
    case 'awaiting_approval': return 'var(--accent-gold, #fbbf24)'
    case 'executing': case 'planning': case 'planned': return 'var(--accent-cyan)'
    case 'cancelled': case 'rolled_back': return 'var(--fg-muted)'
    default: return 'var(--fg-secondary)'
  }
}

function eventIcon(type: string) {
  switch (type) {
    case 'thought': return <Zap size={12} style={{ color: 'var(--accent-violet)' }} />
    case 'tool_call': return <Terminal size={12} style={{ color: 'var(--accent-cyan)' }} />
    case 'observation': return <Check size={12} style={{ color: 'var(--accent-mint)' }} />
    case 'error': return <AlertCircle size={12} style={{ color: 'var(--accent-red, #f87171)' }} />
    case 'completed': return <Shield size={12} style={{ color: 'var(--accent-mint)' }} />
    case 'review': return <Search size={12} style={{ color: 'var(--accent-cyan)' }} />
    default: return <Activity size={12} style={{ color: 'var(--fg-muted)' }} />
  }
}

// ─── Diff Viewer ─────────────────────────────────────────────────────────────

export function DiffViewer({ diff }: { diff: string }) {
  return (
    <pre className="agent-diff-viewer">
      {(diff || '(empty diff)').split('\n').map((line, i) => {
        let cls = 'diff-ctx'
        if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-header'
        else if (line.startsWith('+')) cls = 'diff-add'
        else if (line.startsWith('-')) cls = 'diff-del'
        else if (line.startsWith('@@')) cls = 'diff-hunk'
        return <div key={i} className={cls}>{line || ' '}</div>
      })}
    </pre>
  )
}

// ─── Main Component ───────────────────────────────────────────────────────────

export default function CodingAgentPanel({
  apiBase,
  providerMode,
  ollamaModel,
  ollamaModels = [],
  ollamaStatus = '',
  onSelectOllamaModel,
  onRefreshOllama,
  onStartOllama,
  project,
  onChooseProject,
  onRefreshProject,
  initialTask,
  onClearInitialTask,
}: CodingAgentPanelProps) {
  const [task, setTask] = useState('')
  const [followUp, setFollowUp] = useState('')
  const [autoApplyMode, setAutoApplyMode] = useState(true)
  const [readOnlyTask, setReadOnlyTask] = useState(false)
  const [startingOllama, setStartingOllama] = useState(false)
  const [projectName, setProjectName] = useState('')
  const [cloudContextConsent, setCloudContextConsent] = useState(false)
  const [busy, setBusy] = useState(false)
  const [activeCommandId, setActiveCommandId] = useState<string | null>(null)
  const cancelRequested = useRef(false)
  const [reviewBusy, setReviewBusy] = useState(false)
  const [currentTask, setCurrentTask] = useState<CodingTask | null>(null)
  const [taskProvider, setTaskProvider] = useState('')
  const [agentAvailability, setAgentAvailability] = useState<{ ready: boolean; message: string }>({
    ready: false,
    message: 'Checking local agent services…',
  })
  const [agentProviderStatus, setAgentProviderStatus] = useState('Checking local AI provider…')
  const [providerTestStatus, setProviderTestStatus] = useState('')
  const [providerTestBusy, setProviderTestBusy] = useState(false)
  const [liveEvents, setLiveEvents] = useState<{ type: string; data: any }[]>([])
  const [approvedPaths, setApprovedPaths] = useState<Set<string>>(new Set())
  const [expandedProposal, setExpandedProposal] = useState<string | null>(null)
  const [expandedEvent, setExpandedEvent] = useState<number | null>(null)
  const [review, setReview] = useState<CodeReviewResult | null>(null)
  const [error, setError] = useState('')
  const [tasks, setTasks] = useState<CodingTask[]>([])
  const [showTaskList, setShowTaskList] = useState(false)
  const logsEndRef = useRef<HTMLDivElement>(null)
  const providerSelection = codingProviderSelection(providerMode, ollamaModel)

  useEffect(() => { setProviderTestStatus('') }, [providerMode, ollamaModel])

  // Sync active project from Electron Project Explorer
  useEffect(() => {
    if (project) {
      setProjectName(project.name)
    }
  }, [project?.name, project?.rootPath])

  // Accept incoming task prompt (e.g. from Terminal "Ask Nova to Fix Error")
  useEffect(() => {
    if (initialTask && initialTask.trim()) {
      setCurrentTask(null)
      setReview(null)
      setTask(initialTask)
      onClearInitialTask?.()
    }
  }, [initialTask, onClearInitialTask])

  // Load task history
  useEffect(() => {
    if (!apiBase) return
    if (!isNovaDesktopApp()) return
    apiAtBaseUrl<CodingTask[]>(apiBase, '/api/coding-tasks')
      .then(setTasks)
      .catch(error => setError(error instanceof Error ? error.message : 'Could not load coding-task history.'))
  }, [apiBase, currentTask?.status])

  useEffect(() => {
    if (!isNovaDesktopApp()) {
      setAgentAvailability({ ready: false, message: 'Local coding tools require Nova Desktop.' })
      setAgentProviderStatus('Local coding providers require Nova Desktop.')
      return
    }
    let active = true
    apiAtBaseUrl<{ status: string; local_project_tools: boolean; capabilities: string[] }>(apiBase, '/api/health')
      .then(health => {
        if (!active) return
        const ready = health.status === 'ok'
          && health.local_project_tools
          && health.capabilities.includes('coding-agent')
          && health.capabilities.includes('approval-gated-command-execution')
        setAgentAvailability({
          ready,
          message: ready
            ? 'Local Nova API and approval-gated agent tools are available.'
            : 'Local API is reachable, but local coding tools are disabled in this backend.',
        })
      })
      .catch(error => {
        if (active) setAgentAvailability({
          ready: false,
          message: error instanceof Error ? `Local coding backend unavailable: ${error.message}` : 'Local coding backend unavailable.',
        })
      })
    return () => { active = false }
  }, [apiBase])

  useEffect(() => {
    if (!isNovaDesktopApp()) return
    let active = true
    const providers = providerMode === 'automatic' ? ['ollama', 'gemini'] : [
      providerMode === 'local-only' ? 'ollama' : 'gemini',
    ]
    Promise.all(providers.map(async provider => {
      try {
        const status = await apiAtBaseUrl<{ available: boolean; message: string }>(
          apiBase,
          `/api/ai/providers/${provider}/health${provider === 'ollama' && ollamaModel ? `?model=${encodeURIComponent(ollamaModel)}` : ''}`,
        )
        return `${provider}: service ${status.available ? 'reachable' : 'unavailable'} — ${status.message}`
      } catch (error) {
        return `${provider}: unavailable — ${error instanceof Error ? error.message : 'health check failed'}`
      }
    })).then(statuses => {
      if (active) setAgentProviderStatus(statuses.join(' · '))
    })
    return () => { active = false }
  }, [apiBase, providerMode, ollamaModel])

  async function testAgentProvider() {
    setProviderTestBusy(true)
    setProviderTestStatus('Running a temporary generation test…')
    try {
      const result = await apiAtBaseUrl<{ provider: string; model: string; reply: string }>(
        apiBase,
        '/api/ai/generation-test',
        {
          method: 'POST',
          body: JSON.stringify({
            message: 'Reply exactly: NOVA_CODING_AGENT_PROVIDER_OK',
            mode: providerMode,
            ...providerSelection,
          }),
        },
        120000,
      )
      setProviderTestStatus(`Generation succeeded · ${result.provider} · ${result.model}`)
    } catch (error) {
      setProviderTestStatus(error instanceof Error ? `Generation failed · ${error.message}` : 'Generation failed · provider returned an unknown error.')
    } finally {
      setProviderTestBusy(false)
    }
  }

  // Auto-scroll logs
  useEffect(() => {
    logsEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [liveEvents])

  function toggleApproval(path: string) {
    setApprovedPaths(prev => {
      const next = new Set(prev)
      next.has(path) ? next.delete(path) : next.add(path)
      return next
    })
  }

  function approveAll() {
    if (!currentTask) return
    setApprovedPaths(new Set(currentTask.proposals.map(p => p.path)))
  }

  async function runTask(taskId: number, workspaceSummary: string, autoApply = autoApplyMode) {
    await streamApi(
      `/api/coding-tasks/${taskId}/run`,
      { mode: providerMode, ...providerSelection, max_iterations: 30, auto_apply: autoApply, workspace_summary: workspaceSummary },
      event => {
        const eventType = event.type || (event as any).event_type || 'status'
        setLiveEvents(events => [...events, { type: eventType, data: event }])
        if (eventType === 'error') {
          const category = event.category ? `[${event.category}] ` : ''
          const operation = event.operation ? ` · ${event.operation}` : ''
          const retry = event.retry_count ? ` (retry ${event.retry_count})` : ''
          const provider = event.provider ? ` · ${event.provider}${event.model ? `/${event.model}` : ''}` : ''
          setError(`${category}${event.message || event.details || 'Coding agent operation failed.'}${operation}${retry}${provider}`)
        }
        if (eventType === 'provider' && event.provider) {
          setTaskProvider(`${event.provider}${event.model ? ` · ${event.model}` : ''}`)
        }
        if (eventType === 'task_update' && (event as any).task) {
          const updated = (event as any).task as CodingTask
          setCurrentTask(updated)
          if (updated.execution_state?.provider) {
            setTaskProvider(`${updated.execution_state.provider}${updated.execution_state.model ? ` · ${updated.execution_state.model}` : ''}`)
          }
          if (updated.proposals?.length) {
            setExpandedProposal(updated.proposals[0].path)
          }
        }
      },
      apiBase,
    )
  }

  async function startAgent(customTaskText?: string) {
    const requestedTask = (customTaskText ?? task).trim()
    if (!isNovaDesktopApp()) {
      setError('Local project coding requires Nova Desktop. Hosted web chat does not have local file or command access.')
      return
    }
    if (!agentAvailability.ready) {
      setError(agentAvailability.message)
      return
    }
    if (!project?.id || !project.rootPath || !requestedTask) {
      setError('Choose a project workspace in Nova Desktop before starting a coding task.')
      return
    }
    if (providerMode !== 'local-only' && !cloudContextConsent) {
      setError('Enable cloud-context consent before using a mode that may send project context to Gemini.')
      return
    }
    setError('')
    setReview(null)
    setBusy(true)
    setLiveEvents([])
    setCurrentTask(null)
    setTaskProvider('')
    setApprovedPaths(new Set())
    cancelRequested.current = false

    const workspaceSummary = project.intelligence?.summary || ''

    try {
      const created = await apiAtBaseUrl<CodingTask>(apiBase, '/api/coding-tasks', {
        method: 'POST',
        body: JSON.stringify({
          task: requestedTask,
          project_name: projectName.trim() || project.name || 'project',
          workspace_path: project.rootPath,
          cloud_context_consent: cloudContextConsent,
          permission_mode: readOnlyTask ? 'read_only' : 'auto',
        }),
      })
      setCurrentTask(created)

      setLiveEvents(e => [...e, { type: 'status', data: { message: 'Formulating implementation plan…' } }])
      const planned = await apiAtBaseUrl<CodingTask>(apiBase, `/api/coding-tasks/${created.id}/plan`, {
        method: 'POST',
        body: JSON.stringify({ mode: providerMode, ...providerSelection, workspace_summary: workspaceSummary }),
      }, 300000)
      setCurrentTask(planned)
      setLiveEvents(e => [...e, { type: 'status', data: { message: `Plan ready · ${planned.plan.length} steps` } }])

      const effectiveReadOnly = planned.permission_mode === 'read_only'
      setLiveEvents(e => [...e, {
        type: 'status',
        data: {
          message: effectiveReadOnly
            ? 'Read-only task: backend-enforced inspection only. File changes and terminal commands are disabled.'
            : autoApplyMode
              ? 'Autonomous Edit & Verify mode: non-destructive edits are checkpointed to disk so tests run on real code (1-click Rollback available).'
              : 'Review-first mode: no project files are changed until you approve the proposed diffs.',
        },
      }])
      await runTask(planned.id, workspaceSummary, autoApplyMode && !effectiveReadOnly)
      if (autoApplyMode && !effectiveReadOnly && onRefreshProject) await onRefreshProject()
    } catch (err: any) {
      setError(err?.message || 'Agent failed')
    } finally {
      setBusy(false)
    }
  }

  async function startFollowUp() {
    if (!currentTask || !followUp.trim() || busy) return
    const nextPrompt = [
      `Follow-up on previous task: ${currentTask.task}`,
      currentTask.summary ? `Previous result: ${currentTask.summary}` : '',
      `New instruction: ${followUp.trim()}`,
    ].filter(Boolean).join('\n\n').slice(0, 9500)
    setFollowUp('')
    setTask(nextPrompt)
    await startAgent(nextPrompt)
  }

  async function handleStartOllama() {
    if (!onStartOllama || startingOllama) return
    setStartingOllama(true)
    try {
      await onStartOllama()
      if (onRefreshOllama) await onRefreshOllama()
    } finally {
      setStartingOllama(false)
    }
  }

  async function applyApproved() {
    if (!currentTask || approvedPaths.size === 0) return
    setBusy(true)
    setError('')
    try {
      await apiAtBaseUrl(apiBase, `/api/coding-tasks/${currentTask.id}/approve`, {
        method: 'POST',
        body: JSON.stringify({ approved_paths: [...approvedPaths] }),
      })
      const updated = await apiAtBaseUrl<CodingTask>(apiBase, `/api/coding-tasks/${currentTask.id}`)
      setCurrentTask(updated)
      setLiveEvents(e => [...e, { type: 'completed', data: { message: `Applied ${approvedPaths.size} file(s) with safety checkpoint.` } }])
      if (onRefreshProject) await onRefreshProject()
    } catch (err: any) {
      setError(err?.message || 'Apply failed')
    } finally {
      setBusy(false)
    }
  }

  async function rollback() {
    if (!currentTask) return
    if (!confirm('Roll back all applied changes from this task’s checkpoint?')) return
    setBusy(true)
    setError('')
    try {
      await apiAtBaseUrl(apiBase, `/api/coding-tasks/${currentTask.id}/rollback`, { method: 'POST', body: JSON.stringify({}) })
      const updated = await apiAtBaseUrl<CodingTask>(apiBase, `/api/coding-tasks/${currentTask.id}`)
      setCurrentTask(updated)
      setLiveEvents(e => [...e, { type: 'status', data: { message: 'Rolled back workspace to pre-task checkpoint.' } }])
      if (onRefreshProject) await onRefreshProject()
    } catch (err: any) {
      setError(err?.message || 'Rollback failed')
    } finally {
      setBusy(false)
    }
  }

  async function runCodeReview() {
    if (!currentTask || reviewBusy) return
    setReviewBusy(true)
    setError('')
    try {
      const result = await apiAtBaseUrl<CodeReviewResult>(apiBase, `/api/coding-tasks/${currentTask.id}/review`, {
        method: 'POST',
        body: JSON.stringify({ mode: providerMode, ...providerSelection }),
      })
      setReview(result)
    } catch (err: any) {
      setError(err?.message || 'Code review failed')
    } finally {
      setReviewBusy(false)
    }
  }

  async function cancelTask() {
    if (!currentTask) return
    try {
      cancelRequested.current = true
      if (activeCommandId && project?.id) {
        await window.novaDesktop?.cancelAgentCommand(project.id, activeCommandId)
      }
      await apiAtBaseUrl(apiBase, `/api/coding-tasks/${currentTask.id}/cancel`, { method: 'POST', body: '{}' })
      setCurrentTask(t => t ? { ...t, status: 'cancelled' } : t)
      setActiveCommandId(null)
      setBusy(false)
    } catch (err: any) {
      setError(err?.message || 'Cancel failed')
    }
  }

  async function submitCommandResult(
    approved: boolean,
    result?: { exitCode: number | null; output: string },
  ) {
    if (!currentTask) return
    const pending = currentTask.execution_state?.pending_approval
    if (!pending) return
    const workspaceSummary = project?.intelligence?.summary || ''
    setBusy(true)
    setError('')
    try {
      const updated = await apiAtBaseUrl<CodingTask>(
        apiBase,
        `/api/coding-tasks/${currentTask.id}/tool-result`,
        {
          method: 'POST',
          body: JSON.stringify({
            approval_id: pending.approval_id,
            approved,
            exit_code: result?.exitCode ?? null,
            output: result?.output || '',
          }),
        },
      )
      setCurrentTask(updated)
      setLiveEvents(events => [...events, {
        type: approved ? 'tool_result' : 'tool_rejected',
        data: { message: approved ? `Command finished: ${pending.parameters.command}` : `Command rejected: ${pending.parameters.command}` },
      }])
      await runTask(updated.id, workspaceSummary)
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Could not submit the command result.')
    } finally {
      setActiveCommandId(null)
      setBusy(false)
    }
  }

  async function approvePendingCommand() {
    const pending = currentTask?.execution_state?.pending_approval
    if (!currentTask || !pending) return
    if (!isNovaDesktopApp() || !project?.id || !window.novaDesktop?.runAgentCommand) {
      setError('Approved development commands can only run in Nova Desktop with the selected project workspace.')
      return
    }
    const commandId = window.crypto?.randomUUID?.() || `nova-agent-${currentTask.id}-${Date.now()}`
    cancelRequested.current = false
    setActiveCommandId(commandId)
    setBusy(true)
    setError('')
    try {
      const result = await window.novaDesktop.runAgentCommand(
        project.id,
        pending.parameters.command || '',
        pending.parameters.timeout || 60,
        commandId,
      )
      if (cancelRequested.current) return
      await submitCommandResult(result.approved, {
        exitCode: result.exitCode,
        output: result.output,
      })
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Command execution failed.')
      setBusy(false)
      setActiveCommandId(null)
    }
  }

  const isRunning = busy || currentTask?.status === 'executing' || currentTask?.status === 'planning'
  const awaitingApproval = currentTask?.status === 'awaiting_approval'
  const pendingCommand = currentTask?.execution_state?.pending_approval
  const resolvedProvider = taskProvider || 'provider selected at runtime'
  const hasActiveCheckpoint = Boolean(currentTask?.checkpoints?.some(cp => cp.status === 'active'))
  const hasUnappliedProposals = Boolean(currentTask?.proposals?.some(p => !p._applied_in_loop || p.action === 'delete'))

  return (
    <div className="coding-agent-panel">

      {/* ── Header ── */}
      <div className="agent-panel-header">
        <div className="panel-heading-row">
          <span className="eyebrow"><span /> CODING AGENT</span>
          <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
            {onChooseProject && (
              <button className="subtle-button" onClick={onChooseProject} title="Select local workspace folder">
                <FolderOpen size={13} /> {project ? project.name : 'Choose workspace'}
              </button>
            )}
            <button className="icon-button" onClick={() => setShowTaskList(s => !s)} title="Task history">
              <RefreshCw size={14} />
            </button>
          </div>
        </div>
        <h2>Nova Local Coding Agent</h2>
        <p className="agent-panel-sub">
          Connected to your local Ollama model. Inspects repositories, plans code changes, and verifies work with approved project tests.
        </p>
      </div>

      {/* ── Task history dropdown ── */}
      {showTaskList && tasks.length > 0 && (
        <div className="agent-task-history">
          {tasks.slice(0, 8).map(t => (
            <button
              key={t.id}
              className="agent-task-history-item"
              onClick={() => {
                setCurrentTask(t)
                setReview(null)
                setLiveEvents([])
                setShowTaskList(false)
                setTaskProvider(t.execution_state?.provider
                  ? `${t.execution_state.provider}${t.execution_state.model ? ` · ${t.execution_state.model}` : ''}`
                  : '')
                setApprovedPaths(new Set(t.proposals.map(p => p.path)))
              }}
            >
              <span className="history-status-dot" style={{ background: statusColor(t.status) }} />
              <span className="history-task-text">{t.task.slice(0, 60)}</span>
              <span className="history-status-label">{t.status}</span>
            </button>
          ))}
        </div>
      )}

      {/* ── Task Input ── */}
      {!currentTask && (
        <div className="agent-input-block">
          {project?.rootPath && (
            <div className="agent-workspace-banner">
              <FolderOpen size={14} />
              <div>
                <strong>Linked Workspace: {project.name}</strong>
                <span>{project.rootPath} · {project.files.length} files indexed</span>
              </div>
            </div>
          )}
          {!isNovaDesktopApp() && (
            <div className="agent-error">
              <AlertCircle size={14} />
              <span>Local project inspection and execution require Nova Desktop. Hosted web chat remains available for cloud-only conversations.</span>
            </div>
          )}
          {!project?.rootPath && isNovaDesktopApp() && (
            <div className="agent-workspace-banner">
              <FolderOpen size={14} />
              <div><strong>Choose a project workspace to begin</strong><span>Nova can only inspect and modify the folder selected in this desktop session.</span></div>
            </div>
          )}
          <label className="intel-field">
            Task description
            <textarea
              rows={3}
              placeholder="Build a login system in React + FastAPI, fix failing tests, or refactor a module… (Ctrl+Enter to run)"
              value={task}
              onChange={e => setTask(e.target.value)}
              onKeyDown={e => {
                if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && task.trim() && project?.rootPath && isNovaDesktopApp() && agentAvailability.ready && !busy) {
                  e.preventDefault()
                  void startAgent()
                }
              }}
              disabled={busy}
            />
          </label>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
            {[
              { label: 'Explain architecture', prompt: 'Inspect the repository structure and main entry points, then explain how this project works. Do not modify any files.', readOnly: true },
              { label: 'Review git diff', prompt: 'Inspect git status and git diff, and summarize the uncommitted changes and any potential issues. Do not modify any files.', readOnly: true },
              { label: 'Fix failing tests', prompt: 'Run the project test suite, diagnose any failing tests, implement the minimal fix, and re-run tests to verify.', readOnly: false },
              { label: 'Write unit tests', prompt: 'Inspect the core modules and existing test suite, add focused unit tests for uncovered edge cases, and run the tests.', readOnly: false },
            ].map(preset => (
              <button
                key={preset.label}
                type="button"
                className="subtle-button"
                disabled={busy}
                onClick={() => {
                  setTask(preset.prompt)
                  setReadOnlyTask(preset.readOnly)
                  if (!preset.readOnly) setAutoApplyMode(true)
                }}
              >
                {preset.label}
              </button>
            ))}
          </div>
          <div className="agent-form-grid">
            <label className="intel-field">
              Project name
              <input
                type="text"
                placeholder="my-project"
                value={projectName}
                onChange={e => setProjectName(e.target.value)}
                disabled={busy}
              />
            </label>
            <label className="intel-field">
              Selected workspace
              <input
                type="text"
                placeholder="Choose a project workspace"
                value={project?.rootPath || ''}
                readOnly
                disabled={!project?.rootPath}
              />
            </label>
          </div>
          <div className="agent-form-grid">
            <label className="intel-field">
              Execution mode
              <select
                value={readOnlyTask ? 'read-only' : autoApplyMode ? 'autonomous' : 'review-first'}
                onChange={e => {
                  const value = e.target.value
                  setReadOnlyTask(value === 'read-only')
                  if (value !== 'read-only') setAutoApplyMode(value === 'autonomous')
                }}
                disabled={busy}
              >
                <option value="read-only">Read-Only (Inspection Only)</option>
                <option value="autonomous">Autonomous Edit &amp; Verify (Checkpointed)</option>
                <option value="review-first">Review-First (Stage Proposals Only)</option>
              </select>
            </label>
            <label className="intel-field">
              Local Ollama model
              <div style={{ display: 'flex', gap: '6px' }}>
                <select
                  value={ollamaModel}
                  onChange={e => onSelectOllamaModel?.(e.target.value)}
                  disabled={busy || !ollamaModels.length || providerMode === 'cloud-only'}
                  style={{ flex: 1 }}
                >
                  {!ollamaModels.length && <option value="">No local models discovered</option>}
                  {ollamaModels.filter(m => !m.is_embedding).map(m => (
                    <option key={m.name} value={m.name}>
                      {m.name}{m.coding_capable ? ' · coder' : ''}{m.running ? ' · running' : ''}
                    </option>
                  ))}
                </select>
                {onRefreshOllama && (
                  <button type="button" className="subtle-button" onClick={() => void onRefreshOllama()} title="Refresh local Ollama models" disabled={busy}>
                    <RefreshCw size={13} />
                  </button>
                )}
              </div>
            </label>
          </div>
          <div className="agent-workspace-banner">
            <Zap size={14} />
            <div><strong>Local Ollama · {ollamaModel || 'No model selected'}</strong><span>{ollamaStatus || agentProviderStatus}</span>{providerTestStatus && <span role="status">{providerTestStatus}</span>}</div>
            <div style={{ display: 'flex', gap: '6px' }}>
              {onStartOllama && providerMode !== 'cloud-only' && !ollamaModels.length && (
                <button className="primary-button" disabled={startingOllama || busy} onClick={() => void handleStartOllama()}>
                  {startingOllama ? 'Starting…' : 'Start Ollama'}
                </button>
              )}
              <button className="subtle-button" disabled={providerTestBusy || busy || !agentAvailability.ready} onClick={() => void testAgentProvider()}>
                {providerTestBusy ? <><Activity size={12}/> Testing…</> : 'Test generation'}
              </button>
            </div>
          </div>
          <div className={`agent-capability-status ${agentAvailability.ready ? 'ready' : 'unavailable'}`}>
            <span className="agent-status-dot" />
            <span>{agentAvailability.message}</span>
            {project?.rootPath && <span>Workspace tools: file inspection, search, proposed edits, Git inspection; command execution requires native approval.</span>}
          </div>
          {providerMode !== 'local-only' && (
            <label className="agent-cloud-consent">
              <input
                type="checkbox"
                checked={cloudContextConsent}
                onChange={event => setCloudContextConsent(event.target.checked)}
                disabled={busy}
              />
              <span>I consent to sending this task, recent conversation context, and project summary to the configured cloud AI provider when routing requires it.</span>
            </label>
          )}
          <button
            className="primary-button"
            disabled={busy || !task.trim() || !project?.rootPath || !isNovaDesktopApp() || !agentAvailability.ready}
            onClick={() => void startAgent()}
          >
            {busy ? <><Activity size={14} /> Running…</> : <><Play size={14} /> Start Coding Agent</>}
          </button>
        </div>
      )}

      {/* ── Current Task View ── */}
      {currentTask && (
        <div className="agent-task-view">

          {/* Status bar */}
          <div className="agent-status-bar">
            <span className="agent-status-dot" style={{ background: statusColor(currentTask.status) }} />
            <strong>{currentTask.status.replace('_', ' ').toUpperCase()}</strong>
            <span className="agent-task-title-preview">{currentTask.task.slice(0, 60)}</span>
            <span className="agent-provider-label">{providerMode} · {resolvedProvider}</span>
            <div style={{ flex: 1 }} />
            {isRunning && (
              <button className="subtle-button" onClick={() => void cancelTask()}>
                <X size={13} /> Cancel
              </button>
            )}
            <button className="subtle-button" onClick={() => { setCurrentTask(null); setLiveEvents([]); setReview(null); setTask('') }}>
              New task
            </button>
          </div>

          {pendingCommand && (
            <div className="agent-command-approval">
              <div className="panel-title"><Shield size={14} /> Desktop approval required</div>
              <p>Nova will execute this command only after you approve it in the native desktop dialog.</p>
              <code>{pendingCommand.parameters.command}</code>
              <div className="agent-approval-actions">
                <button className="primary-button" disabled={busy || !project?.id} onClick={() => void approvePendingCommand()}>
                  <Play size={14} /> Approve &amp; run
                </button>
                <button className="subtle-button" disabled={busy} onClick={() => void submitCommandResult(false)}>
                  <X size={14} /> Reject
                </button>
                {activeCommandId && (
                  <button className="subtle-button" onClick={() => void cancelTask()}>
                    <X size={14} /> Cancel task
                  </button>
                )}
              </div>
            </div>
          )}

          {/* Plan stepper */}
          {currentTask.plan.length > 0 && (
            <div className="agent-plan-stepper">
              <div className="panel-title"><FileCode size={14} /> Implementation Plan</div>
              {currentTask.plan.map(step => (
                <div key={step.id} className={`plan-step plan-step--${step.status}`}>
                  <span className="plan-step-num">{step.id}</span>
                  <span className="plan-step-desc">{step.description}</span>
                  <span className="plan-step-status">{step.status}</span>
                </div>
              ))}
            </div>
          )}

          {/* Live event log */}
          {liveEvents.length > 0 && (
            <div className="agent-event-log">
              <div className="panel-title"><Activity size={14} /> Agent Execution Log</div>
              {liveEvents.map((ev, idx) => (
                <div key={idx} className={`agent-event agent-event--${ev.type}`}>
                  {eventIcon(ev.type)}
                  <span className="agent-event-text">
                    {ev.data?.thought || ev.data?.message || ev.data?.details ||
                      (ev.data?.tool ? `${ev.data.tool}(${JSON.stringify(ev.data.parameters || {}).slice(0, 80)})` : ev.type)}
                  </span>
                </div>
              ))}
              <div ref={logsEndRef} />
            </div>
          )}

          {/* Stored events (from DB) */}
          {currentTask.events.length > 0 && liveEvents.length === 0 && (
            <div className="agent-event-log">
              <div className="panel-title"><Activity size={14} /> Event History ({currentTask.events.length})</div>
              {currentTask.events.slice(-25).map((ev, idx) => (
                <div
                  key={idx}
                  className={`agent-event agent-event--${ev.event_type}`}
                  onClick={() => setExpandedEvent(expandedEvent === idx ? null : idx)}
                >
                  {eventIcon(ev.event_type)}
                  <span className="agent-event-text">{ev.message}</span>
                  {ev.tool_name && <span className="agent-event-tool">{ev.tool_name}</span>}
                  {expandedEvent === idx && ev.tool_output && (
                    <pre className="agent-event-detail">{ev.tool_output.slice(0, 1200)}</pre>
                  )}
                </div>
              ))}
            </div>
          )}

          {/* Proposals & Diffs */}
          {currentTask.proposals.length > 0 && (
            <div className="agent-proposals">
              <div className="panel-title" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span><FileCode size={14} /> File Changes ({currentTask.proposals.length} files)</span>
                <div style={{ display: 'flex', gap: '8px' }}>
                  <button className="subtle-button" disabled={reviewBusy} onClick={() => void runCodeReview()}>
                    <Search size={13} /> {reviewBusy ? 'Reviewing…' : 'AI Code Review'}
                  </button>
                  {hasUnappliedProposals && (
                    <button className="subtle-button" onClick={approveAll}>Select all</button>
                  )}
                </div>
              </div>
              {currentTask.proposals.map(proposal => (
                <div key={proposal.path} className={`proposal-card agent-proposal ${approvedPaths.has(proposal.path) ? 'proposal-approved' : ''}`}>
                  <div className="proposal-heading">
                    <button
                      className="proposal-toggle"
                      onClick={() => setExpandedProposal(expandedProposal === proposal.path ? null : proposal.path)}
                    >
                      {expandedProposal === proposal.path ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                      <code className="proposal-path">{proposal.path}</code>
                      <span className={`proposal-badge proposal-badge--${proposal.action}`}>{proposal.action}</span>
                      <span className="diff-stat">+{proposal.additions} -{proposal.deletions}</span>
                      {proposal._applied_in_loop && (
                        <span className="proposal-applied-pill">checkpointed</span>
                      )}
                    </button>
                    {(!proposal._applied_in_loop || proposal.action === 'delete') && awaitingApproval && (
                      <label className="proposal-approve-label">
                        <input
                          type="checkbox"
                          checked={approvedPaths.has(proposal.path)}
                          onChange={() => toggleApproval(proposal.path)}
                        />
                        Approve
                      </label>
                    )}
                  </div>
                  {expandedProposal === proposal.path && (
                    <DiffViewer diff={proposal.unified_diff} />
                  )}
                </div>
              ))}

              <div className="agent-approval-actions">
                {awaitingApproval && hasUnappliedProposals && (
                  <button
                    className="primary-button"
                    disabled={busy || approvedPaths.size === 0}
                    onClick={() => void applyApproved()}
                  >
                    <Check size={14} /> Apply {approvedPaths.size} file{approvedPaths.size !== 1 ? 's' : ''}
                  </button>
                )}
                {(hasActiveCheckpoint || currentTask.status === 'completed') && currentTask.status !== 'rolled_back' && (
                  <button className="subtle-button" disabled={busy || !hasActiveCheckpoint} onClick={() => void rollback()}>
                    <RotateCcw size={14} /> Rollback checkpoint
                  </button>
                )}
              </div>
            </div>
          )}

          {/* Code Review Card */}
          {review && (
            <div className="agent-review-card">
              <div className="agent-review-header">
                <strong><Shield size={14} /> AI Code Review</strong>
                <span className={`review-risk-badge review-risk--${review.overall_risk}`}>
                  Risk: {review.overall_risk.toUpperCase()}
                </span>
              </div>
              <p className="agent-review-summary">{review.summary}</p>
              {review.findings.length > 0 ? (
                <div className="agent-review-findings">
                  {review.findings.map((f, i) => (
                    <div key={i} className={`review-finding review-finding--${f.severity}`}>
                      <div className="review-finding-head">
                        <span className="review-sev">{f.severity.toUpperCase()}</span>
                        <strong>{f.title}</strong>
                        {f.file && <code>{f.file}</code>}
                      </div>
                      <p>{f.detail}</p>
                      {f.suggestion && <small>Suggestion: {f.suggestion}</small>}
                    </div>
                  ))}
                </div>
              ) : (
                <div className="agent-review-clean">No bugs or regressions flagged.</div>
              )}
            </div>
          )}

          {/* Summary */}
          {currentTask.summary && (
            <div className="agent-summary">
              <Shield size={14} />
              <span>{currentTask.summary}</span>
            </div>
          )}

          {/* Error */}
          {(error || currentTask.error_message) && (
            <div className="agent-error">
              <AlertCircle size={14} />
              <span>{error || currentTask.error_message}</span>
            </div>
          )}

          {/* Follow-up prompt (Codex-style iterative continuation) */}
          {!isRunning && !pendingCommand && (
            <div className="agent-followup-box" style={{ display: 'flex', gap: '8px', alignItems: 'center', marginTop: '8px' }}>
              <input
                type="text"
                value={followUp}
                onChange={e => setFollowUp(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter' && followUp.trim() && !busy) {
                    e.preventDefault()
                    void startFollowUp()
                  }
                }}
                placeholder="Ask a follow-up (e.g. 'Add unit tests for this' or 'Fix the failing check')…"
                disabled={busy}
                style={{ flex: 1, padding: '8px 12px', borderRadius: '8px', border: '1px solid var(--border-subtle)', background: 'var(--bg-elevated)', color: 'var(--fg-primary)' }}
              />
              <button className="primary-button" disabled={busy || !followUp.trim()} onClick={() => void startFollowUp()}>
                <Play size={13} /> Follow up
              </button>
            </div>
          )}
        </div>
      )}

      {/* Top-level error (before task created) */}
      {error && !currentTask && (
        <div className="agent-error">
          <AlertCircle size={14} />
          <span>{error}</span>
        </div>
      )}
    </div>
  )
}
