function delay(milliseconds) {
  return new Promise(resolve => setTimeout(resolve, milliseconds))
}

function supportsDesktopCodingCapabilities(health) {
  const capabilities = Array.isArray(health?.capabilities) ? health.capabilities : []
  return health?.status === 'ok'
    && health.local_project_tools === true
    && capabilities.includes('ollama-model-discovery')
    && capabilities.includes('coding-agent')
    && capabilities.includes('approval-gated-command-execution')
}

async function waitForBackendReady({
  url,
  healthCheck,
  child,
  getSpawnError = () => null,
  timeoutMs = 20000,
  intervalMs = 250,
}) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const spawnError = getSpawnError()
    if (spawnError) {
      throw new Error(`Local Nova API process failed to start: ${spawnError.message}`)
    }
    if (child.exitCode !== null || child.signalCode !== null) {
      throw new Error(
        `Local Nova API process exited before becoming ready (code=${child.exitCode}, signal=${child.signalCode || 'none'}).`,
      )
    }
    if (await healthCheck(url)) return true
    await delay(Math.min(intervalMs, Math.max(0, deadline - Date.now())))
  }
  throw new Error(`Local Nova API at ${url} did not become ready within ${timeoutMs} ms.`)
}

module.exports = { supportsDesktopCodingCapabilities, waitForBackendReady }
