import {
  ApiError, apiAtBaseUrl,
  discoverOllamaModels,
  getCloudApiBaseUrl,
  isNovaDesktopApp,
  LOCAL_API_BASE_URL,
  type OllamaModelDiscovery,
} from './api'

export type ProviderMode = 'local-only' | 'cloud-only' | 'automatic'
export type ApiRoutingMode = ProviderMode | 'cloud-first'
export type ChatBackend = 'local' | 'cloud'

export type ChatRoute = {
  backend: ChatBackend
  baseUrl: string
  provider: 'ollama' | 'gemini'
  mode: ApiRoutingMode
  model: string | null
  message: string
}

type ProviderHealth = { available: boolean; message: string }
type ProviderList = {
  default_mode?: string
  providers: { provider: string; model: string; configured: boolean }[]
}

function chooseInstalledModel(discovery: OllamaModelDiscovery, preferred: string): string | null {
  const names = discovery.models.map(model => model.name)
  if (preferred && names.includes(preferred)) return preferred
  if (discovery.configured_model && names.includes(discovery.configured_model)) {
    return discovery.configured_model
  }
  return names[0] || null
}

export async function resolveChatRoute(
  mode: ProviderMode,
  preferredLocalModel: string,
  preferredBackend?: ChatBackend,
): Promise<ChatRoute> {
  const cloudRoute = async (
    message = '',
    routeMode: 'cloud-only' | 'automatic' = 'cloud-only',
  ): Promise<ChatRoute> => {
    try {
      const cloudBaseUrl = await getCloudApiBaseUrl()
      const [health, config] = await Promise.all([
        apiAtBaseUrl<ProviderHealth>(cloudBaseUrl, '/api/ai/providers/gemini/health', {}, 30000),
        apiAtBaseUrl<ProviderList>(cloudBaseUrl, '/api/ai/providers'),
      ])
      if (!health.available) throw new Error(health.message || 'Gemini is unavailable.')
      const gemini = config.providers.find(provider => provider.provider === 'gemini')
      if (!gemini?.configured) throw new Error('Gemini is not configured on the cloud API.')
      const legacyCloudServer = config.default_mode === 'cloud-first' || config.default_mode === 'local-first'
      return {
        backend: 'cloud',
        baseUrl: cloudBaseUrl,
        provider: 'gemini',
        mode: legacyCloudServer ? 'cloud-first' : routeMode,
        model: gemini.model || null,
        message,
      }
    } catch (error) {
      const detail = error instanceof Error ? error.message : 'Cloud API is unavailable.'
      throw new Error(`Gemini unavailable: ${detail}`)
    }
  }

  const desktopApp = isNovaDesktopApp()
  if (!desktopApp && mode === 'local-only') {
    throw new Error(
      'Local Only requires Nova Desktop, which starts the local Nova API and connects to Ollama. '
      + 'A separately running service is not supported by the hosted web app without a separately secured browser integration for CORS and local-network access.',
    )
  }
  if (mode === 'cloud-only') return cloudRoute()
  if (!desktopApp && mode === 'automatic') {
    if (preferredBackend === 'local') {
      throw new Error('This conversation belongs to Nova Desktop. Open it there to keep using its local history.')
    }
    return cloudRoute(
      'Automatic mode uses Gemini in the web app. Use Nova Desktop for local Ollama.',
      'automatic',
    )
  }

  const localRoute = async (routeMode: 'local-only' | 'automatic' = 'local-only'): Promise<ChatRoute> => {
    let discovery: OllamaModelDiscovery
    try {
      discovery = await discoverOllamaModels(LOCAL_API_BASE_URL)
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.status === 503 && /ollama/i.test(error.message)) {
          throw new Error(`Ollama is unavailable through the local Nova API: ${error.message}`)
        }
        if (error.status === 404) {
          throw new Error(`Local Nova API at ${LOCAL_API_BASE_URL} does not support Ollama model discovery. Restart or update the local backend.`)
        }
        throw new Error(`Local Nova API at ${LOCAL_API_BASE_URL} rejected Ollama model discovery (${error.status}): ${error.message}`)
      }
      const detail = error instanceof Error ? error.message : 'connection failed'
      throw new Error(`Local Nova API at ${LOCAL_API_BASE_URL} is unavailable: ${detail}`)
    }
    if (!discovery.available || !discovery.models.length) {
      throw new Error(discovery.message || 'Ollama has no installed models.')
    }
    const model = chooseInstalledModel(discovery, preferredLocalModel)
    if (!model) throw new Error('Select an installed Ollama model.')
    if (preferredLocalModel && !discovery.models.some(item => item.name === preferredLocalModel)) {
      throw new Error(`Selected Ollama model "${preferredLocalModel}" is not installed.`)
    }
    return {
      backend: 'local',
      baseUrl: LOCAL_API_BASE_URL,
      provider: 'ollama',
      mode: routeMode,
      model,
      message: discovery.message,
    }
  }

  if (mode === 'local-only') return localRoute()
  if (preferredBackend === 'cloud') {
    return cloudRoute('', 'automatic')
  }
  if (preferredBackend === 'local') {
    return localRoute('automatic')
  }
  try {
    return await localRoute('automatic')
  } catch (error) {
    const reason = error instanceof Error ? error.message : 'Local Ollama is unavailable.'
    return cloudRoute(`Automatic mode selected Gemini because ${reason}`, 'automatic')
  }
}
