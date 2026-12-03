import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { LOCAL_API_BASE_URL, streamApi } from './api'
import { resolveChatRoute } from './providerRouting'

const localDiscovery = {
  provider: 'ollama',
  available: true,
  configured_model: 'installed-model',
  models: [{ name: 'installed-model' }, { name: 'other-model' }],
  message: 'Ollama is ready.',
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function cloudResponse(url: string): Response {
  if (url.endsWith('/api/ai/providers/gemini/health')) {
    return jsonResponse({ available: true, message: 'Gemini is ready.' })
  }
  if (url.endsWith('/api/ai/providers')) {
    return jsonResponse({ providers: [{ provider: 'gemini', configured: true, model: 'gemini-test' }] })
  }
  throw new Error(`Unexpected request: ${url}`)
}

describe('chat provider routing', () => {
  beforeEach(() => {
    vi.stubGlobal('window', { novaDesktop: { desktop: true } })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith(LOCAL_API_BASE_URL)) return jsonResponse(localDiscovery)
      return cloudResponse(url)
    }))
  })

  afterEach(() => vi.unstubAllGlobals())

  it('uses the selected installed Ollama model in Local Only mode', async () => {
    const route = await resolveChatRoute('local-only', 'other-model')

    expect(route.backend).toBe('local')
    expect(route.provider).toBe('ollama')
    expect(route.model).toBe('other-model')
    expect(route.baseUrl).toBe(LOCAL_API_BASE_URL)
  })

  it('keeps Local Only on Ollama even when a prior cloud route is supplied', async () => {
    const route = await resolveChatRoute('local-only', 'installed-model', 'cloud')

    expect(route.backend).toBe('local')
    expect(route.provider).toBe('ollama')
  })

  it('prefers the installed Ollama model for Automatic mode in Nova Desktop', async () => {
    const route = await resolveChatRoute('automatic', 'other-model')

    expect(route.backend).toBe('local')
    expect(route.provider).toBe('ollama')
    expect(route.model).toBe('other-model')
    expect(route.mode).toBe('automatic')
  })

  it('routes Cloud Only to Gemini and never probes local Ollama', async () => {
    vi.stubGlobal('window', {})
    const route = await resolveChatRoute('cloud-only', 'installed-model')

    expect(route.backend).toBe('cloud')
    expect(route.provider).toBe('gemini')
    expect(route.model).toBe('gemini-test')
    expect(route.mode).toBe('cloud-only')
    expect(vi.mocked(fetch).mock.calls.every(([url]) => !String(url).startsWith(LOCAL_API_BASE_URL))).toBe(true)
  })

  it('keeps Cloud Only Gemini-exclusive even when a prior local route is supplied', async () => {
    vi.stubGlobal('window', {})

    const route = await resolveChatRoute('cloud-only', 'installed-model', 'local')

    expect(route.backend).toBe('cloud')
    expect(route.provider).toBe('gemini')
    expect(vi.mocked(fetch).mock.calls.every(([url]) => !String(url).startsWith(LOCAL_API_BASE_URL))).toBe(true)
  })

  it('uses Gemini directly for Automatic mode in hosted web without probing localhost', async () => {
    vi.stubGlobal('window', {})

    const route = await resolveChatRoute('automatic', 'installed-model')

    expect(route.backend).toBe('cloud')
    expect(route.provider).toBe('gemini')
    expect(route.mode).toBe('automatic')
    expect(route.message).toContain('Automatic mode uses Gemini through the configured Nova API')
    expect(vi.mocked(fetch).mock.calls.every(([url]) => !String(url).startsWith(LOCAL_API_BASE_URL))).toBe(true)
  })

  it('explains that Local Only requires Desktop in hosted web without probing localhost', async () => {
    vi.stubGlobal('window', {})

    await expect(resolveChatRoute('local-only', 'installed-model'))
      .rejects.toThrow('Local Only requires Nova Desktop')

    expect(fetch).not.toHaveBeenCalled()
  })

  it('switches between local and cloud routes without sharing a backend', async () => {
    const local = await resolveChatRoute('local-only', 'installed-model')
    const cloud = await resolveChatRoute('cloud-only', 'installed-model')

    expect(local.baseUrl).not.toBe(cloud.baseUrl)
    expect(local.backend).not.toBe(cloud.backend)
    expect(cloud.provider).toBe('gemini')
    expect(cloud.mode).toBe('cloud-only')
  })

  it('sends the selected Local Only, Cloud Only, and Automatic API modes', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/api/chat/stream')) {
        return new Response('data: {"type":"done"}\n\n', {
          headers: { 'Content-Type': 'text/event-stream' },
        })
      }
      if (url.startsWith(LOCAL_API_BASE_URL)) return jsonResponse(localDiscovery)
      return cloudResponse(url)
    })

    for (const mode of ['local-only', 'cloud-only', 'automatic'] as const) {
      const route = await resolveChatRoute(mode, 'installed-model')
      await streamApi('/api/chat/stream', {
        message: 'test',
        conversation_id: null,
        mode: route.mode,
        provider: route.provider,
        model: route.model,
      }, () => undefined, route.baseUrl)

      const request = vi.mocked(fetch).mock.calls
        .filter(([url]) => String(url).endsWith('/api/chat/stream'))
        .pop()
      expect(JSON.parse(String(request?.[1]?.body)).mode).toBe(mode)
    }
  })

  it('keeps an Automatic conversation pinned to its original backend', async () => {
    const cloud = await resolveChatRoute('automatic', 'installed-model', 'cloud')
    expect(cloud.backend).toBe('cloud')
    expect(cloud.mode).toBe('automatic')
    expect(vi.mocked(fetch).mock.calls.every(([url]) => !String(url).startsWith(LOCAL_API_BASE_URL))).toBe(true)
  })

  it('falls back to Gemini in Automatic mode when local Ollama is unavailable', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith(LOCAL_API_BASE_URL)) return new Response('local backend unavailable', { status: 503 })
      return cloudResponse(url)
    })

    const route = await resolveChatRoute('automatic', 'installed-model')

    expect(route.backend).toBe('cloud')
    expect(route.provider).toBe('gemini')
    expect(route.mode).toBe('automatic')
    expect(route.message).toContain('Automatic mode selected Gemini')
  })

  it('reports an unavailable selected provider instead of silently switching', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith(LOCAL_API_BASE_URL)) return new Response('local backend unavailable', { status: 503 })
      if (url.endsWith('/api/ai/providers/gemini/health')) {
        return jsonResponse({ available: false, message: 'Gemini offline.' })
      }
      return jsonResponse({ providers: [{ provider: 'gemini', configured: true, model: 'gemini-test' }] })
    })

    await expect(resolveChatRoute('local-only', 'installed-model')).rejects.toThrow(`Local Nova API at ${LOCAL_API_BASE_URL} rejected Ollama model discovery (503)`)
    expect(vi.mocked(fetch).mock.calls.every(([url]) => String(url).startsWith(LOCAL_API_BASE_URL))).toBe(true)
    vi.mocked(fetch).mockClear()
    await expect(resolveChatRoute('cloud-only', 'installed-model')).rejects.toThrow('Gemini unavailable')
    expect(vi.mocked(fetch).mock.calls.every(([url]) => !String(url).startsWith(LOCAL_API_BASE_URL))).toBe(true)
  })

  it('identifies Ollama failure separately from an unavailable FastAPI sidecar', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith(LOCAL_API_BASE_URL)) {
        return jsonResponse({ detail: 'Could not connect to Ollama. Check its URL and availability.' }, 503)
      }
      return cloudResponse(url)
    })

    await expect(resolveChatRoute('local-only', 'installed-model')).rejects.toThrow('Ollama is unavailable through the local Nova API')
  })

  it('reports a local API network failure by its FastAPI URL', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith(LOCAL_API_BASE_URL)) throw new TypeError('fetch failed')
      return cloudResponse(url)
    })

    await expect(resolveChatRoute('local-only', 'installed-model')).rejects.toThrow(`Local Nova API at ${LOCAL_API_BASE_URL} is unavailable`)
  })

  it('uses legacy cloud-first mode when the cloud API reports legacy default_mode', async () => {
    vi.stubGlobal('window', {})
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/api/ai/providers/gemini/health')) {
        return jsonResponse({ available: true, message: 'Connected.' })
      }
      if (url.endsWith('/api/ai/providers')) {
        return jsonResponse({
          default_mode: 'cloud-first',
          providers: [{ provider: 'gemini', configured: true, model: 'gemini-3.8-flash' }],
        })
      }
      throw new Error(`Unexpected request: ${url}`)
    })

    const cloudOnly = await resolveChatRoute('cloud-only', 'installed-model')
    const automatic = await resolveChatRoute('automatic', 'installed-model')

    expect(cloudOnly.mode).toBe('cloud-first')
    expect(automatic.mode).toBe('cloud-first')
  })
})
