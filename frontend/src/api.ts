const CONFIGURED_API = (import.meta.env.VITE_API_BASE_URL || '').replace(/\/$/, '')
export const LOCAL_API_BASE_URL = typeof window !== 'undefined'
  ? window.novaDesktop?.localApiBaseUrl || 'http://127.0.0.1:8765'
  : 'http://127.0.0.1:8765'
let configuredApi: string | null = null

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
    this.name = 'ApiError'
  }
}

export function isNovaDesktopApp(): boolean {
  return typeof window !== 'undefined' && window.novaDesktop?.desktop === true
}

function isLoopbackHostname(hostname: string): boolean {
  return ['localhost', '127.0.0.1', '[::1]', '::1'].includes(hostname)
}

function getDefaultApiBaseUrl(): string {
  if (isNovaDesktopApp()) return LOCAL_API_BASE_URL
  if (CONFIGURED_API) return CONFIGURED_API
  if (typeof window !== 'undefined' && window.location) {
    return isLoopbackHostname(window.location.hostname) ? LOCAL_API_BASE_URL : window.location.origin
  }
  return LOCAL_API_BASE_URL
}

function responseErrorMessage(raw: string, status: number): string {
  try {
    const body = JSON.parse(raw)
    if (typeof body?.detail === 'string') return body.detail
  } catch {
    // Keep the response body as the error when it is not JSON.
  }
  return raw || `Request failed: ${status}`
}

export async function getApiBaseUrl(): Promise<string> {
  if (configuredApi) return configuredApi
  if (window.novaDesktop?.getApiUrl) {
    try { configuredApi = (await window.novaDesktop.getApiUrl()).replace(/\/$/, '') } catch { /* use web default */ }
  }
  return configuredApi || getDefaultApiBaseUrl()
}
export async function getCloudApiBaseUrl(): Promise<string> {
  if (window.novaDesktop?.getApiUrl) {
    try {
      const saved = (await window.novaDesktop.getApiUrl()).replace(/\/$/, '')
      if (!isLocalApiBaseUrl(saved)) return saved
    } catch {
      // Use the web build's configured cloud API.
    }
  }
  if (configuredApi && !isLocalApiBaseUrl(configuredApi)) return configuredApi
  if (CONFIGURED_API && !isLocalApiBaseUrl(CONFIGURED_API)) return CONFIGURED_API
  throw new Error('Cloud API is not configured. Set VITE_API_BASE_URL to the deployed Nova API.')
}
export async function setApiBaseUrl(url: string): Promise<string> {
  const clean = url.trim().replace(/\/+$/, '')
  let parsed: URL
  try { parsed = new URL(clean) } catch { throw new Error('Enter a complete API URL, such as https://api.example.com') }
  if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.host) throw new Error('API URL must start with http:// or https://')
  return clean
}
export async function persistApiBaseUrl(url: string): Promise<string> {
  const clean = await setApiBaseUrl(url)
  if (window.novaDesktop?.setApiUrl) configuredApi = await window.novaDesktop.setApiUrl(clean)
  else configuredApi = clean
  return configuredApi
}
export async function testApiBaseUrl(url: string): Promise<string> {
  const candidate = await setApiBaseUrl(url)
  try {
    const response = await fetch(`${candidate}/api/health`, { signal: AbortSignal.timeout(20000) })
    if (!response.ok) throw new Error(`Nova API health check failed (HTTP ${response.status}).`)
    const health = await response.json()
    if (health?.status !== 'ok') throw new Error('The server responded, but did not identify itself as a Nova API.')
    return candidate
  } catch (error) {
    if (error instanceof Error && error.name === 'TimeoutError') {
      throw new Error(`Nova API at ${candidate} did not respond within 20 seconds. Check that the service is running and the URL is correct.`)
    }
    if (error instanceof TypeError) {
      const browserHint = typeof window !== 'undefined' && !isNovaDesktopApp() && !isLoopbackHostname(window.location.hostname)
        ? ' The browser may also be blocking the request because the API CORS origins do not include this site.'
        : ''
      throw new Error(`Could not reach Nova API at ${candidate}. Check the URL, server status, and network connection.${browserHint}`)
    }
    throw error
  }
}
export function isLocalApiBaseUrl(url: string): boolean {
  try {
    const hostname = new URL(url).hostname
    return ['localhost', '127.0.0.1', '[::1]', '::1'].includes(hostname)
  } catch {
    return false
  }
}
export async function api<T = any>(path: string, options: RequestInit = {}): Promise<T> {
  const base = await getApiBaseUrl()
  return apiAtBaseUrl<T>(base, path, options)
}
export async function apiAtBaseUrl<T = any>(base: string, path: string, options: RequestInit = {}, timeoutMs = 15000): Promise<T> {
  const headers = new Headers(options.headers || {})
  if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json')
  const signal = options.signal ?? AbortSignal.timeout(timeoutMs)
  let response: Response
  try {
    response = await fetch(`${base}${path}`, { ...options, headers, signal })
  } catch (error) {
    if (signal.aborted || (error instanceof Error && (error.name === 'TimeoutError' || error.name === 'AbortError'))) {
      throw new Error(`Request to ${base}${path} timed out after ${Math.round(timeoutMs / 1000)} seconds.`)
    }
    if (error instanceof TypeError) {
      throw new Error(`Could not reach ${base}${path}. Check the API URL, server status, CORS settings, and network connection.`)
    }
    throw error
  }
  if (!response.ok) {
    throw new ApiError(responseErrorMessage(await response.text(), response.status), response.status)
  }
  return response.json()
}
export type AIStreamEvent = {
  type: string
  text?: string
  provider?: string
  model?: string
  details?: string
  message?: string
  category?: string
  operation?: string
  retry_count?: number
  task?: unknown
  conversation_id?: number
  sources?: { filename: string; chunk: number }[]
}
export type OllamaModel = {
  name: string
  size?: number | null
  modified_at?: string | null
  family?: string | null
  parameter_size?: string | null
  quantization_level?: string | null
  running?: boolean
  size_vram?: number | null
  is_embedding?: boolean
  coding_capable?: boolean
}
export type OllamaRuntimeConfig = {
  base_url: string
  model: string
  embedding_model: string
  num_ctx: number
  num_predict: number
  keep_alive: string
  coding_temperature: number
}
export type OllamaModelDiscovery = {
  provider: 'ollama'
  available: boolean
  base_url?: string
  configured_model: string
  embedding_model?: string
  embedding_ready?: boolean
  models: OllamaModel[]
  running_models?: { name: string; size?: number | null; size_vram?: number | null }[]
  recommended_models?: { name: string; label: string; note: string }[]
  config?: OllamaRuntimeConfig
  message: string
}
export async function discoverOllamaModels(base = LOCAL_API_BASE_URL): Promise<OllamaModelDiscovery> {
  return apiAtBaseUrl<OllamaModelDiscovery>(base, '/api/ai/ollama/models', {}, 8000)
}
export async function updateOllamaConfig(
  payload: Partial<OllamaRuntimeConfig>,
  base = LOCAL_API_BASE_URL,
): Promise<OllamaRuntimeConfig> {
  return apiAtBaseUrl<OllamaRuntimeConfig>(base, '/api/ai/ollama/config', {
    method: 'PUT',
    body: JSON.stringify(payload),
  }, 8000)
}
export async function streamApi(
  path: string,
  body: unknown,
  onEvent: (event: AIStreamEvent) => void,
  baseOverride?: string,
): Promise<void> {
  const base = baseOverride || await getApiBaseUrl()
  const response = await fetch(`${base}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify(body),
    redirect: 'error',
  })
  if (!response.ok) {
    const raw = await response.text()
    throw new ApiError(responseErrorMessage(raw, response.status), response.status)
  }
  if (!response.body) throw new Error('The server did not start a streaming response.')
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let pending = ''
  const dispatch = (line: string) => {
    if (!line.startsWith('data:')) return
    const event = JSON.parse(line.slice(5).trim()) as AIStreamEvent
    onEvent(event)
  }
  while (true) {
    const { value, done } = await reader.read()
    pending += decoder.decode(value, { stream: !done })
    const lines = pending.split(/\r?\n/)
    pending = lines.pop() || ''
    for (const line of lines) dispatch(line)
    if (done) {
      if (pending) dispatch(pending)
      break
    }
  }
}
export type RepositorySymbol = { name: string; kind: string; line: number }
export type RepositoryFileEntry = {
  path: string
  language: string
  lines: number
  symbols: RepositorySymbol[]
  imports: string[]
  internal_dependencies: string[]
}
export type RepositoryIndex = {
  project_name: string
  file_count: number
  indexed_files: number
  total_lines: number
  languages: Record<string, number>
  frameworks: string[]
  entry_points: string[]
  files: RepositoryFileEntry[]
  edges: [string, string][]
  hotspots: { path: string; imported_by: number }[]
  brief: string
  truncated: boolean
}
export type ProjectMemoryRecord = {
  project_key: string
  project_name: string
  architecture_brief: string
  conventions: string
  decisions: string[]
  known_issues: string[]
  file_count: number
  index: RepositoryIndex | Record<string, never>
  updated_at: string
}
export async function fetchRepositoryIndex(
  base: string,
  projectName: string,
  files: { path: string; content: string }[],
): Promise<RepositoryIndex> {
  return apiAtBaseUrl<RepositoryIndex>(base, '/api/projects/intelligence', {
    method: 'POST',
    body: JSON.stringify({ project_name: projectName, project_files: files }),
    redirect: 'error',
  })
}
export async function fetchProjectMemory(base: string, projectKey: string): Promise<ProjectMemoryRecord | null> {
  const response = await fetch(`${base}/api/projects/memory/${encodeURIComponent(projectKey)}`, { redirect: 'error' })
  if (response.status === 404) return null
  if (!response.ok) throw new Error((await response.text()) || `Request failed: ${response.status}`)
  return response.json()
}
export async function saveProjectMemory(
  base: string,
  projectKey: string,
  body: {
    project_name: string
    conventions: string
    decisions: string[]
    known_issues: string[]
    project_files: { path: string; content: string }[]
  },
): Promise<ProjectMemoryRecord> {
  return apiAtBaseUrl<ProjectMemoryRecord>(base, `/api/projects/memory/${encodeURIComponent(projectKey)}`, {
    method: 'PUT',
    body: JSON.stringify(body),
    redirect: 'error',
  })
}
export const API = CONFIGURED_API
