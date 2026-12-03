# One-time setup. Everything goes inside the project folder (runtime\), nothing on C:.
$ErrorActionPreference = 'Stop'
$R = Split-Path -Parent $PSScriptRoot
$T = "$R\runtime"
New-Item -ItemType Directory -Force "$T\bin", "$T\cache", "$T\python", "$T\tmp" | Out-Null
$ProgressPreference = 'SilentlyContinue'
if (-not (Test-Path "$T\bin\uv.exe")) {
  Invoke-WebRequest 'https://github.com/astral-sh/uv/releases/latest/download/uv-aarch64-pc-windows-msvc.zip' -OutFile "$T\tmp\uv.zip"
  Expand-Archive "$T\tmp\uv.zip" "$T\bin" -Force
}
$env:UV_PYTHON_INSTALL_DIR = "$T\python"; $env:UV_CACHE_DIR = "$T\cache\uv"; $env:UV_PYTHON_INSTALL_BIN = '0'
& "$T\bin\uv.exe" python install 3.12
if (-not (Test-Path "$T\venv")) { & "$T\bin\uv.exe" venv --python 3.12 "$T\venv" }
$env:VIRTUAL_ENV = "$T\venv"
& "$T\bin\uv.exe" pip install -r "$R\requirements.txt"
& "$T\bin\uv.exe" pip install torch --index-url https://download.pytorch.org/whl/cpu
& "$PSScriptRoot\setup_models.ps1"
# call recording helper, built with the C# compiler that ships with Windows (nothing to install)
$csc = Get-ChildItem "$env:WINDIR\Microsoft.NET\Framework*\v4.0.30319\csc.exe" | Sort-Object { $_.FullName -notlike '*Arm64*' -and $_.FullName -notlike '*Framework64*' } | Select-Object -First 1
& $csc.FullName /nologo /optimize "/out:$T\bin\CallCapture.exe" "$R\app\native\CallCapture.cs"
Write-Host 'SETUP COMPLETE'
