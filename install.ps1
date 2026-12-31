[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$projectRoot = $PSScriptRoot
Set-Location -LiteralPath $projectRoot
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw 'Install Git for Windows and reopen PowerShell.'
}
if (-not (Get-Command dotnet -ErrorAction SilentlyContinue)) {
    throw "Windows .NET 8+ SDK is required. Install it with:`n  winget install Microsoft.DotNet.SDK.8`nand reopen PowerShell."
}
$dotnetVersion = (& dotnet --version 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $dotnetVersion -notmatch '^(\d+)\.' -or [int]$Matches[1] -lt 8) {
    throw "Windows .NET 8+ SDK is required (found: '$dotnetVersion'). Install it with:`n  winget install Microsoft.DotNet.SDK.8`nand reopen PowerShell."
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
& $venvPython (Join-Path $projectRoot 'builder.py') setup
if ($LASTEXITCODE -ne 0) { throw 'Tool setup failed. Review the message above.' }
