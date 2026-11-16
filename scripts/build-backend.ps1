$ErrorActionPreference = "Stop"

Set-Location (Join-Path $PSScriptRoot "..\backend")

if (!(Test-Path ".\.venv\Scripts\python.exe")) {
    py -3.11 -m venv .venv
    if ($LASTEXITCODE -ne 0) {
        throw "Python virtual environment creation failed."
    }
}

$python = ".\.venv\Scripts\python.exe"

& $python -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "Pip upgrade failed."
}

& $python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    throw "Backend dependency installation failed."
}

& $python -m PyInstaller --noconfirm --clean --onefile --name nova-api --collect-all fastapi --collect-all sqlalchemy --collect-all pydantic_settings --collect-all uvicorn --hidden-import multipart launcher.py
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller backend build failed."
}

if (!(Test-Path ".\dist\nova-api.exe")) {
    throw "Backend executable was not created."
}

Write-Host "Backend executable created successfully: backend\dist\nova-api.exe"
