import { describe, expect, it } from 'vitest'
import { codingProviderSelection } from './codingProvider'

describe('coding agent provider selection', () => {
  it('uses the selected local model in Local Only mode', () => {
    expect(codingProviderSelection('local-only', 'llama3.2:3b')).toEqual({
      provider: 'ollama', model: 'llama3.2:3b',
    })
  })

  it('pins Ollama first in Automatic mode while allowing Gemini fallback', () => {
    expect(codingProviderSelection('automatic', ' qwen2.5-coder:7b ')).toEqual({
      provider: 'ollama', model: 'qwen2.5-coder:7b',
    })
  })

  it('selects Gemini without sending a local model in Cloud Only mode', () => {
    expect(codingProviderSelection('cloud-only', 'llama3.2:3b')).toEqual({ provider: 'gemini' })
  })

  it('lets the backend default apply when no Ollama model is selected', () => {
    expect(codingProviderSelection('local-only', '')).toEqual({ provider: 'ollama' })
  })
})
