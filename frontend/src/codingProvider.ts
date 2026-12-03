import type { ProviderMode } from './providerRouting'

export type CodingProviderSelection = {
  provider: 'ollama' | 'gemini'
  model?: string
}

/** Resolve the desktop's selected model into the shared coding-agent provider API. */
export function codingProviderSelection(
  mode: ProviderMode,
  ollamaModel: string,
): CodingProviderSelection {
  if (mode === 'cloud-only') return { provider: 'gemini' }
  const model = ollamaModel.trim()
  return { provider: 'ollama', ...(model ? { model } : {}) }
}
