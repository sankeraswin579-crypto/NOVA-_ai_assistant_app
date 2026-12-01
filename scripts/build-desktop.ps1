$ErrorActionPreference = "Stop"

$root = Resolve-Path (Join-Path $PSScriptRoot "..")

# Build frontend
Set-Location (Join-Path $root "frontend")

if (!(Test-Path "node_modules")) {
    npm install
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend dependency installation failed."
    }
}

npm run build
if ($LASTEXITCODE -ne 0) {
    throw "Frontend production build failed."
}

if (!(Test-Path ".\dist\index.html")) {
    throw "Frontend build output is missing."
}

# Build Electron desktop application
Set-Location (Join-Path $root "desktop")

if (!(Test-Path "node_modules")) {
    npm install
    if ($LASTEXITCODE -ne 0) {
        throw "Desktop dependency installation failed."
    }
}

$backendExe = Join-Path $root "backend\dist\nova-api\nova-api.exe"

if (!(Test-Path $backendExe)) {
    throw "Missing backend\dist\nova-api\nova-api.exe. Run .\scripts\build-backend.ps1 first."
}

npm run dist
if ($LASTEXITCODE -ne 0) {
    throw "Electron installer build failed."
}

$installers = Get-ChildItem ".\release\Nova-AI-Desktop-Setup-*.exe" -ErrorAction SilentlyContinue

if (!$installers) {
    throw "Windows installer was not created."
}

Write-Host "Desktop installer created successfully:"
$installers | Select-Object Name, Length, LastWriteTime
