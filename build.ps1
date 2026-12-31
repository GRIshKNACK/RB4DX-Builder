[CmdletBinding()]
param(
    [string]$Base,
    [string]$Update,
    [string]$Deluxe,
    [string]$Packager,
    [string]$AllowBaseSha256,
    [string]$AllowUpdateSha256,
    [string]$AllowPluginPrxSha256,
    [string]$AllowEbootSha256,
    [switch]$AllowUnverifiedOutputEboot,
    [switch]$AllowSfoMismatch,
    [switch]$KeepRedundantFiles,
    [switch]$StandaloneApp,
    [string]$ReuseWork,
    [string]$Distro = '',
    [switch]$CheckOnly,
    [switch]$CompileOnly,
    [switch]$SkipSystemPackages
)
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$projectRoot = $PSScriptRoot
if ($Base) { $Base = [System.IO.Path]::GetFullPath($Base) }
if ($Update) { $Update = [System.IO.Path]::GetFullPath($Update) }
if ($Deluxe) { $Deluxe = [System.IO.Path]::GetFullPath($Deluxe) }
if ($Packager) { $Packager = [System.IO.Path]::GetFullPath($Packager) }
if ($ReuseWork) { $ReuseWork = [System.IO.Path]::GetFullPath($ReuseWork) }
Set-Location -LiteralPath $projectRoot
$venvPython = '.\.venv\Scripts\python.exe'
if (-not $CheckOnly -and -not (Test-Path -LiteralPath $venvPython)) {
    $installParams = @{ SkipSystemPackages = $SkipSystemPackages }
    if ($Distro) { $installParams.Distro = $Distro }
    & .\install.ps1 @installParams
    $SkipSystemPackages = $true
}
$builderArguments = @((Join-Path $projectRoot 'builder.py'))
if ($CheckOnly) { $builderArguments += 'check' } else { $builderArguments += 'build' }
foreach ($entry in @(
    @('--base', $Base),
    @('--update', $Update),
    @('--deluxe', $Deluxe),
    @('--packager', $Packager),
    @('--allow-base-sha256', $AllowBaseSha256),
    @('--allow-update-sha256', $AllowUpdateSha256),
    @('--allow-plugin-prx-sha256', $AllowPluginPrxSha256),
    @('--allow-eboot-sha256', $AllowEbootSha256),
    @('--reuse-work', $ReuseWork)
)) {
    if ($entry[1]) { $builderArguments += @($entry[0], $entry[1]) }
}
if ($Distro) { $builderArguments += @('--distro', $Distro) }
if ($AllowUnverifiedOutputEboot) { $builderArguments += '--allow-unverified-output-eboot' }
if ($AllowSfoMismatch) { $builderArguments += '--allow-sfo-mismatch' }
if ($KeepRedundantFiles) { $builderArguments += '--keep-redundant-files' }
if ($StandaloneApp) { $builderArguments += '--standalone-app' }
if ($CompileOnly) { $builderArguments += '--compile-only' }
if ($SkipSystemPackages) { $builderArguments += '--skip-system-packages' }
if ($CheckOnly -and -not (Test-Path -LiteralPath $venvPython)) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 @builderArguments
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python @builderArguments
    } else { throw 'Install Python 3.11 or later to check the input files.' }
} else {
    & $venvPython @builderArguments
}
if ($LASTEXITCODE -ne 0) { throw 'The builder stopped. Your original files were not modified.' }
