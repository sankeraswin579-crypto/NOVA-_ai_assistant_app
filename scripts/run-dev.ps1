$ErrorActionPreference = "Stop"
$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$backend = Join-Path $root "backend"
$frontend = Join-Path $root "frontend"
$desktop = Join-Path $root "desktop"

function Start-NovaProcess([string]$Path, [string]$Command) {
  Start-Process -FilePath "powershell.exe" -WorkingDirectory $Path -WindowStyle Normal -ArgumentList @(
    "-NoExit", "-ExecutionPolicy", "Bypass", "-Command", $Command
  )
}

function Get-NovaApiState {
  try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:8765/api/health" -TimeoutSec 2
    if ($health.status -eq "ok" -and $health.capabilities -contains "ollama-model-discovery") {
      return "ready"
    }
    return "incompatible"
  } catch {
    if ($_.Exception.Response) { return "incompatible" }
    return "offline"
  }
}

function Wait-NovaApiReady([int]$TimeoutSeconds = 30) {
  $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
  while ((Get-Date) -lt $deadline) {
    $state = Get-NovaApiState
    if ($state -eq "ready") { return }
    if ($state -eq "incompatible") {
      throw "A service at http://127.0.0.1:8765 is not a current Nova API. Stop it before starting the development backend."
    }
    Start-Sleep -Milliseconds 500
  }
  throw "Nova API did not become healthy at http://127.0.0.1:8765/api/health within $TimeoutSeconds seconds. Check the backend window and port 8765."
}

function Wait-NovaWebReady([int]$TimeoutSeconds = 30) {
  $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
  while ((Get-Date) -lt $deadline) {
    try {
      $response = Invoke-WebRequest -Uri "http://127.0.0.1:5173" -TimeoutSec 2
      if ($response.StatusCode -eq 200) { return }
    } catch { }
    Start-Sleep -Milliseconds 500
  }
  throw "Vite did not become ready at http://127.0.0.1:5173 within $TimeoutSeconds seconds. Check the frontend window and port 5173."
}

if (!(Test-Path (Join-Path $backend ".venv\Scripts\python.exe"))) {
  throw "Backend environment not found. Follow the backend setup in README.md first."
}
if (!(Test-Path (Join-Path $frontend "node_modules"))) {
  throw "Frontend dependencies not found. Run npm install in frontend first."
}
if (!(Test-Path (Join-Path $desktop "node_modules"))) {
  throw "Desktop dependencies not found. Run npm install in desktop first."
}

$python = Join-Path $backend ".venv\Scripts\python.exe"
$apiState = Get-NovaApiState
if ($apiState -eq "incompatible") {
  throw "A service at http://127.0.0.1:8765 is not a current Nova API. Stop it before starting the development backend."
}
if ($apiState -ne "ready") {
  Start-NovaProcess $backend "`$env:NOVA_LOCAL_PROJECT_TOOLS='1'; & '$python' -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8765"
  Wait-NovaApiReady
}
Start-NovaProcess $frontend "npm run dev"
Wait-NovaWebReady
Start-NovaProcess $desktop "npm run dev"
Write-Host "Nova API is healthy at http://127.0.0.1:8765. Web UI and Electron desktop are starting in separate windows."
