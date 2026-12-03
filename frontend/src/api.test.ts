import { afterEach, describe, expect, it, vi } from 'vitest'
import { getApiBaseUrl, LOCAL_API_BASE_URL } from './api'

describe('desktop API selection', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('uses the local sidecar in Electron even when a cloud API is configured for web builds', async () => {
    vi.stubGlobal('window', { novaDesktop: { desktop: true } })

    await expect(getApiBaseUrl()).resolves.toBe(LOCAL_API_BASE_URL)
  })
})
