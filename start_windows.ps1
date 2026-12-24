$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$Python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Host "Creating the Python 3.12 virtual environment..."
    & py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) {
        throw "Python 3.12 was not found. Install Python 3.12 and enable the Python Launcher, then run this script again."
    }
}

Write-Host "Installing/verifying project dependencies..."
& $Python -m pip install --disable-pip-version-check -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed. Check your internet connection and requirements.txt." }

# Force safe local-development defaults before app.py or Flask imports the app.
$env:APP_ENV = "development"
if (-not $env:SECRET_KEY) {
    $env:SECRET_KEY = (& $Python -c "import secrets; print(secrets.token_hex(48))").Trim()
}
if (-not $env:HOST) { $env:HOST = "127.0.0.1" }
if (-not $env:PORT) { $env:PORT = "5000" }

Write-Host "Applying database migrations..."
& $Python -m flask --app app db upgrade
if ($LASTEXITCODE -ne 0) { throw "Database migration failed. Review the error above before starting the app." }

Write-Host "Starting PulseBoard at http://127.0.0.1:$($env:PORT)"
& $Python app.py
