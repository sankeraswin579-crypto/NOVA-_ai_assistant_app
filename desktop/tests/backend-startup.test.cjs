const test = require('node:test')
const assert = require('node:assert/strict')
const { supportsLocalProviderDiscovery, waitForBackendReady } = require('../backend-startup.cjs')

function runningChild() {
  return { exitCode: null, signalCode: null }
}

test('rejects a healthy but outdated API that lacks local model discovery', () => {
  assert.equal(supportsLocalProviderDiscovery({ status: 'ok' }), false)
  assert.equal(supportsLocalProviderDiscovery({
    status: 'ok',
    capabilities: ['ollama-model-discovery'],
  }), true)
})

test('waits until the local API health endpoint is ready', async () => {
  let checks = 0
  const ready = await waitForBackendReady({
    url: 'http://127.0.0.1:8765',
    child: runningChild(),
    healthCheck: async url => {
      assert.equal(url, 'http://127.0.0.1:8765')
      checks += 1
      return checks === 3
    },
    timeoutMs: 200,
    intervalMs: 1,
  })

  assert.equal(ready, true)
  assert.equal(checks, 3)
})

test('reports sidecar spawn errors and early process exits', async () => {
  await assert.rejects(waitForBackendReady({
    url: 'http://127.0.0.1:8765',
    child: runningChild(),
    getSpawnError: () => new Error('executable missing'),
    healthCheck: async () => false,
    timeoutMs: 20,
  }), /process failed to start: executable missing/)

  await assert.rejects(waitForBackendReady({
    url: 'http://127.0.0.1:8765',
    child: { exitCode: 1, signalCode: null },
    healthCheck: async () => false,
    timeoutMs: 20,
  }), /process exited before becoming ready \(code=1/)
})

test('reports a local API startup timeout', async () => {
  await assert.rejects(waitForBackendReady({
    url: 'http://127.0.0.1:8765',
    child: runningChild(),
    healthCheck: async () => false,
    timeoutMs: 10,
    intervalMs: 1,
  }), /did not become ready within 10 ms/)
})
