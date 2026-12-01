import {
  ApiError, apiAtBaseUrl,
  discoverOllamaModels,
  getCloudApiBaseUrl,
  LOCAL_API_BASE_URL,
  type OllamaModelDiscovery,
} from './api'

export type ProviderMode = 'local-only' | 'cloud-only' | 'automatic'
export type ChatBackend = 'local' | 'cloud'

export type ChatRoute = {
  backend: ChatBackend
  baseUrl: string
  provider: 'ollama' | 'gemini'
  mode: ProviderMode
  model: string | null
  message: string
}

type ProviderHealth = { available: boolean; message: string }
type ProviderList = {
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
  const cloudBaseUrl = await getCloudApiBaseUrl()
  const cloudRoute = async (
    message = '',
    routeMode: 'cloud-only' | 'automatic' = 'cloud-only',
  ): Promise<ChatRoute> => {
    try {
      const [health, config] = await Promise.all([
        apiAtBaseUrl<ProviderHealth>(cloudBaseUrl, '/api/ai/providers/gemini/health', {}, 15000),
        apiAtBaseUrl<ProviderList>(cloudBaseUrl, '/api/ai/providers'),
      ])
      if (!health.available) throw new Error(health.message || 'Gemini is unavailable.')
      const gemini = config.providers.find(provider => provider.provider === 'gemini')
      if (!gemini?.configured) throw new Error('Gemini is not configured on the cloud API.')
      return {
        backend: 'cloud',
        baseUrl: cloudBaseUrl,
        provider: 'gemini',
        mode: routeMode,
        model: gemini.model || null,
        message,
      }
    } catch (error) {
      const detail = error instanceof Error ? error.message : 'Cloud API is unavailable.'
      throw new Error(`Gemini unavailable: ${detail}`)
    }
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

  if (preferredBackend === 'cloud') {
    return cloudRoute('', mode === 'automatic' ? 'automatic' : 'cloud-only')
  }
  if (preferredBackend === 'local') {
    return localRoute(mode === 'automatic' ? 'automatic' : 'local-only')
  }
  if (mode === 'cloud-only') return cloudRoute()
  try {
    return await localRoute(mode === 'automatic' ? 'automatic' : 'local-only')
  } catch (error) {
    const reason = error instanceof Error ? error.message : 'Local Ollama is unavailable.'
    if (mode === 'local-only') throw new Error(reason)
    return cloudRoute(`Automatic mode selected Gemini because ${reason}`, 'automatic')
  }
}
