import { useState } from 'react'
import { Brain, Calendar, Check, CheckSquare, Plus, Sparkles, Square, Trash2 } from 'lucide-react'
import { api } from './api'

export type PersonalTask = {
  id: number
  title: string
  notes: string
  due_date?: string | null
  priority: 'low' | 'medium' | 'high'
  status: 'open' | 'done'
  created_at: string
  updated_at: string
}

export type UserMemoryItem = {
  id: number
  content: string
  created_at: string
  updated_at: string
}

type PersonalAssistantHubProps = {
  tasks: PersonalTask[]
  memories: UserMemoryItem[]
  onRefresh: () => Promise<void>
  onNotify: (message: string) => void
  onAskAssistant: (prompt: string) => void
}

export default function PersonalAssistantHub({
  tasks,
  memories,
  onRefresh,
  onNotify,
  onAskAssistant,
}: PersonalAssistantHubProps) {
  const [taskTitle, setTaskTitle] = useState('')
  const [taskNotes, setTaskNotes] = useState('')
  const [taskDue, setTaskDue] = useState('')
  const [taskPriority, setTaskPriority] = useState<'low' | 'medium' | 'high'>('medium')
  const [taskFilter, setTaskFilter] = useState<'open' | 'done' | 'all'>('open')
  const [memoryText, setMemoryText] = useState('')
  const [busy, setBusy] = useState(false)

  const openCount = tasks.filter(t => t.status === 'open').length
  const visibleTasks = tasks.filter(t => (taskFilter === 'all' ? true : t.status === taskFilter))

  async function addTask() {
    const title = taskTitle.trim()
    if (!title || busy) return
    setBusy(true)
    try {
      await api('/api/assistant/tasks', {
        method: 'POST',
        body: JSON.stringify({
          title,
          notes: taskNotes.trim(),
          due_date: taskDue.trim() || null,
          priority: taskPriority,
        }),
      })
      setTaskTitle('')
      setTaskNotes('')
      setTaskDue('')
      setTaskPriority('medium')
      await onRefresh()
      onNotify('Task added')
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Could not add task')
    } finally {
      setBusy(false)
    }
  }

  async function toggleTask(task: PersonalTask) {
    try {
      await api(`/api/assistant/tasks/${task.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ status: task.status === 'open' ? 'done' : 'open' }),
      })
      await onRefresh()
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Could not update task')
    }
  }

  async function deleteTask(id: number) {
    try {
      await api(`/api/assistant/tasks/${id}`, { method: 'DELETE' })
      await onRefresh()
      onNotify('Task deleted')
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Could not delete task')
    }
  }

  async function addMemory() {
    const content = memoryText.trim()
    if (!content || busy) return
    setBusy(true)
    try {
      await api('/api/memories', {
        method: 'POST',
        body: JSON.stringify({ content }),
      })
      setMemoryText('')
      await onRefresh()
      onNotify('Memory saved')
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Could not save memory')
    } finally {
      setBusy(false)
    }
  }

  async function deleteMemory(id: number) {
    try {
      await api(`/api/memories/${id}`, { method: 'DELETE' })
      await onRefresh()
      onNotify('Memory removed')
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Could not delete memory')
    }
  }

  return (
    <section className="content-view">
      <div className="page-intro">
        <div className="eyebrow"><span /> PERSONAL ASSISTANT HUB</div>
        <h1>Your tasks.<br /><span>Your memory.</span></h1>
        <p>Track reminders and personal context that Nova automatically uses in AI Assistant chats. Say <code>Remind me to ...</code> or <code>Remember that ...</code> in chat anytime.</p>
      </div>

      <div className="notes-layout">
        <div className="note-editor panel">
          <div className="panel-title"><CheckSquare size={17} /><strong>Tasks &amp; Reminders ({openCount} open)</strong></div>
          <input
            value={taskTitle}
            onChange={e => setTaskTitle(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') void addTask() }}
            placeholder="Add a task or reminder..."
            maxLength={240}
          />
          <div style={{ display: 'flex', gap: '8px' }}>
            <select
              aria-label="Task priority"
              value={taskPriority}
              onChange={e => setTaskPriority(e.target.value as 'low' | 'medium' | 'high')}
              style={{ flex: 1 }}
            >
              <option value="low">Low priority</option>
              <option value="medium">Medium priority</option>
              <option value="high">High priority</option>
            </select>
            <input
              aria-label="Due date"
              type="date"
              value={taskDue}
              onChange={e => setTaskDue(e.target.value)}
              style={{ flex: 1 }}
            />
          </div>
          <textarea
            value={taskNotes}
            onChange={e => setTaskNotes(e.target.value)}
            placeholder="Optional details or context..."
            rows={3}
          />
          <div className="editor-actions" style={{ justifyContent: 'space-between', flexWrap: 'wrap', gap: '8px' }}>
            <button
              className="subtle-button"
              onClick={() => onAskAssistant('Give me a concise daily briefing of my open tasks, priorities, and any relevant notes or memories.')}
            >
              <Sparkles size={14} /> Daily briefing
            </button>
            <button className="primary-button" disabled={!taskTitle.trim() || busy} onClick={() => void addTask()}>
              <Plus size={15} /> Add task
            </button>
          </div>

          <div className="list-toolbar" style={{ marginTop: '14px' }}>
            <div style={{ display: 'flex', gap: '6px' }}>
              {(['open', 'done', 'all'] as const).map(f => (
                <button
                  key={f}
                  className={taskFilter === f ? 'primary-button' : 'subtle-button'}
                  onClick={() => setTaskFilter(f)}
                  style={{ padding: '4px 10px', fontSize: '12px' }}
                >
                  {f === 'open' ? `Open (${openCount})` : f === 'done' ? 'Completed' : 'All'}
                </button>
              ))}
            </div>
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px', marginTop: '10px' }}>
            {visibleTasks.map(task => (
              <article
                key={task.id}
                className="note-card"
                style={{ padding: '10px 12px', opacity: task.status === 'done' ? 0.65 : 1 }}
              >
                <div style={{ display: 'flex', alignItems: 'flex-start', gap: '10px', justifyContent: 'space-between' }}>
                  <button
                    className="subtle-button"
                    onClick={() => void toggleTask(task)}
                    title={task.status === 'open' ? 'Mark complete' : 'Reopen task'}
                    style={{ padding: '4px' }}
                  >
                    {task.status === 'done' ? <Check size={15} /> : <Square size={15} />}
                  </button>
                  <div style={{ flex: 1 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                      <strong style={{ textDecoration: task.status === 'done' ? 'line-through' : 'none' }}>{task.title}</strong>
                      <span style={{ fontSize: '11px', opacity: 0.8, textTransform: 'uppercase' }}>{task.priority}</span>
                      {task.due_date && (
                        <span style={{ fontSize: '11px', display: 'inline-flex', alignItems: 'center', gap: '4px', opacity: 0.8 }}>
                          <Calendar size={11} /> {task.due_date}
                        </span>
                      )}
                    </div>
                    {task.notes && <p style={{ margin: '4px 0 0', fontSize: '13px' }}>{task.notes}</p>}
                  </div>
                  <button className="subtle-button" title="Delete task" onClick={() => void deleteTask(task.id)} style={{ padding: '4px' }}>
                    <Trash2 size={14} />
                  </button>
                </div>
              </article>
            ))}
            {!visibleTasks.length && <div className="empty-panel">No tasks in this view.</div>}
          </div>
        </div>

        <div className="notes-list">
          <div className="panel" style={{ marginBottom: '14px' }}>
            <div className="panel-title"><Brain size={17} /><strong>Persistent Memory ({memories.length})</strong></div>
            <p style={{ fontSize: '13px', opacity: 0.8, marginBottom: '10px' }}>
              Facts saved here are recalled across all your AI Assistant conversations.
            </p>
            <div style={{ display: 'flex', gap: '8px' }}>
              <input
                value={memoryText}
                onChange={e => setMemoryText(e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter') void addMemory() }}
                placeholder="e.g. I prefer concise bullet points and Python 3.11"
                maxLength={2000}
                style={{ flex: 1 }}
              />
              <button className="primary-button" disabled={!memoryText.trim() || busy} onClick={() => void addMemory()}>
                <Plus size={15} /> Save
              </button>
            </div>
          </div>

          {memories.map(m => (
            <article className="note-card" key={m.id}>
              <div className="note-card-top">
                <span className="note-symbol">✦</span>
                <div className="note-controls">
                  <button title="Delete memory" onClick={() => void deleteMemory(m.id)}><Trash2 size={14} /></button>
                </div>
              </div>
              <p style={{ marginTop: '4px' }}>{m.content}</p>
              <small>Saved {new Date(m.updated_at).toLocaleDateString()}</small>
            </article>
          ))}
          {!memories.length && <div className="empty-panel">No saved memories yet. Say "Remember that ..." in chat or add one above.</div>}
        </div>
      </div>
    </section>
  )
}
