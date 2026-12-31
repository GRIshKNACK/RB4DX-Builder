[CmdletBinding()]
param(
    [switch]$Console,
    [switch]$SmokeTest
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $root

$py = if ($Console -or $SmokeTest) {
    Join-Path $root '.venv\Scripts\python.exe'
} else {
    $pyw = Join-Path $root '.venv\Scripts\pythonw.exe'
    if (Test-Path -LiteralPath $pyw) { $pyw } else { Join-Path $root '.venv\Scripts\python.exe' }
}

if (-not (Test-Path -LiteralPath $py)) {
    throw "Virtual environment Python not found at $py. Run install.ps1 first and install requirements-gui.txt."
}

$argsList = @((Join-Path $root 'gui.py'))
if ($SmokeTest) {
    $argsList += '--smoke-test'
}

if ($Console -or $SmokeTest) {
    & $py @argsList
    exit $LASTEXITCODE
} else {
    Start-Process -FilePath $py -ArgumentList $argsList -WorkingDirectory $root
}
