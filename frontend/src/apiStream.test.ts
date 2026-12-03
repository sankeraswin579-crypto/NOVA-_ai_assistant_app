import { afterEach, describe, expect, it, vi } from 'vitest'
import { streamApi } from './api'

describe('coding task SSE diagnostics', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('delivers error and final task update events without aborting the stream', async () => {
    const events: { type: string; message?: string }[] = []
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      'data: {"type":"error","category":"provider","message":"Gemini timed out"}\n\n'
      + 'data: {"type":"task_update","task":{"status":"failed"}}\n\n',
      { headers: { 'Content-Type': 'text/event-stream' } },
    )))

    await expect(streamApi('/api/coding-tasks/1/run', {}, event => events.push(event), 'http://127.0.0.1:8765'))
      .resolves.toBeUndefined()
    expect(events.map(event => event.type)).toEqual(['error', 'task_update'])
    expect(events[0].message).toBe('Gemini timed out')
  })
})
