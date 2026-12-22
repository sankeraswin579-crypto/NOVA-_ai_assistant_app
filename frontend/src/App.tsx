import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Activity, ArrowUp, Bot, Check, CheckSquare, ChevronDown, Code2, Copy, FileText, FolderOpen, Globe2, MessageSquare, Plus, Save, Search, Send, Settings2, Sparkles, Trash2, Wifi, WifiOff, X, Zap, Play, WandSparkles, Users } from 'lucide-react'
import {
  ApiError, api, apiAtBaseUrl, discoverOllamaModels, getApiBaseUrl, getCloudApiBaseUrl,
  isNovaDesktopApp, LOCAL_API_BASE_URL, persistApiBaseUrl, streamApi, testApiBaseUrl, updateOllamaConfig,
  type OllamaModel, type OllamaRuntimeConfig,
} from './api'
import ProjectWorkspace from './ProjectWorkspace'
import AgentCommandCenter from './AgentCommandCenter'
import CodingAgentPanel from './CodingAgentPanel'
import PersonalAssistantHub, { type PersonalTask, type UserMemoryItem } from './PersonalAssistantHub'
import { resolveChatRoute, type ChatRoute, type ProviderMode } from './providerRouting'
import MarkdownMessage from './MarkdownMessage'
import { buildCodingAgentTask, isCodingIntent } from './codingIntent'

type Note = { id: number; title: string; content: string; updated_at: string }
type Conversation = { id: number; title: string; created_at: string; messages?: { role: string; content: string }[] }
type Message = { role: 'user' | 'assistant'; content: string }
type ProjectSelection = { id: string; name: string; rootPath?: string; files: string[]; intelligence?: WorkspaceIntelligence }
type AutoBot = { id: string; name: string; role: string; description: string; color: string }
function getSavedProviderMode(): ProviderMode {
  const saved = localStorage.getItem('nova-provider-mode')
  if (saved === 'local-only' || saved === 'cloud-only' || saved === 'automatic') return saved
  const previous = localStorage.getItem('nova-ai-mode')
  if (previous === 'cloud-first') return 'cloud-only'
  if (previous === 'local-first') return 'automatic'
  return 'local-only'
}

const defaultBots: AutoBot[] = [
  { id: 'researcher', name: 'Researcher', role: 'Careful research assistant', description: 'Break down a question, surface key considerations, and distinguish facts from assumptions.', color: 'cyan' },
  { id: 'writer', name: 'Writer', role: 'Clear, thoughtful editor', description: 'Draft and refine writing for a specific audience, tone, and purpose.', color: 'violet' },
  { id: 'planner', name: 'Project planner', role: 'Practical project planner', description: 'Turn goals into actionable steps, milestones, dependencies, and risks.', color: 'mint' },
]

const starterPrompts = [
  { icon: '✦', title: 'Daily briefing', text: 'Give me a concise daily briefing of my open tasks, priorities, and recent notes.' },
  { icon: '☑', title: 'Capture a reminder', text: 'Remind me to review my project goals tomorrow morning.' },
  { icon: '↗', title: 'Draft & polish', text: 'Help me draft a clear, professional update for my current project.' },
]

export default function App() {
  const [view, setView] = useState<'chat' | 'assistant-hub' | 'notes' | 'documents' | 'autobots' | 'project' | 'agents'>(() => (
    isNovaDesktopApp() ? 'agents' : 'chat'
  ))
  const [agentTab, setAgentTab] = useState<'coder' | 'command'>('coder')
  const [input, setInput] = useState('')
  const [messages, setMessages] = useState<Message[]>([])
  const [conversationId, setConversationId] = useState<number | null>(null)
  const [conversations, setConversations] = useState<Conversation[]>([])
  const [notes, setNotes] = useState<Note[]>([])
  const [personalTasks, setPersonalTasks] = useState<PersonalTask[]>([])
  const [memories, setMemories] = useState<UserMemoryItem[]>([])
  const [noteTitle, setNoteTitle] = useState('')
  const [noteContent, setNoteContent] = useState('')
  const [editingNote, setEditingNote] = useState<number | null>(null)
  const [search, setSearch] = useState('')
  const [busy, setBusy] = useState(false)
  const [online, setOnline] = useState(false)
  const [connectionResult, setConnectionResult] = useState('')
  const [toast, setToast] = useState('')
  const [docName, setDocName] = useState('')
  const [docContent, setDocContent] = useState('')
  const [documents, setDocuments] = useState<{id:number;filename:string;content:string;indexed?:boolean}[]>([])
  const [showSettings, setShowSettings] = useState(false)
  const [apiUrl, setApiUrl] = useState('http://127.0.0.1:8765')
  const [checkingConnection, setCheckingConnection] = useState(false)
  const [startingLocalApi, setStartingLocalApi] = useState(false)
  const [checkingAI, setCheckingAI] = useState(false)
  const [providerMode, setProviderMode] = useState<ProviderMode>(getSavedProviderMode)
  const providerGeneration = useRef(0)
  const [ollamaModels, setOllamaModels] = useState<OllamaModel[]>([])
  const [ollamaModel, setOllamaModel] = useState(() => localStorage.getItem('nova-ollama-model') || '')
  const [ollamaStatus, setOllamaStatus] = useState('Checking local Ollama…')
  const [ollamaConfig, setOllamaConfig] = useState<OllamaRuntimeConfig | null>(null)
  const [startingOllama, setStartingOllama] = useState(false)
  const [pullModelTag, setPullModelTag] = useState('qwen2.5-coder:7b')
  const [pullProgress, setPullProgress] = useState('')
  const [pullingModel, setPullingModel] = useState(false)
  const [savingOllamaConfig, setSavingOllamaConfig] = useState(false)
  const [geminiStatus, setGeminiStatus] = useState('Checking Gemini…')
  const [chatRoute, setChatRoute] = useState<ChatRoute | null>(null)
  const [bots, setBots] = useState<AutoBot[]>(defaultBots)
  const [selectedBot, setSelectedBot] = useState('researcher')
  const [botTask, setBotTask] = useState('')
  const [botBusy, setBotBusy] = useState(false)
  const [botResult, setBotResult] = useState('')
  const [botName, setBotName] = useState('')
  const [botRole, setBotRole] = useState('')
  const [botDescription, setBotDescription] = useState('')
  const [projectSelection, setProjectSelection] = useState<ProjectSelection | null>(null)
  const [selectedProjectPaths, setSelectedProjectPaths] = useState<string[]>([])
  const [projectContext, setProjectContext] = useState<{ name: string; paths: string[] } | null>(null)
  const [pendingAgentPrompt, setPendingAgentPrompt] = useState('')
  const [aiConnection, setAiConnection] = useState('')
  const [aiOnline, setAiOnline] = useState<boolean | null>(null)
  const [activeAI, setActiveAI] = useState('')
  const [writerAction, setWriterAction] = useState<'generate' | 'rewrite' | 'grammar' | 'summarize' | 'expand' | 'tone' | 'document-qa'>('generate')
  const [writerTone, setWriterTone] = useState('professional')
  const [writerDocumentIds, setWriterDocumentIds] = useState<number[]>([])
  const [writerSources, setWriterSources] = useState<{ filename: string; chunk: number }[]>([])
  const clearPendingAgentPrompt = useCallback(() => setPendingAgentPrompt(''), [])
  useEffect(() => { void getApiBaseUrl().then(setApiUrl) }, [])
  useEffect(() => {
    localStorage.setItem('nova-provider-mode', providerMode)
    localStorage.setItem('nova-ai-mode', providerMode)
  }, [providerMode])
  useEffect(() => { localStorage.setItem('nova-ollama-model', ollamaModel) }, [ollamaModel])
  useEffect(() => {
    try { const stored = localStorage.getItem('nova-autobots'); if (stored) setBots(JSON.parse(stored)) } catch { /* use starter bots */ }
  }, [])
  function saveBots(next: AutoBot[]) { setBots(next); localStorage.setItem('nova-autobots', JSON.stringify(next)) }

  async function refreshProviderStatus() {
    const desktopApp = isNovaDesktopApp()
    const [localResult, healthResult] = await Promise.allSettled([
      desktopApp
        ? window.novaDesktop?.discoverOllamaModels
          ? window.novaDesktop.discoverOllamaModels()
          : discoverOllamaModels(LOCAL_API_BASE_URL)
        : Promise.resolve(null),
      getCloudApiBaseUrl().then(cloudBase =>
        apiAtBaseUrl<{ available: boolean; message: string }>(cloudBase, '/api/ai/providers/gemini/health', {}, 30000),
      ),
    ])
    if (!desktopApp) {
      setOllamaModels([])
      setOllamaStatus('Local model discovery is available in Nova Desktop.')
    } else if (localResult.status === 'fulfilled' && localResult.value) {
      const discovery = localResult.value
      setOllamaModels(discovery.models)
      setOllamaStatus(discovery.message)
      if (discovery.config) setOllamaConfig(discovery.config)
      const chatModels = discovery.models.filter(m => !m.is_embedding)
      setOllamaModel(current => {
        if (current && chatModels.some(model => model.name === current)) return current
        if (discovery.configured_model && chatModels.some(model => model.name === discovery.configured_model)) {
          return discovery.configured_model
        }
        const codingFirst = chatModels.find(model => model.coding_capable)
        return codingFirst?.name || chatModels[0]?.name || discovery.models[0]?.name || ''
      })
    } else if (localResult.status === 'rejected') {
      setOllamaModels([])
      setOllamaStatus(localResult.reason instanceof Error ? localResult.reason.message : 'Local Ollama is unavailable.')
    }
    if (healthResult.status === 'fulfilled') {
      setGeminiStatus(healthResult.value.message)
    } else {
      setGeminiStatus(healthResult.reason instanceof Error ? healthResult.reason.message : 'Gemini is unavailable.')
    }
  }

  async function ensureLocalApi() {
    if (!window.novaDesktop?.ensureLocalApi) return
    setStartingLocalApi(true)
    try {
      const result = await window.novaDesktop.ensureLocalApi()
      setOllamaStatus(result.ready ? 'Local Nova API is ready; checking Ollama…' : result.message)
      setOnline(result.ready)
      setConnectionResult(result.message)
      if (result.ready) {
        await refreshOllamaModels()
        notify('Local Nova API is ready')
      } else notify(result.message)
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not start the local Nova API.'
      setOllamaStatus(message)
      setConnectionResult(message)
      notify(message)
    } finally { setStartingLocalApi(false) }
  }

  useEffect(() => {
    let active = true
    void getApiBaseUrl().then(url => testApiBaseUrl(url)).then(() => {
      if (active) {
        setOnline(true)
        setConnectionResult('Nova API is reachable.')
      }
    }).catch(error => {
      if (active) {
        setOnline(false)
        setConnectionResult(error instanceof Error ? error.message : 'Could not reach the Nova API.')
      }
    })
    void refreshProviderStatus()
    return () => { active = false }
  }, [])

  const refresh = async (keepConversationBackend = true, preferredRoute?: ChatRoute) => {
    const generation = providerGeneration.current
    let target: ChatRoute | null = preferredRoute || null
    const retainedRoute = target || (keepConversationBackend && conversationId !== null ? chatRoute : null)
    try {
      if (!target) {
        if (keepConversationBackend && conversationId !== null && !chatRoute) {
          throw new Error('The active conversation backend is unknown. Start a new conversation before sending another message.')
        }
        const previousBackend = keepConversationBackend && conversationId !== null ? chatRoute?.backend : undefined
        target = await resolveChatRoute(providerMode, ollamaModel, previousBackend)
      }
      if (generation !== providerGeneration.current) return
      setChatRoute(target)
      setAiOnline(true)
      if (target.message) setAiConnection(target.message)
      if (target.backend === 'local') setOllamaStatus(target.message || 'Connected.')
      else setGeminiStatus('Connected.')
      const history = await apiAtBaseUrl<Conversation[]>(target.baseUrl, '/api/conversations')
      if (generation !== providerGeneration.current) return
      setConversations(history)
    } catch (error) {
      if (generation === providerGeneration.current) {
        setConversations([])
        if (!retainedRoute) setChatRoute(null)
        setAiOnline(false)
        setAiConnection(error instanceof Error ? error.message : 'No AI provider is available.')
      }
    }
    try {
      const [ns, ds, tsRes, memRes] = await Promise.all([
        api<Note[]>('/api/notes'),
        api<any[]>('/api/documents'),
        api<PersonalTask[]>('/api/assistant/tasks').catch(() => [] as PersonalTask[]),
        api<UserMemoryItem[]>('/api/memories').catch(() => [] as UserMemoryItem[]),
      ])
      setNotes(ns)
      setDocuments(ds)
      setPersonalTasks(tsRes)
      setMemories(memRes)
      setOnline(true)
    } catch {
      setOnline(false)
    }
  }
  useEffect(() => { void refreshProviderStatus() }, [])
  useEffect(() => {
    setConversationId(null)
    setMessages([])
    setChatRoute(null)
    void refresh(false)
  }, [providerMode])
  // Global Ctrl+K shortcut → new conversation
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'k') { e.preventDefault(); newChat() }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [])
  const filteredNotes = useMemo(() => notes.filter(n => (n.title + ' ' + n.content).toLowerCase().includes(search.toLowerCase())), [notes, search])
  const notify = (text: string) => { setToast(text); window.setTimeout(() => setToast(''), 2400) }
  function changeProviderMode(value: string) {
    if (value !== 'local-only' && value !== 'cloud-only' && value !== 'automatic') return
    const next = value as ProviderMode
    if (next === providerMode) return
    providerGeneration.current += 1
    setProviderMode(next)
    setConversationId(null)
    setMessages([])
    setConversations([])
    setChatRoute(null)
    setActiveAI('')
    setAiOnline(null)
    setAiConnection('')
  }

  function openCodingAgent(prompt = '') {
    setPendingAgentPrompt(prompt.trim() ? buildCodingAgentTask(messages, prompt) : '')
    if (prompt.trim()) setInput('')
    setAgentTab('coder')
    setView('agents')
  }

  function askAssistantFromHub(prompt: string) {
    setView('chat')
    void sendMessage(prompt)
  }

  async function sendMessage(text = input) {
    const value = text.trim()
    if (!value || busy || checkingConnection) return
    if (isCodingIntent(value)) {
      setInput('')
      openCodingAgent(value)
      return
    }
    const generation = providerGeneration.current
    if (projectContext) {
      if (providerMode === 'cloud-only') {
        notify('Project context stays local. Switch to Local Only or remove project context to use Gemini.')
        return
      }
      if (conversationId !== null && chatRoute?.backend === 'cloud') {
        notify('This conversation belongs to Gemini. Start a new chat before sending local project context; no project data was sent.')
        return
      }
      if (!projectSelection || !window.novaDesktop?.retrieveProjectContext) {
        notify('Project context is available in the Nova desktop app.')
        return
      }
    }
    setInput(''); setBusy(true)
    setAiConnection('')
    setMessages(prev => [...prev, { role: 'user', content: value }, { role: 'assistant', content: '' }])
    try {
      const projectFiles = projectContext && window.novaDesktop
        ? await window.novaDesktop.retrieveProjectContext(projectSelection!.id, projectSelection!.files, value, projectContext.paths)
        : []
      if (generation !== providerGeneration.current) return
      const target = await resolveChatRoute(
        projectFiles.length ? 'local-only' : providerMode,
        ollamaModel,
        conversationId !== null ? chatRoute?.backend : undefined,
      )
      if (generation !== providerGeneration.current) return
      setChatRoute(target)
      setAiOnline(true)
      if (target.message) setAiConnection(target.message)
      await streamApi('/api/chat/stream', {
        message: value,
        conversation_id: conversationId,
        project_name: projectContext?.name,
        project_files: projectFiles.map(({ path, content }) => ({ path, content })),
        mode: target.mode,
        provider: target.provider,
        model: target.model,
      }, event => {
        if (generation !== providerGeneration.current) return
        if (event.type === 'conversation' && event.conversation_id !== undefined) setConversationId(event.conversation_id)
        if (event.type === 'meta') setActiveAI(`${event.provider}:${event.model}`)
        if (event.type === 'status' && event.details) setAiConnection(event.details)
        if (event.type === 'token') {
          setAiOnline(true)
          setAiConnection('')
          setMessages(prev => {
            const next = [...prev]
            const last = next[next.length - 1]
            if (last?.role === 'assistant') next[next.length - 1] = { ...last, content: last.content + (event.text || '') }
            return next
          })
        }
        if (event.type === 'reset') {
          setMessages(prev => {
            const next = [...prev]
            const last = next[next.length - 1]
            if (last?.role === 'assistant') next[next.length - 1] = { ...last, content: '' }
            return next
          })
        }
        if (event.type === 'fallback' && event.details) setAiConnection(`Fallback: ${event.details}`)
      }, target.baseUrl)
      if (generation === providerGeneration.current) await refresh(true, target)
    } catch (e) {
      if (generation !== providerGeneration.current) return
      if (e instanceof ApiError && e.status === 404 && e.message === 'Conversation not found' && conversationId !== null) {
        setConversationId(null)
        setChatRoute(null)
        setMessages([])
        setInput(value)
        await refresh(false)
        notify('This conversation is not available on this API. Your message was not saved; review and send it again.')
        return
      }
      setAiOnline(false)
      setAiConnection(e instanceof Error ? e.message : 'AI generation failed')
      setMessages(prev => {
        const next = [...prev]
        const last = next[next.length - 1]
        const errorText = `Nova couldn't generate a response.\n\n${e instanceof Error ? e.message : 'Unknown error'}`
        if (last?.role === 'assistant') next[next.length - 1] = { ...last, content: errorText }
        else next.push({ role: 'assistant', content: errorText })
        return next
      })
    } finally { setBusy(false) }
  }
  async function openConversation(id: number) {
    const generation = providerGeneration.current
    try {
      const target = chatRoute || await resolveChatRoute(providerMode, ollamaModel)
      if (generation !== providerGeneration.current) return
      const c = await apiAtBaseUrl<Conversation>(target.baseUrl, `/api/conversations/${id}`)
      if (generation !== providerGeneration.current) return
      setChatRoute(target)
      setConversationId(id)
      setMessages((c.messages || []).map(m => ({ role: m.role as Message['role'], content: m.content })))
      setView('chat')
    } catch (e) {
      if (e instanceof ApiError && e.status === 404 && e.message === 'Conversation not found') {
        if (conversationId === id) {
          setConversationId(null)
          setMessages([])
          setChatRoute(null)
        }
        await refresh(false)
        notify('That conversation is no longer available on this API.')
      } else {
        notify('Could not open conversation')
      }
    }
  }
  function newChat() { setConversationId(null); setChatRoute(null); setMessages([]); setInput(''); setView('chat') }
  async function deleteConversation(id: number) {
    try {
      const target = chatRoute || await resolveChatRoute(providerMode, ollamaModel)
      await apiAtBaseUrl(target.baseUrl, `/api/conversations/${id}`, { method: 'DELETE' })
      if (conversationId === id) { setConversationId(null); setChatRoute(null); setMessages([]) }
      await refresh()
      notify('Conversation deleted')
    } catch (e) {
      if (e instanceof ApiError && e.status === 404 && e.message === 'Conversation not found') {
        await refresh(false)
        notify('That conversation is no longer available on this API.')
      } else {
        notify('Could not delete conversation')
      }
    }
  }

  async function chooseProject() {
    if (!window.novaDesktop?.chooseProject) { notify('Project context is available in the desktop app'); return }
    try {
      const selection = await window.novaDesktop.chooseProject()
      if (!selection) return
      setProjectSelection(selection)
      setSelectedProjectPaths([])
      setProjectContext(null)
      setView('project')
    } catch (e) {
      notify(e instanceof Error ? e.message : 'Could not scan this project folder')
    }
  }

  function attachProject() {
    if (!selectedProjectPaths.length || !projectSelection) { notify('Select at least one project file'); return }
    setProjectContext({ name: projectSelection.name, paths: selectedProjectPaths })
    setView('chat')
    notify(`${selectedProjectPaths.length} project files ready for relevant retrieval`)
  }

  async function refreshProject() {
    if (!window.novaDesktop?.refreshProject) return
    if (!projectSelection) return
    try {
      const refreshed = await window.novaDesktop.refreshProject(projectSelection.id)
      setProjectSelection(refreshed)
      setSelectedProjectPaths(current=>current.filter(path=>refreshed.files.includes(path)))
    } catch (e) {
      notify(e instanceof Error?e.message:'Could not refresh the project tree')
    }
  }

  function toggleProjectPath(path: string) {
    setSelectedProjectPaths(current => current.includes(path)
      ? current.filter(item => item !== path)
      : current.length < 8 ? [...current, path] : current)
  }

  async function checkConnection() {
    setCheckingConnection(true)
    try {
      const candidate = await testApiBaseUrl(apiUrl)
      setApiUrl(candidate)
      setOnline(true)
      setConnectionResult(`Connected to Nova API at ${candidate}.`)
      notify('Nova API connection successful')
    } catch (e) {
      const message = e instanceof Error ? e.message : 'Could not reach this API URL'
      setOnline(false)
      setConnectionResult(message)
      notify(message)
    }
    finally { setCheckingConnection(false) }
  }

  async function saveConnection() {
    if (busy || botBusy || checkingAI) return
    setCheckingConnection(true)
    try {
      const previousUrl = await getApiBaseUrl()
      // Validate the candidate before replacing the currently working server URL.
      const savedUrl = await testApiBaseUrl(apiUrl)
      await persistApiBaseUrl(savedUrl)
      const apiChanged = previousUrl !== savedUrl
      setApiUrl(savedUrl)
      setOnline(true)
      setConnectionResult(`Connected to Nova API at ${savedUrl}.`)
      if (apiChanged) {
        providerGeneration.current += 1
        setConversationId(null)
        setChatRoute(null)
        setMessages([])
        setConversations([])
      }
      await refresh(!apiChanged)
      notify(apiChanged ? 'API URL saved. Start a new chat on this server.' : 'API URL saved')
    } catch (e) {
      const message = e instanceof Error ? e.message : 'Could not save API URL'
      setConnectionResult(message)
      notify(message)
    }
    finally { setCheckingConnection(false) }
  }

  async function testProviderConnection(provider: 'ollama' | 'gemini' | 'automatic') {
    setCheckingAI(true)
    try {
      const configuredBase = await getApiBaseUrl()
      const base = provider === 'ollama' || provider === 'automatic' ? LOCAL_API_BASE_URL : configuredBase
      const health = provider === 'automatic' ? null : await apiAtBaseUrl<{ available: boolean; message: string }>(base,
        `/api/ai/providers/${provider}/health${provider === 'ollama' && ollamaModel ? `?model=${encodeURIComponent(ollamaModel)}` : ''}`, {}, 30000)
      if (health && !health.available) throw new Error(health.message || `${provider} is unavailable.`)
      const generation = window.novaDesktop?.testProviderGeneration
        ? await window.novaDesktop.testProviderGeneration(provider, provider === 'ollama' ? ollamaModel : undefined, base,
          provider === 'ollama' ? 'local-only' : provider === 'automatic' ? 'automatic' : 'cloud-only')
        : await apiAtBaseUrl<{ provider: 'ollama' | 'gemini'; model: string; reply: string }>(base, '/api/ai/generation-test', {
          method: 'POST', body: JSON.stringify({
            message: 'Reply with exactly: Nova connection test passed.', mode: 'cloud-only', provider: 'gemini',
          }),
        }, 180000)
      if (provider === 'ollama') setOllamaStatus(health?.message || 'Connected.')
      else if (provider === 'gemini') setGeminiStatus(health?.message || 'Connected.')
      const usedProvider = generation.provider
      const generatedText = 'text' in generation ? generation.text : generation.reply
      setAiConnection(`${usedProvider === 'ollama' ? 'Ollama' : 'Gemini'} generation passed (${generation.model}): ${generatedText}`)
      notify(`${usedProvider === 'ollama' ? 'Ollama' : 'Gemini'} generation successful`)
    } catch (e) {
      const message = e instanceof Error ? e.message : 'AI connection failed'
      setAiConnection(`${provider === 'ollama' ? 'Ollama' : 'Gemini'}: ${message}`)
      if (provider === 'ollama') setOllamaStatus(message)
      else setGeminiStatus(message)
      notify(message)
    } finally { setCheckingAI(false) }
  }

  async function refreshOllamaModels() {
    try {
      const discovery = window.novaDesktop?.discoverOllamaModels
        ? await window.novaDesktop.discoverOllamaModels()
        : await discoverOllamaModels(LOCAL_API_BASE_URL)
      setOllamaModels(discovery.models)
      setOllamaStatus(discovery.message)
      if (discovery.config) setOllamaConfig(discovery.config)
      const chatModels = discovery.models.filter(m => !m.is_embedding)
      setOllamaModel(current => current && chatModels.some(model => model.name === current)
        ? current
        : discovery.configured_model && chatModels.some(model => model.name === discovery.configured_model)
          ? discovery.configured_model
          : chatModels.find(m => m.coding_capable)?.name || chatModels[0]?.name || discovery.models[0]?.name || '')
    } catch (error) {
      setOllamaModels([])
      setOllamaStatus(error instanceof Error ? error.message : 'Local Ollama is unavailable.')
    }
  }

  async function startLocalOllama() {
    if (!window.novaDesktop?.startOllama) return
    setStartingOllama(true)
    try {
      const result = await window.novaDesktop.startOllama()
      setOllamaStatus(result.message)
      notify(result.message)
      if (result.ready) await refreshOllamaModels()
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not start local Ollama.'
      setOllamaStatus(message)
      notify(message)
    } finally { setStartingOllama(false) }
  }

  async function pullLocalOllamaModel(tag = pullModelTag) {
    const clean = tag.trim()
    if (!clean || pullingModel) return
    setPullingModel(true)
    setPullProgress(`Starting pull for ${clean}…`)
    try {
      await streamApi('/api/ai/ollama/pull', { model: clean }, event => {
        if (event.type === 'progress') {
          const pct = typeof (event as any).percent === 'number' ? ` (${(event as any).percent}%)` : ''
          setPullProgress(`${(event as any).status || 'pulling'}${pct}`)
        } else if (event.type === 'error') {
          throw new Error(event.details || 'Pull failed')
        } else if (event.type === 'done') {
          setPullProgress(`Installed ${clean}`)
        }
      }, LOCAL_API_BASE_URL)
      await refreshOllamaModels()
      if (!clean.includes('embed')) setOllamaModel(clean)
      notify(`Ollama model ${clean} is ready`)
    } catch (error) {
      const msg = error instanceof Error ? error.message : 'Failed to pull Ollama model.'
      setPullProgress(msg)
      notify(msg)
    } finally { setPullingModel(false) }
  }

  async function saveOllamaTuning() {
    if (!ollamaConfig || savingOllamaConfig) return
    setSavingOllamaConfig(true)
    try {
      const updated = await updateOllamaConfig({
        base_url: ollamaConfig.base_url,
        num_ctx: ollamaConfig.num_ctx,
        num_predict: ollamaConfig.num_predict,
        keep_alive: ollamaConfig.keep_alive,
        coding_temperature: ollamaConfig.coding_temperature,
        model: ollamaModel || ollamaConfig.model,
      }, LOCAL_API_BASE_URL)
      setOllamaConfig(updated)
      notify('Local Ollama settings saved')
      await refreshOllamaModels()
    } catch (error) {
      notify(error instanceof Error ? error.message : 'Could not save Ollama settings')
    } finally { setSavingOllamaConfig(false) }
  }

  async function copyReply(text: string) {
    try {
      await navigator.clipboard.writeText(text)
      notify('Reply copied')
    } catch { notify('Could not copy reply') }
  }

  async function saveReplyAsNote(text: string) {
    const content = text.trim()
    if (!content) return
    const firstLine = content.split(/\r?\n/, 1)[0].trim()
    const title = (firstLine || 'Nova response').slice(0, 80)
    try {
      await api('/api/notes', { method: 'POST', body: JSON.stringify({ title, content }) })
      await refresh()
      notify('Reply saved to Notes')
    } catch { notify('Could not save reply — check API connection') }
  }

  async function saveNote() {
    if (!noteTitle.trim()) { notify('Add a title first'); return }
    try {
      const payload = JSON.stringify({ title: noteTitle.trim(), content: noteContent })
      if (editingNote) await api(`/api/notes/${editingNote}`, { method: 'PUT', body: payload })
      else await api('/api/notes', { method: 'POST', body: payload })
      setNoteTitle(''); setNoteContent(''); setEditingNote(null); await refresh(); notify('Note saved')
    } catch { notify('Could not save note — check backend') }
  }
  function editNote(n: Note) { setEditingNote(n.id); setNoteTitle(n.title); setNoteContent(n.content) }
  async function deleteNote(id: number) {
    try { await api(`/api/notes/${id}`, { method: 'DELETE' }); await refresh(); if (editingNote === id) { setEditingNote(null); setNoteTitle(''); setNoteContent('') } notify('Note deleted') } catch { notify('Delete failed') }
  }
  async function importDocument(file?: File) {
    if (!file) return
    if (!/\.(txt|pdf|docx)$/i.test(file.name)) { notify('Choose a PDF, DOCX, or TXT file'); return }
    try {
      const data = new FormData()
      data.append('file', file)
      const result = await api<{ indexed:boolean; index_message?:string }>('/api/documents/upload', { method: 'POST', body: data })
      setDocName(file.name)
      setDocContent(file.name.toLowerCase().endsWith('.txt') ? await file.text() : '')
      await refresh()
      notify(result.indexed ? 'Document imported and indexed locally' : `Document saved but not indexed: ${result.index_message || 'Ollama embeddings are unavailable'}`)
    } catch (e) { notify(e instanceof Error ? e.message : 'Document import failed') }
  }
  async function savePastedDocument() {
    if (!docName.trim() || !docContent.trim()) { notify('Enter a filename and some text'); return }
    try {
      const result = await api<{ indexed:boolean; index_message?:string }>('/api/documents', { method: 'POST', body: JSON.stringify({ filename: docName, content: docContent }) })
      await refresh(); setDocName(''); setDocContent('')
      notify(result.indexed ? 'Document saved and indexed locally' : `Document saved but not indexed: ${result.index_message || 'Ollama embeddings are unavailable'}`)
    } catch (e) { notify(e instanceof Error ? e.message : 'Could not save document') }
  }
  async function runBot() {
    const bot = bots.find(item => item.id === selectedBot)
    if (!bot || !botTask.trim() || botBusy) return
    setBotBusy(true); setBotResult(''); setWriterSources([]); setAiConnection('')
    try {
      const target = await resolveChatRoute(providerMode, ollamaModel)
      setChatRoute(target)
      setAiOnline(true)
      if (target.message) setAiConnection(target.message)
      if (bot.id === 'writer' && writerAction === 'document-qa' && target.backend === 'local') {
        throw new Error('Local document Q&A uses the local API database. Import the documents there first, or choose Cloud Only.')
      }
      if (bot.id === 'writer') {
        await streamApi('/api/writer/stream', {
          action: writerAction,
          text: botTask.trim(),
          tone: writerTone,
          document_ids: writerDocumentIds,
          mode: target.mode,
          provider: target.provider,
          model: target.model,
        }, event => {
          if (event.type === 'meta') setActiveAI(`${event.provider}:${event.model}`)
          if (event.type === 'token') { setAiOnline(true); setBotResult(result => result + (event.text || '')) }
          if (event.type === 'reset') setBotResult('')
          if (event.type === 'fallback' && event.details) setAiConnection(`Fallback: ${event.details}`)
          if (event.type === 'sources') setWriterSources(event.sources || [])
        }, target.baseUrl)
      } else {
        const prompt = `Act as ${bot.role}. ${bot.description}\n\nComplete this task for the user. Be practical and clear. Do not claim to have taken external actions or accessed information you were not given.\n\nTask:\n${botTask.trim()}`
        await streamApi('/api/chat/stream', {
          message: prompt,
          conversation_id: null,
          mode: target.mode,
          provider: target.provider,
          model: target.model,
        }, event => {
          if (event.type === 'meta') setActiveAI(`${event.provider}:${event.model}`)
          if (event.type === 'token') { setAiOnline(true); setBotResult(result => result + (event.text || '')) }
          if (event.type === 'reset') setBotResult('')
          if (event.type === 'fallback' && event.details) setAiConnection(`Fallback: ${event.details}`)
        }, target.baseUrl)
      }
      await refresh()
    } catch (e) {
      setAiOnline(false)
      setAiConnection(e instanceof Error ? e.message : 'AI generation failed')
      setBotResult(`Nova couldn't generate a response.\n\n${e instanceof Error ? e.message : 'Unknown error'}`)
    }
    finally { setBotBusy(false) }
  }
  function createBot() {
    if (!botName.trim() || !botRole.trim()) { notify('Add a name and role for your bot'); return }
    const bot: AutoBot = { id: `custom-${Date.now()}`, name: botName.trim(), role: botRole.trim(), description: botDescription.trim() || 'Help the user with their task.', color: 'violet' }
    saveBots([...bots, bot]); setSelectedBot(bot.id); setBotName(''); setBotRole(''); setBotDescription(''); notify('Autobot created')
  }

  return <div className="app-shell">
    <aside className="sidebar">
      <div className="brand"><div className="brand-mark"><Sparkles size={21}/></div><div><div className="brand-name">NOVA AI<span>•</span></div><div className="brand-caption">PERSONAL ASSISTANT &amp; CODING AGENT</div></div></div>
      <button className="new-chat" onClick={newChat}><Plus size={17}/> New conversation <span>Ctrl K</span></button>
      <div className="nav-label">WORKSPACE</div>
      <button className={`nav-item ${view==='agents'&&agentTab==='coder'?'active':''}`} onClick={()=>{setView('agents');setAgentTab('coder')}}><Code2 size={17}/> Coding Agent</button>
      <button className={`nav-item ${view==='chat'?'active':''}`} onClick={()=>setView('chat')}><MessageSquare size={17}/> AI Assistant</button>
      <button className={`nav-item ${view==='assistant-hub'?'active':''}`} onClick={()=>setView('assistant-hub')}><CheckSquare size={17}/> Tasks &amp; Memory <span className="nav-count">{personalTasks.filter(t=>t.status==='open').length}</span></button>
      <button className={`nav-item ${view==='project'?'active':''}`} onClick={()=>setView('project')}><FolderOpen size={17}/> Project Explorer</button>
      <button className={`nav-item ${view==='agents'&&agentTab==='command'?'active':''}`} onClick={()=>{setView('agents');setAgentTab('command')}}><Users size={17}/> Agent Command Center</button>
      <button className={`nav-item ${view==='notes'?'active':''}`} onClick={()=>setView('notes')}><FileText size={17}/> Notes <span className="nav-count">{notes.length}</span></button>
      <button className={`nav-item ${view==='documents'?'active':''}`} onClick={()=>setView('documents')}><FolderOpen size={17}/> Knowledge files <span className="nav-count">{documents.length}</span></button>
      <button className={`nav-item ${view==='autobots'?'active':''}`} onClick={()=>setView('autobots')}><Bot size={17}/> AI Autobots <span className="nav-count">{bots.length}</span></button>
      <div className="history-head"><span>RECENT CONVERSATIONS</span><Search size={13}/></div>
      <div className="history-list">
        {conversations.map(c=><div key={c.id} className={`history-item ${conversationId===c.id?'selected':''}`}><button className="history-item-btn" onClick={()=>openConversation(c.id)}><span className="history-dot"/><span>{c.title}</span></button><button className="history-del" title="Delete conversation" onClick={e=>{e.stopPropagation();void deleteConversation(c.id)}}><Trash2 size={12}/></button></div>)}
        {!conversations.length && <div className="empty-history">Your conversations will appear here.</div>}
      </div>
      <div className="sidebar-bottom">
        <div className="privacy-card"><div className="privacy-icon"><Zap size={16}/></div><div><strong>Provider-aware history</strong><p>Each provider keeps its own conversation history.</p></div></div>
        <button className="profile-row" onClick={()=>setShowSettings(true)}><div className="avatar">N</div><div className="profile-text"><strong>Nova Workspace</strong><small>Personal edition</small></div><Settings2 size={17}/></button>
      </div>
    </aside>
    <main className="main-area">
      <header className="topbar">
        <div className="breadcrumbs"><span>Workspace</span><span className="crumb-slash">/</span><strong>{view==='chat'?'AI Assistant':view==='assistant-hub'?'Tasks & Memory':view==='project'?'Project Explorer':view==='agents'?(agentTab==='coder'?'Coding Agent':'Agent Command Center'):view==='notes'?'Notes':view==='documents'?'Knowledge files':'AI Autobots'}</strong></div>
        <div className="top-actions"><div className={`connection ${online?'connected':''}`}>{online?<Wifi size={14}/>:<WifiOff size={14}/>} {online?'API connected':'API disconnected'}</div><label className="flex items-center gap-2 rounded-lg border border-slate-700 px-2 py-1 text-xs text-slate-300"><span>Mode</span><select aria-label="Workspace mode" className="bg-transparent text-slate-100 outline-none" value={view==='agents'&&agentTab==='coder'?'coding-agent':'normal-chat'} onChange={event=>event.target.value==='coding-agent'?openCodingAgent(input):setView('chat')}><option value="normal-chat">Normal Chat</option><option value="coding-agent">Coding Agent</option></select></label>{view==='chat'&&<><button className="subtle-button" onClick={()=>openCodingAgent(input)} title="Switch to the local coding agent"><Code2 size={14}/> Switch to Coding Agent</button><button className="subtle-button" onClick={()=>{setAgentTab('command');setView('agents')}} title="Open the Agent Command Center"><Users size={14}/> Agent Center</button></>}<label className="flex items-center gap-2 rounded-lg border border-slate-700 px-2 py-1 text-xs text-slate-300"><span>Provider</span><select aria-label="AI provider mode" className="bg-transparent text-slate-100 outline-none" value={providerMode} disabled={busy||botBusy} onChange={event=>changeProviderMode(event.target.value)}><option value="local-only">Local Only</option><option value="cloud-only">Cloud Only</option><option value="automatic">Automatic</option></select></label><div className="ai-runtime-pill" title={activeAI || 'No AI response yet'}><span className={aiOnline===false?'offline-dot':providerMode==='local-only'?'local-dot':'cloud-dot'}/>{aiOnline===false?'AI offline':activeAI || (providerMode==='local-only'?'Local Only':providerMode==='cloud-only'?'Cloud Only':'Automatic')}</div><button className="icon-button" title="Settings" onClick={()=>setShowSettings(true)}><Settings2 size={17}/></button></div>
      </header>
      {view==='chat' && <section className="chat-view">
        {messages.length===0 ? <div className="welcome">
          <div className="orb-wrap"><div className="orb"><div className="orb-core"/><div className="orb-ring ring-one"/><div className="orb-ring ring-two"/></div><div className="orb-spark spark-a">✦</div><div className="orb-spark spark-b">✧</div></div>
          <div className="eyebrow"><span/> YOUR PRIVATE AI WORKSPACE</div><h1>Think beyond<br/><span>the ordinary.</span></h1>
          <p className="welcome-copy">A calm space to explore ideas, build knowledge, and turn your next thought into meaningful progress.</p>
          <div className="prompt-grid">{starterPrompts.map(p=><button key={p.title} className="prompt-card" onClick={()=>void sendMessage(p.text)}><div className="prompt-icon">{p.icon}</div><strong>{p.title}</strong><span>{p.text}</span><ArrowUp size={15} className="prompt-arrow"/></button>)}</div>
        </div> : <div className="message-feed">
          <div className="feed-heading"><div><div className="eyebrow"><span/> NOVA SESSION</div><h2>Your thinking space</h2></div><button className="subtle-button" onClick={newChat}><Plus size={15}/> New chat</button></div>
          {busy && aiConnection && <div className="provider-status-message" role="status">{aiConnection}</div>}
          {messages.map((m,i)=><div className={`message-row ${m.role}`} key={i}><div className="message-avatar">{m.role==='assistant'?<Sparkles size={16}/>:<span>Y</span>}</div><div className="message-body"><div className="message-author">{m.role==='assistant'?'Nova':'You'}</div><div className="message-content">{m.role==='assistant' ? <MarkdownMessage text={m.content}/> : m.content}</div>{m.role==='assistant'&&<div className="message-actions"><button className="subtle-button" onClick={()=>void copyReply(m.content)}><Copy size={13}/> Copy</button><button className="subtle-button" onClick={()=>void saveReplyAsNote(m.content)}><Save size={13}/> Save to Notes</button></div>}</div></div>)}
          {busy && <div className="message-row assistant"><div className="message-avatar"><Sparkles size={16}/></div><div className="typing"><i/><i/><i/> Streaming response from {activeAI || 'selected provider'}</div></div>}
          <div className="feed-bottom"/>
        </div>}
        <div className="composer-wrap">{projectContext&&<div className="project-context-chip"><FolderOpen size={14}/><span><strong>{projectContext.name}</strong> · {projectContext.paths.length} files selected · relevant retrieval</span><button title="Remove project context" onClick={()=>setProjectContext(null)}><X size={14}/></button></div>}<div className="composer"><button className="composer-plus" title="Import a document" onClick={()=>document.getElementById('chat-file')?.click()}><Plus size={18}/></button><button className="composer-plus" title="Choose local project" onClick={()=>void chooseProject()}><FolderOpen size={17}/></button><input id="chat-input" value={input} onChange={e=>setInput(e.target.value)} onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();void sendMessage()}}} placeholder="Ask Nova anything..." /><input id="chat-file" type="file" accept=".txt,.pdf,.docx" hidden onChange={e=>void importDocument(e.target.files?.[0])}/><span className="composer-mode" title={activeAI || providerMode}><span className={providerMode==='local-only'?'local-dot':'cloud-dot'}/>{providerMode==='local-only'?'Local Only':providerMode==='cloud-only'?'Cloud Only':'Automatic'}<ChevronDown size={13}/></span><button className="send-button" disabled={!input.trim()||busy} onClick={()=>void sendMessage()}><Send size={16}/></button></div><div className="composer-foot"><span><span className="tiny-lock">◇</span> {projectContext?'Project context stays local':providerMode==='local-only'?'Local-only mode blocks all cloud AI requests':providerMode==='automatic'&&!isNovaDesktopApp()?'Automatic mode uses Gemini in web browsers; use Nova Desktop for local Ollama.':'Cloud mode sends prompts to the configured Gemini service.'}</span><span>Enter to send <kbd>↵</kbd></span></div></div>
      </section>}
      {view==='assistant-hub' && (
        <PersonalAssistantHub
          tasks={personalTasks}
          memories={memories}
          onRefresh={() => refresh()}
          onNotify={notify}
          onAskAssistant={askAssistantFromHub}
        />
      )}
      {view==='project'&&<ProjectWorkspace project={projectSelection} selectedPaths={selectedProjectPaths} onChooseProject={()=>void chooseProject()} onAttachToChat={attachProject} onRefresh={refreshProject} onTogglePath={toggleProjectPath} onSendToCodingAgent={(prompt)=>{setPendingAgentPrompt(prompt);setView('agents');setAgentTab('coder')}}/>}
      {view==='agents' && (
        <section className="content-view agent-view-container">
          <div className="agent-subnav">
            <button
              className={`subnav-btn ${agentTab === 'coder' ? 'subnav-active' : ''}`}
              onClick={() => setAgentTab('coder')}
            >
              <Zap size={14} /> Autonomous Coding Agent
            </button>
            <button
              className={`subnav-btn ${agentTab === 'command' ? 'subnav-active' : ''}`}
              onClick={() => setAgentTab('command')}
            >
              <Users size={14} /> Multi-Agent Command Center
            </button>
          </div>
          {agentTab === 'coder' && (
            <CodingAgentPanel
              apiBase={LOCAL_API_BASE_URL}
              project={projectSelection}
              providerMode={providerMode}
              ollamaModel={ollamaModel}
              ollamaModels={ollamaModels}
              ollamaStatus={ollamaStatus}
              onSelectOllamaModel={setOllamaModel}
              onRefreshOllama={refreshOllamaModels}
              onStartOllama={window.novaDesktop?.startOllama ? startLocalOllama : undefined}
              onChooseProject={() => void chooseProject()}
              onRefreshProject={refreshProject}
              initialTask={pendingAgentPrompt}
              onClearInitialTask={clearPendingAgentPrompt}
            />
          )}
          {agentTab === 'command' && (
            <AgentCommandCenter
              project={projectSelection}
              selectedPaths={selectedProjectPaths}
              onChooseProject={() => void chooseProject()}
              onOpenProject={() => setView('project')}
              onRefreshProject={refreshProject}
            />
          )}
        </section>
      )}
      {view==='notes' && <section className="content-view"><div className="page-intro"><div className="eyebrow"><span/> YOUR KNOWLEDGE BASE</div><h1>Notes that move<br/><span>ideas forward.</span></h1><p>Capture the small things that become big breakthroughs.</p></div><div className="notes-layout"><div className="note-editor panel"><div className="panel-title"><FileText size={17}/><strong>{editingNote?'Edit note':'Create a note'}</strong></div><input value={noteTitle} onChange={e=>setNoteTitle(e.target.value)} placeholder="A title for this thought..." maxLength={200}/><textarea value={noteContent} onChange={e=>setNoteContent(e.target.value)} placeholder="Write your notes here..." rows={9}/><div className="editor-actions"><button className="subtle-button" onClick={()=>{setEditingNote(null);setNoteTitle('');setNoteContent('')}}>Clear</button><button className="primary-button" onClick={()=>void saveNote()}><Check size={15}/> Save note</button></div></div><div className="notes-list"><div className="list-toolbar"><div><strong>Saved notes</strong><span>{notes.length} total</span></div><div className="search-box"><Search size={14}/><input value={search} onChange={e=>setSearch(e.target.value)} placeholder="Search notes"/></div></div>{filteredNotes.map(n=><article className="note-card" key={n.id}><div className="note-card-top"><span className="note-symbol">✳</span><div className="note-controls"><button title="Edit" onClick={()=>editNote(n)}><Settings2 size={14}/></button><button title="Delete" onClick={()=>void deleteNote(n.id)}><Trash2 size={14}/></button></div></div><h3>{n.title}</h3><p>{n.content||'No content yet.'}</p><small>Updated {new Date(n.updated_at).toLocaleDateString()}</small></article>)}{!filteredNotes.length&&<div className="empty-panel">No notes yet. Create your first one.</div>}</div></div></section>}
      {view==='documents' && <section className="content-view"><div className="page-intro"><div className="eyebrow"><span/> LOCAL KNOWLEDGE</div><h1>Your files.<br/><span>Your knowledge.</span></h1><p>Import PDF, DOCX, and TXT files for private, cited answers in Writer.</p></div><div className="document-layout"><div className="panel import-panel"><div className="panel-title"><FolderOpen size={17}/><strong>Import a document</strong></div><label className="drop-zone"><input type="file" accept=".txt,.pdf,.docx" onChange={e=>void importDocument(e.target.files?.[0])}/><div className="upload-icon"><Plus size={22}/></div><strong>Choose a PDF, DOCX, or TXT file</strong><span>Up to 10 MB · embeddings stay on local Ollama</span></label><div className="or-divider"><span>OR PASTE TEXT</span></div><input value={docName} onChange={e=>setDocName(e.target.value)} placeholder="Filename, e.g. project-notes.txt"/><textarea value={docContent} onChange={e=>setDocContent(e.target.value)} rows={7} placeholder="Paste document content here..."/><button className="primary-button full-button" onClick={()=>void savePastedDocument()}>Save to knowledge files <ArrowUp size={15}/></button></div><div className="document-list"><div className="list-toolbar"><div><strong>Imported files</strong><span>{documents.length} files</span></div></div>{documents.map(d=><article className="document-card" key={d.id}><div className="doc-icon"><FileText size={18}/></div><div><strong>{d.filename}</strong><span>{d.content?.length||0} characters · {d.indexed?'semantic index ready':'saved; waiting for Ollama embeddings'}</span></div>{d.indexed?<Check size={16} className="doc-check"/>:<Activity size={16} className="doc-check"/>}</article>)}{!documents.length&&<div className="empty-panel">Imported files will appear here.</div>}<div className="info-banner"><Activity size={17}/><div><strong>Private retrieval</strong><p>Text and Ollama embeddings stay in Nova’s SQLite database. Cloud AI only receives retrieved excerpts when you explicitly choose a cloud mode.</p></div></div></div></div></section>}
      {view==='autobots' && <section className="content-view autobots-view"><div className="page-intro"><div className="eyebrow"><span/> YOUR PERSONAL AI TEAM</div><h1>Meet your<br/><span>AI Autobots.</span></h1><p>Choose a specialist, give it a task, and get a focused result from your Nova assistant.</p></div><div className="bot-layout"><div className="bot-roster"><div className="list-toolbar"><div><strong>Your Autobots</strong><span>{bots.length} agents</span></div></div><div className="bot-cards">{bots.map(bot=><button key={bot.id} className={`bot-card ${selectedBot===bot.id?'chosen':''}`} onClick={()=>setSelectedBot(bot.id)}><div className={`bot-avatar ${bot.color}`}><Bot size={19}/></div><div className="bot-card-copy"><strong>{bot.name}</strong><span>{bot.role}</span><p>{bot.description}</p></div><span className="bot-select-mark">{selectedBot===bot.id?<Check size={14}/>:<ArrowUp size={14}/>}</span></button>)}</div><div className="panel bot-create"><div className="panel-title"><WandSparkles size={17}/><strong>Create an Autobot</strong></div><input value={botName} onChange={e=>setBotName(e.target.value)} placeholder="Bot name, e.g. Study coach" maxLength={50}/><input value={botRole} onChange={e=>setBotRole(e.target.value)} placeholder="What role should it play?" maxLength={100}/><textarea value={botDescription} onChange={e=>setBotDescription(e.target.value)} rows={3} placeholder="Describe how it should help..." maxLength={400}/><button className="primary-button full-button" onClick={createBot}><Plus size={14}/> Create bot</button></div></div><div className="bot-workspace"><div className="panel bot-runner"><div className="panel-title"><Play size={16}/><strong>Give your Autobot a task</strong></div><div className="active-bot-line"><div className={`bot-avatar small ${bots.find(b=>b.id===selectedBot)?.color||'cyan'}`}><Bot size={15}/></div><div><strong>{bots.find(b=>b.id===selectedBot)?.name}</strong><span>{bots.find(b=>b.id===selectedBot)?.role}</span></div></div>{selectedBot==='writer'&&<div className="writer-options"><label>Writing action<select value={writerAction} onChange={e=>setWriterAction(e.target.value as typeof writerAction)}><option value="generate">Generate content</option><option value="rewrite">Rewrite / improve</option><option value="grammar">Correct grammar</option><option value="summarize">Summarize</option><option value="expand">Expand content</option><option value="tone">Change tone</option><option value="document-qa">Ask about documents</option></select></label>{writerAction==='tone'&&<label>Tone<input value={writerTone} onChange={e=>setWriterTone(e.target.value)} maxLength={80}/></label>}{writerAction==='document-qa'&&<label>Documents (leave empty for all)<select multiple value={writerDocumentIds.map(String)} onChange={e=>setWriterDocumentIds(Array.from(e.target.selectedOptions,option=>Number(option.value)))}>{documents.map(document=><option key={document.id} value={document.id}>{document.filename}</option>)}</select></label>}</div>}<textarea value={botTask} onChange={e=>setBotTask(e.target.value)} rows={6} placeholder={selectedBot==='writer'&&writerAction==='document-qa'?'Ask a question about your imported documents...':selectedBot==='writer'&&writerAction==='generate'?'Describe what you want to write...':'Describe what you want this bot to do...'} onKeyDown={e=>{if((e.ctrlKey||e.metaKey)&&e.key==='Enter')void runBot()}}/><button className="primary-button full-button" disabled={!botTask.trim()||botBusy} onClick={()=>void runBot()}>{botBusy?<><Activity size={15}/> Streaming…</>:<><Play size={14}/> Run Autobot</>}</button><p className="bot-runner-hint">Runs through your connected Nova API · Ctrl + Enter to run</p></div>{aiConnection&&<div className="bot-note"><Activity size={15}/><span>{aiConnection}</span></div>}{botResult&&<div className="panel bot-result"><div className="result-heading"><div><div className="eyebrow"><span/> TASK RESULT</div><h3>{bots.find(b=>b.id===selectedBot)?.name} responded</h3></div><button className="subtle-button" onClick={()=>void copyReply(botResult)}><Copy size={13}/> Copy</button></div><div className="message-content"><MarkdownMessage text={botResult}/></div>{writerSources.length>0&&<div className="writer-source-list"><strong>Sources</strong>{writerSources.map(source=><span key={`${source.filename}:${source.chunk}`}><FileText size={13}/>{source.filename} · chunk {source.chunk}</span>)}</div>}</div>}<div className="bot-note"><Zap size={15}/><span>Autobots generate answers on request. They don’t run in the background or take external actions.</span></div></div></div></section>}
      <footer className="statusbar"><div><span className="status-dot"/>{online?'API connected':'Waiting for API'} <span className="status-divider">·</span>{aiOnline===false?'AI offline':providerMode==='local-only'?'Local-only':providerMode==='cloud-only'?'Cloud-only':'Automatic routing'}<span className="status-divider">·</span> Nova AI 1.5.1</div><div title={apiUrl}><span>{apiUrl.replace(/^https?:\/\//, '').replace(/\/$/, '')}</span><span className="status-divider">·</span><Globe2 size={13}/> Web + Desktop</div></footer>
    </main>
    {toast && <div className="toast"><Check size={15}/>{toast}</div>}
    {showSettings && <div className="modal-backdrop" onClick={()=>setShowSettings(false)}>
      <div className="settings-modal" onClick={event=>event.stopPropagation()}>
        <div className="modal-heading">
          <div><div className="eyebrow"><span/> PREFERENCES</div><h2>Settings</h2></div>
          <button className="icon-button" onClick={()=>setShowSettings(false)}><X size={17}/></button>
        </div>
        <div className="setting-row connection-setting">
          <div className="setting-icon"><Wifi size={17}/></div>
          <div className="connection-fields">
            <strong>Nova API server</strong>
            <p>Connect to the Nova API that stores your chats, notes, and documents.</p>
            <input aria-label="Nova API server URL" type="url" value={apiUrl} onChange={event=>setApiUrl(event.target.value)} onKeyDown={event=>{if(event.key==='Enter')void checkConnection()}} placeholder="https://your-nova-api.example.com" />
            {connectionResult&&<p className={online?'connection-result good':'connection-result error'} role="status">{connectionResult}</p>}
          </div>
          <span className={`mini-status ${online?'good':''}`}>{online?'Connected':'Offline'}</span>
        </div>
        <div className="connection-actions">
          <button className="subtle-button" disabled={checkingConnection} onClick={()=>void checkConnection()}>{checkingConnection?'Checking…':'Test connection'}</button>
          <button className="primary-button" disabled={checkingConnection||checkingAI||busy||botBusy} onClick={()=>void saveConnection()}>{checkingConnection?'Saving…':'Save server'}</button>
          {isNovaDesktopApp()&&<button className="subtle-button" disabled={startingLocalApi} onClick={()=>void ensureLocalApi()}>{startingLocalApi?'Starting…':'Start local API'}</button>}
        </div>
        <div className="setting-row">
          <div className="setting-icon"><Bot size={17}/></div>
          <div><strong>AI provider</strong><p>Choose Local Only, Cloud Only, or Automatic. Gemini credentials stay on the Nova API server.</p></div>
        </div>
        <div className="ai-settings-grid">
          <label>Provider mode
            <select className="w-full rounded-md border border-slate-600 bg-slate-900 px-3 py-2 text-slate-100" value={providerMode} disabled={busy||botBusy} onChange={event=>changeProviderMode(event.target.value)}>
              <option value="local-only">Local Only · Ollama</option>
              <option value="cloud-only">Cloud Only · Gemini</option>
              <option value="automatic">Automatic · prefer Ollama, then Gemini</option>
            </select>
          </label>
          <label>Local Ollama model
            <select className="w-full rounded-md border border-slate-600 bg-slate-900 px-3 py-2 text-slate-100" value={ollamaModel} onChange={event=>setOllamaModel(event.target.value)} disabled={!ollamaModels.length}>
            {!ollamaModels.length && <option value="">No local models discovered</option>}
              {ollamaModels.map(model=><option key={model.name} value={model.name}>{model.name}{model.coding_capable ? ' · coder' : ''}{model.running ? ' · running' : ''}{model.parameter_size ? ` (${model.parameter_size})` : ''}</option>)}
            </select>
          </label>
          <div className="ai-test-row">
            {isNovaDesktopApp()&&window.novaDesktop?.startOllama&&<button className="primary-button" disabled={startingOllama} onClick={()=>void startLocalOllama()}>{startingOllama?'Starting Ollama…':'Start local Ollama'}</button>}
            <button className="subtle-button" disabled={checkingAI} onClick={()=>void testProviderConnection('ollama')}>{checkingAI?'Testing…':'Test Ollama'}</button>
            <button className="subtle-button" disabled={checkingAI} onClick={()=>void testProviderConnection('gemini')}>{checkingAI?'Testing…':'Test Gemini'}</button>
            <button className="subtle-button" disabled={checkingAI} onClick={()=>void testProviderConnection('automatic')}>{checkingAI?'Testing…':'Test Automatic'}</button>
            <button className="subtle-button" onClick={()=>void refreshOllamaModels()}>Discover local models</button>
            <button className="subtle-button" onClick={()=>void refreshProviderStatus()}>Refresh status</button>
            <span className={aiConnection?'ai-test-message':''}>{aiConnection || 'No provider test has run.'}</span>
          </div>
          {isNovaDesktopApp()&&<div className="ai-test-row" style={{flexWrap:'wrap',gap:'8px',alignItems:'center'}}>
            <input aria-label="Pull Ollama model" type="text" value={pullModelTag} onChange={e=>setPullModelTag(e.target.value)} placeholder="qwen2.5-coder:7b" style={{flex:'1 1 180px',padding:'6px 10px',borderRadius:'8px',border:'1px solid var(--border-subtle)',background:'var(--bg-elevated)',color:'var(--fg-primary)'}} />
            <button className="subtle-button" disabled={pullingModel||!pullModelTag.trim()} onClick={()=>void pullLocalOllamaModel()}>{pullingModel?'Pulling…':'Pull model'}</button>
            <button className="subtle-button" disabled={pullingModel} onClick={()=>void pullLocalOllamaModel('qwen2.5-coder:7b')}>Pull qwen2.5-coder:7b</button>
            <button className="subtle-button" disabled={pullingModel} onClick={()=>void pullLocalOllamaModel('nomic-embed-text')}>Pull nomic-embed-text</button>
            {pullProgress&&<span className="ai-test-message" role="status">{pullProgress}</span>}
          </div>}
          {isNovaDesktopApp()&&ollamaConfig&&<div className="provider-status-grid" style={{gap:'10px'}}>
            <label style={{display:'flex',flexDirection:'column',gap:'4px',fontSize:'12px'}}>
              <span>Ollama URL (loopback)</span>
              <input type="url" value={ollamaConfig.base_url} onChange={e=>setOllamaConfig({...ollamaConfig,base_url:e.target.value})} />
            </label>
            <label style={{display:'flex',flexDirection:'column',gap:'4px',fontSize:'12px'}}>
              <span>Context window (num_ctx)</span>
              <input type="number" min={2048} max={131072} step={1024} value={ollamaConfig.num_ctx} onChange={e=>setOllamaConfig({...ollamaConfig,num_ctx:Number(e.target.value)||8192})} />
            </label>
            <label style={{display:'flex',flexDirection:'column',gap:'4px',fontSize:'12px'}}>
              <span>Coding temp (0.0 – 1.0)</span>
              <input type="number" min={0} max={1} step={0.05} value={ollamaConfig.coding_temperature} onChange={e=>setOllamaConfig({...ollamaConfig,coding_temperature:Number(e.target.value)})} />
            </label>
            <label style={{display:'flex',flexDirection:'column',gap:'4px',fontSize:'12px'}}>
              <span>Keep alive</span>
              <input type="text" value={ollamaConfig.keep_alive} onChange={e=>setOllamaConfig({...ollamaConfig,keep_alive:e.target.value})} placeholder="10m" />
            </label>
            <div style={{gridColumn:'1 / -1',display:'flex',justifyContent:'flex-end'}}>
              <button className="subtle-button" disabled={savingOllamaConfig} onClick={()=>void saveOllamaTuning()}>{savingOllamaConfig?'Saving…':'Save Ollama tuning'}</button>
            </div>
          </div>}
          <div className="provider-status-grid">
            <p><strong>Ollama</strong><span>{ollamaStatus}</span></p>
            <p><strong>Gemini</strong><span>{geminiStatus}</span></p>
          </div>
          {isNovaDesktopApp()&&<div className="provider-warning" role="status"><strong>Gemini generation is temporarily degraded</strong><span>The latest synthetic test received Google HTTP 503 (high demand). A connected status confirms API access, not successful generation. Local Ollama remains available.</span></div>}
          <p className="ai-key-note">Gemini credentials remain on the configured Nova API host. The desktop never sends secrets to the frontend.</p>
        </div>
        <div className="setting-row"><div className="setting-icon"><FileText size={17}/></div><div><strong>Storage</strong><p>Chats, notes, and documents use the selected Nova API server. Changing servers opens that server’s separate history and files.</p></div></div>
      </div>
    </div>}
  </div>
  
}
