[CmdletBinding()]
param(
    [string]$Distro = '',
    [switch]$SkipSystemPackages
)
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$projectRoot = $PSScriptRoot
Set-Location -LiteralPath $projectRoot
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw 'Install Git for Windows and reopen PowerShell.'
}
if (-not (Get-Command wsl -ErrorAction SilentlyContinue)) {
    throw 'Install Ubuntu WSL first. See the README; Windows may require a restart.'
}
$launcher = Get-Command py -ErrorAction SilentlyContinue
if ($launcher) {
    & $launcher.Source -3 -c 'import sys; assert sys.version_info >= (3,11), "Python 3.11+ is required"'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or later is required.' }
    if (-not (Test-Path -LiteralPath (Join-Path $projectRoot '.venv/Scripts/python.exe'))) {
        & $launcher.Source -3 -m venv (Join-Path $projectRoot '.venv')
        if ($LASTEXITCODE -ne 0) { throw 'Failed to create the Python virtual environment.' }
    }
} else {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCommand) { throw 'Install Python 3.11 or later and reopen PowerShell.' }
    & $pythonCommand.Source -c 'import sys; assert sys.version_info >= (3,11), "Python 3.11+ is required"'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or later is required.' }
    if (-not (Test-Path -LiteralPath (Join-Path $projectRoot '.venv/Scripts/python.exe'))) {
        & $pythonCommand.Source -m venv (Join-Path $projectRoot '.venv')
        if ($LASTEXITCODE -ne 0) { throw 'Failed to create the Python virtual environment.' }
    }
}
$venvPython = '.\.venv\Scripts\python.exe'
& $venvPython -m pip install --disable-pip-version-check -r (Join-Path $projectRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Failed to install Python dependencies.' }
$guiRequirements = Join-Path $projectRoot 'requirements-gui.txt'
if (Test-Path -LiteralPath $guiRequirements) {
    & $venvPython -m pip install --disable-pip-version-check -r $guiRequirements
    if ($LASTEXITCODE -ne 0) { throw 'Failed to install GUI Python dependencies.' }
}
$setupArguments = @((Join-Path $projectRoot 'builder.py'), 'setup')
if ($Distro) { $setupArguments += @('--distro', $Distro) }
if ($SkipSystemPackages) { $setupArguments += '--skip-system-packages' }
& $venvPython @setupArguments
if ($LASTEXITCODE -ne 0) { throw 'Tool setup failed. Review the message above.' }
