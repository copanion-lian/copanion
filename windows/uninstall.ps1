# Copanion - Windows Uninstaller
#
# Removes:
#   - The active env declared in .copanion-launch.conf:
#       * conda env (when ENV_KIND=conda) — usually `copanion`
#       * virtualenv at <repo>\.venv (when ENV_KIND=venv)
#   - .\.copanion-launch.conf
#   - Desktop shortcut
#
# Preserves by default (your data + config):
#   - .env
#   - %USERPROFILE%\.copanion\data   (memory, scheduler, logs, uploaded files)
#
# Pass -PurgeData to also delete %USERPROFILE%\.copanion\data.

[CmdletBinding()]
param(
    [switch]$PurgeData
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot  = Split-Path -Parent $ScriptDir
$LaunchConf       = Join-Path $RepoRoot '.copanion-launch.conf'
$LegacyLaunchConf = Join-Path $RepoRoot '.ai-agent-launch.conf'

# ── Parse launch config (if present) ───────────────────────────────────
$EnvKind   = 'conda'
$EnvName   = 'copanion'
$CondaBase = ''
$VenvDir   = ''
if (Test-Path $LaunchConf) {
    Get-Content $LaunchConf | ForEach-Object {
        if ($_ -match '^ENV_KIND=(.*)$')       { $EnvKind   = $Matches[1].Trim() }
        if ($_ -match '^CONDA_ENV_NAME=(.*)$') { $EnvName   = $Matches[1].Trim() }
        if ($_ -match '^CONDA_BASE=(.*)$')     { $CondaBase = $Matches[1].Trim() }
        if ($_ -match '^VENV_DIR=(.*)$')       { $VenvDir   = $Matches[1].Trim() }
    }
}

# ── Locate conda ───────────────────────────────────────────────────────
function Find-Conda {
    if ($env:CONDA_EXE -and (Test-Path $env:CONDA_EXE)) { return $env:CONDA_EXE }
    $cmd = Get-Command conda.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command conda -ErrorAction SilentlyContinue }
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        "$env:USERPROFILE\miniconda3\Scripts\conda.exe",
        "$env:USERPROFILE\miniforge3\Scripts\conda.exe",
        "$env:USERPROFILE\mambaforge\Scripts\conda.exe",
        "$env:USERPROFILE\anaconda3\Scripts\conda.exe",
        "$env:USERPROFILE\AppData\Local\miniconda3\Scripts\conda.exe",
        "$env:ProgramData\miniconda3\Scripts\conda.exe",
        "$env:ProgramData\anaconda3\Scripts\conda.exe"
    )
    if ($CondaBase) { $candidates = @((Join-Path $CondaBase 'Scripts\conda.exe')) + $candidates }
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    return $null
}

$CondaExe = Find-Conda
if ($EnvKind -eq 'venv') {
    $venvTarget = $VenvDir
    if (-not $venvTarget) { $venvTarget = Join-Path $RepoRoot '.venv' }
    if (Test-Path $venvTarget) {
        Write-Host "Removing virtualenv at $venvTarget ..."
        Remove-Item -Recurse -Force $venvTarget
    } else {
        Write-Host "No virtualenv found at $venvTarget (skipping)."
    }
} elseif ($CondaExe) {
    $baseResolved = & $CondaExe info --base 2>$null
    if ($LASTEXITCODE -eq 0 -and $baseResolved) {
        $baseResolved = $baseResolved.Trim()
        $envPrefix    = Join-Path $baseResolved "envs\$EnvName"
        if (Test-Path $envPrefix) {
            Write-Host "Removing conda env '$EnvName' at $envPrefix ..."
            & $CondaExe env remove -n $EnvName -y
            if ($LASTEXITCODE -ne 0 -and (Test-Path $envPrefix)) {
                Write-Host "  [warn] 'conda env remove' failed; deleting directory directly."
                Remove-Item -Recurse -Force $envPrefix
            }
        } else {
            Write-Host "No conda env named '$EnvName' found under $baseResolved (skipping)."
        }
    } else {
        Write-Host "[warn] Could not determine conda base; skipping env removal."
    }
} else {
    Write-Host "[warn] conda not found on PATH; skipping env removal."
    Write-Host "       To remove it manually: conda env remove -n $EnvName -y"
}

# ── Remove launch config ───────────────────────────────────────────────
if (Test-Path $LaunchConf) {
    Remove-Item -Force $LaunchConf
    Write-Host "  removed $LaunchConf"
}

# ── Remove legacy launch config (pre-rename) ───────────────────────────
if (Test-Path $LegacyLaunchConf) {
    Remove-Item -Force $LegacyLaunchConf
    Write-Host "  removed legacy $LegacyLaunchConf"
}

# ── Legacy cleanup: only remove .\.venv if it isn't the active env ─────
$LegacyVenv = Join-Path $RepoRoot '.venv'
$activeVenvPath = ''
if ($EnvKind -eq 'venv') {
    $activeVenvPath = if ($VenvDir) { $VenvDir } else { $LegacyVenv }
}
if ((Test-Path $LegacyVenv) -and ($LegacyVenv -ne $activeVenvPath)) {
    Write-Host "Removing legacy virtualenv .\.venv ..."
    Remove-Item -Recurse -Force $LegacyVenv
}

# ── Remove Desktop shortcut ────────────────────────────────────────────
Write-Host "Removing Desktop shortcut ..."
$Shortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Copanion.lnk'
if (Test-Path $Shortcut) { Remove-Item -Force $Shortcut; Write-Host "  removed $Shortcut" }

# ── Remove legacy Desktop shortcut (pre-rename) ────────────────────────
$LegacyShortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'AI Agent.lnk'
if (Test-Path $LegacyShortcut) { Remove-Item -Force $LegacyShortcut; Write-Host "  removed legacy $LegacyShortcut" }

# ── Optional: purge data ───────────────────────────────────────────────
if ($PurgeData) {
    $Data = Join-Path $env:USERPROFILE '.copanion'
    if (Test-Path $Data) {
        Write-Host "Purging data directory $Data ..."
        Remove-Item -Recurse -Force $Data
    }
} else {
    Write-Host ""
    Write-Host "Your data and .env were preserved."
    Write-Host "To also delete them, re-run with:  .\windows\uninstall.ps1 -PurgeData"
}

Write-Host ""
Write-Host "Uninstall complete."
