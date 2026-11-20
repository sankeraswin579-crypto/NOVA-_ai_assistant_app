import { useEffect, useRef, useState } from 'react'
import { Activity, AlertCircle, Check, ChevronDown, ChevronRight, FileCode, FolderOpen, Play, RefreshCw, RotateCcw, Shield, Terminal, X, Zap } from 'lucide-react'
import { api, getApiBaseUrl, streamApi } from './api'
import './CodingAgentPanel.css'

// ─── Types ───────────────────────────────────────────────────────────────────

type TaskStatus = 'queued' | 'planning' | 'executing' | 'awaiting_approval' | 'applying' | 'completed' | 'failed' | 'cancelled' | 'rolled_back'

type PlanStep = { id: number; description: string; status: 'pending' | 'in_progress' | 'completed' | 'failed' }

type Proposal = {
  path: string
  action: 'create' | 'edit'
  unified_diff: string
  additions: number
  deletions: number
  summary: string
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

type CodingTask = {
  id: number
  task: string
  project_name: string
  workspace_path: string
  status: TaskStatus
  plan: PlanStep[]
  proposals: Proposal[]
  summary?: string
  error_message?: string
  events: AgentEvent[]
  created_at: string
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

function statusColor(status: TaskStatus): string {
  switch (status) {
    case 'completed': return 'var(--accent-mint)'
    case 'failed': return 'var(--accent-red, #f87171)'
    case 'awaiting_approval': return 'var(--accent-gold, #fbbf24)'
    case 'executing': case 'planning': return 'var(--accent-cyan)'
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
    default: return <Activity size={12} style={{ color: 'var(--fg-muted)' }} />
  }
}

// ─── Diff Viewer ─────────────────────────────────────────────────────────────

function DiffViewer({ diff }: { diff: string }) {
  return (
    <pre className="agent-diff-viewer">
      {diff.split('\n').map((line, i) => {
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

export default function CodingAgentPanel({ apiBase }: { apiBase: string }) {
  const [task, setTask] = useState('')
  const [projectName, setProjectName] = useState('')
  const [workspacePath, setWorkspacePath] = useState('')
  const [mode, setMode] = useState<'local-only' | 'local-first' | 'cloud-first'>('local-only')
  const [busy, setBusy] = useState(false)
  const [currentTask, setCurrentTask] = useState<CodingTask | null>(null)
  const [liveEvents, setLiveEvents] = useState<{ type: string; data: any }[]>([])
  const [approvedPaths, setApprovedPaths] = useState<Set<string>>(new Set())
  const [expandedProposal, setExpandedProposal] = useState<string | null>(null)
  const [expandedEvent, setExpandedEvent] = useState<number | null>(null)
  const [error, setError] = useState('')
  const [tasks, setTasks] = useState<CodingTask[]>([])
  const [showTaskList, setShowTaskList] = useState(false)
  const logsEndRef = useRef<HTMLDivElement>(null)

  // Load task history
  useEffect(() => {
    if (!apiBase) return
    api<CodingTask[]>('/api/coding-tasks').then(setTasks).catch(() => {})
  }, [apiBase, currentTask?.status])

  // Auto-scroll logs
  useEffect(() => {
    logsEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [liveEvents])

  // Toggle approval of a proposal path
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

  async function startAgent() {
    if (!task.trim() || !workspacePath.trim()) return
    setError('')
    setBusy(true)
    setLiveEvents([])
    setCurrentTask(null)
    setApprovedPaths(new Set())

    try {
      // 1. Create task
      const created = await api<CodingTask>('/api/coding-tasks', {
        method: 'POST',
        body: JSON.stringify({
          task: task.trim(),
          project_name: projectName.trim() || 'project',
          workspace_path: workspacePath.trim(),
        }),
      })
      setCurrentTask(created)

      // 2. Generate plan
      setLiveEvents(e => [...e, { type: 'status', data: { message: '🧠 Generating implementation plan…' } }])
      const planned = await api<CodingTask>(`/api/coding-tasks/${created.id}/plan`, {
        method: 'POST',
        body: JSON.stringify({ mode }),
      })
      setCurrentTask(planned)
      setLiveEvents(e => [...e, { type: 'status', data: { message: `📋 Plan ready · ${planned.plan.length} steps` } }])

      // 3. Run autonomous loop (SSE)
      setLiveEvents(e => [...e, { type: 'status', data: { message: '🤖 Agent running…' } }])
      await streamApi(
        `/api/coding-tasks/${planned.id}/run`,
        { mode, max_iterations: 15 },
        (event) => {
          setLiveEvents(e => [...e, { type: event.type, data: event }])
          if (event.type === 'task_update' && (event as any).task) {
            setCurrentTask((event as any).task)
            if ((event as any).task.proposals?.length) {
              setApprovedPaths(new Set((event as any).task.proposals.map((p: Proposal) => p.path)))
            }
          }
        },
      )
    } catch (err: any) {
      setError(err?.message || 'Agent failed')
    } finally {
      setBusy(false)
    }
  }

  async function applyApproved() {
    if (!currentTask || approvedPaths.size === 0) return
    setBusy(true)
    setError('')
    try {
      await api(`/api/coding-tasks/${currentTask.id}/approve`, {
        method: 'POST',
        body: JSON.stringify({ approved_paths: [...approvedPaths] }),
      })
      const updated = await api<CodingTask>(`/api/coding-tasks/${currentTask.id}`)
      setCurrentTask(updated)
      setLiveEvents(e => [...e, { type: 'status', data: { message: `✅ Applied ${approvedPaths.size} file(s) to workspace.` } }])
    } catch (err: any) {
      setError(err?.message || 'Apply failed')
    } finally {
      setBusy(false)
    }
  }

  async function rollback() {
    if (!currentTask) return
    if (!confirm('Roll back all applied changes for this task?')) return
    setBusy(true)
    try {
      await api(`/api/coding-tasks/${currentTask.id}/rollback`, { method: 'POST', body: JSON.stringify({}) })
      const updated = await api<CodingTask>(`/api/coding-tasks/${currentTask.id}`)
      setCurrentTask(updated)
    } catch (err: any) {
      setError(err?.message || 'Rollback failed')
    } finally {
      setBusy(false)
    }
  }

  async function cancelTask() {
    if (!currentTask) return
    try {
      await api(`/api/coding-tasks/${currentTask.id}/cancel`, { method: 'POST', body: '{}' })
      setCurrentTask(t => t ? { ...t, status: 'cancelled' } : t)
      setBusy(false)
    } catch (err: any) {
      setError(err?.message || 'Cancel failed')
    }
  }

  const isRunning = busy || currentTask?.status === 'executing' || currentTask?.status === 'planning'
  const awaitingApproval = currentTask?.status === 'awaiting_approval'

  return (
    <div className="coding-agent-panel">

      {/* ── Header ── */}
      <div className="agent-panel-header">
        <div className="panel-heading-row">
          <span className="eyebrow"><span/>  CODING AGENT</span>
          <button className="icon-button" onClick={() => setShowTaskList(s => !s)} title="Task history">
            <RefreshCw size={14} />
          </button>
        </div>
        <h2>Nova Autonomous Coder</h2>
        <p className="agent-panel-sub">Describe a coding task. Nova plans, writes, runs tests, and proposes changes for your review.</p>
      </div>

      {/* ── Task history dropdown ── */}
      {showTaskList && tasks.length > 0 && (
        <div className="agent-task-history">
          {tasks.slice(0, 8).map(t => (
            <button
              key={t.id}
              className="agent-task-history-item"
              onClick={() => { setCurrentTask(t); setShowTaskList(false); setApprovedPaths(new Set(t.proposals.map(p => p.path))) }}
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
          <label className="intel-field">
            Task description
            <textarea
              rows={3}
              placeholder="Add dark mode toggle to the React frontend…"
              value={task}
              onChange={e => setTask(e.target.value)}
              disabled={busy}
            />
          </label>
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
            Workspace path (absolute)
            <input
              type="text"
              placeholder="C:\Users\you\projects\my-app"
              value={workspacePath}
              onChange={e => setWorkspacePath(e.target.value)}
              disabled={busy}
            />
          </label>
          <label className="intel-field">
            AI routing
            <select value={mode} onChange={e => setMode(e.target.value as any)} disabled={busy}>
              <option value="local-only">Local-only (Ollama)</option>
              <option value="local-first">Local-first (fallback to cloud)</option>
              <option value="cloud-first">Cloud-first</option>
            </select>
          </label>
          <button
            className="primary-button"
            disabled={busy || !task.trim() || !workspacePath.trim()}
            onClick={() => void startAgent()}
          >
            {busy ? <><Activity size={14} /> Starting…</> : <><Play size={14} /> Start Agent</>}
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
            <span className="agent-task-title-preview">{currentTask.task.slice(0, 50)}</span>
            <div style={{ flex: 1 }} />
            {isRunning && (
              <button className="subtle-button" onClick={() => void cancelTask()}>
                <X size={13} /> Cancel
              </button>
            )}
            <button className="subtle-button" onClick={() => { setCurrentTask(null); setLiveEvents([]); setTask(''); }}>
              New task
            </button>
          </div>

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
              <div className="panel-title"><Activity size={14} /> Agent Log</div>
              {liveEvents.map((ev, idx) => (
                <div key={idx} className={`agent-event agent-event--${ev.type}`}>
                  {eventIcon(ev.type)}
                  <span className="agent-event-text">
                    {ev.data?.thought || ev.data?.message || ev.data?.details ||
                      (ev.data?.tool ? `${ev.data.tool}(${JSON.stringify(ev.data.parameters || {}).slice(0, 60)})` : ev.type)}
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
              {currentTask.events.slice(-20).map((ev, idx) => (
                <div
                  key={idx}
                  className={`agent-event agent-event--${ev.event_type}`}
                  onClick={() => setExpandedEvent(expandedEvent === idx ? null : idx)}
                >
                  {eventIcon(ev.event_type)}
                  <span className="agent-event-text">{ev.message}</span>
                  {ev.tool_name && <span className="agent-event-tool">{ev.tool_name}</span>}
                  {expandedEvent === idx && ev.tool_output && (
                    <pre className="agent-event-detail">{ev.tool_output.slice(0, 800)}</pre>
                  )}
                </div>
              ))}
            </div>
          )}

          {/* Proposals */}
          {currentTask.proposals.length > 0 && (
            <div className="agent-proposals">
              <div className="panel-title" style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span><FileCode size={14} /> Proposed Changes ({currentTask.proposals.length} files)</span>
                <button className="subtle-button" onClick={approveAll}>Approve all</button>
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
                    </button>
                    <label className="proposal-approve-label">
                      <input
                        type="checkbox"
                        checked={approvedPaths.has(proposal.path)}
                        onChange={() => toggleApproval(proposal.path)}
                      />
                      Approve
                    </label>
                  </div>
                  {expandedProposal === proposal.path && (
                    <DiffViewer diff={proposal.unified_diff} />
                  )}
                </div>
              ))}

              {awaitingApproval && (
                <div className="agent-approval-actions">
                  <button
                    className="primary-button"
                    disabled={busy || approvedPaths.size === 0}
                    onClick={() => void applyApproved()}
                  >
                    <Check size={14} /> Apply {approvedPaths.size} file{approvedPaths.size !== 1 ? 's' : ''}
                  </button>
                  <button className="subtle-button" disabled={busy} onClick={() => void rollback()}>
                    <RotateCcw size={14} /> Rollback
                  </button>
                </div>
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
