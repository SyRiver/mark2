$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

python -m PyInstaller --noconfirm --clean --windowed --name AgentPulse `
  --icon "assets/icon.ico" `
  --add-data "config.json;." `
  main.py

$dist = Join-Path $PSScriptRoot 'dist\AgentPulse'
if (-not (Test-Path $dist)) { throw "PyInstaller output missing: $dist" }

$zip = Join-Path $PSScriptRoot 'dist\AgentPulse-Desktop.zip'
if (Test-Path $zip) { Remove-Item -LiteralPath $zip -Force }
Compress-Archive -Path (Join-Path $dist '*') -DestinationPath $zip -Force
Write-Host "Built $zip"
