# Copanion - Windows One-Click Installer (conda)
#
# Usage (recommended):
#   Right-click install.ps1 -> "Run with PowerShell"
#
# Or from a PowerShell prompt:
#   powershell -ExecutionPolicy Bypass -File .\windows\install.ps1
#
# What this does:
#   1. Locates conda (installs Miniconda via winget if missing)
#   2. Creates a named conda env `copanion` with Python 3.11
#   3. Installs pip dependencies from requirements.txt
#   4. Installs Playwright Chromium browser
#   5. Copies .env.windows.example -> .env (if .env doesn't already exist)
#   6. Prompts for APIKey or EntraID auth and writes it to .env
#   7. Writes .copanion-launch.conf so launch.bat can find the env
#   8. Creates a Desktop shortcut that launches the Web UI

[CmdletBinding()]
param(
    [switch]$SkipPlaywright,
    [switch]$SkipShortcut,
    [switch]$NonInteractive,
    [string]$EnvName = 'copanion',
    # Force a specific env strategy. Default 'auto' tries conda first
    # and falls back to venv if conda is unavailable or its silent
    # installer fails (common on WDAC-locked corporate machines where
    # the bundled `_conda.exe` PyInstaller extract is blocked).
    [ValidateSet('auto','conda','venv')]
    [string]$EnvStrategy = 'auto'
)

$ErrorActionPreference = 'Stop'

function Write-Step([string]$msg) {
    Write-Host ""
    Write-Host ("=" * 70) -ForegroundColor Cyan
    Write-Host " $msg" -ForegroundColor Cyan
    Write-Host ("=" * 70) -ForegroundColor Cyan
}

function Write-Ok([string]$msg)   { Write-Host "  [OK]    $msg" -ForegroundColor Green }
function Write-Info([string]$msg) { Write-Host "  [info]  $msg" -ForegroundColor Gray }
function Write-Warn([string]$msg) { Write-Host "  [warn]  $msg" -ForegroundColor Yellow }
function Write-Err([string]$msg)  { Write-Host "  [FAIL]  $msg" -ForegroundColor Red }

function Refresh-Path {
    $env:Path = [System.Environment]::GetEnvironmentVariable('Path','Machine') + ';' +
                [System.Environment]::GetEnvironmentVariable('Path','User')
}

# ── Resolve repo root (parent of this script's directory) ───────────────
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot  = Split-Path -Parent $ScriptDir
Set-Location $RepoRoot
Write-Info "Repo root: $RepoRoot"

# ── Step 1: Resolve a Python environment ───────────────────────────────
# Strategy:
#   * 'conda'  → must succeed via conda
#   * 'venv'   → must succeed via system python -m venv
#   * 'auto'   → try conda first, fall back to venv on any failure
#                (this is the default and the most user-friendly path
#                on machines where conda's silent installer is blocked,
#                e.g. WDAC / Application Control policies that deny
#                LoadLibrary on `_conda.exe`'s PyInstaller bundle)
Write-Step "Step 1 / 7 : Resolving Python environment (strategy=$EnvStrategy)"

# Globals populated by whichever branch wins; used by later steps + launch config.
$EnvKind   = $null    # 'conda' | 'venv'
$EnvPrefix = $null    # conda env prefix or path-to-.venv
$EnvPy     = $null    # python.exe inside the env
$EnvPip    = $null    # pip.exe inside the env (conda) or fallback to "$EnvPy -m pip"
$CondaExe  = $null
$CondaBase = $null

function Try-SetupConda {
    # Attempt the full conda path (locate, install, accept ToS, create env).
    # Returns $true on success and populates the script-scoped env vars,
    # or $false on any failure (caller decides whether to fall back).
    #
    # NOTE: External commands (winget, conda) write to the success
    # stream by default. In a PowerShell function any uncaptured
    # success-stream output becomes part of the return value, which
    # would turn `return $false` into `@(<lines...>, $false)` and
    # break `-not (Try-SetupConda)` callers. We pipe everything noisy
    # to `Out-Host` so it still appears for the user but never leaks
    # into the function's return value.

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
            "$env:USERPROFILE\AppData\Local\Continuum\miniconda3\Scripts\conda.exe",
            "$env:ProgramData\miniconda3\Scripts\conda.exe",
            "$env:ProgramData\anaconda3\Scripts\conda.exe",
            "C:\ProgramData\miniconda3\Scripts\conda.exe",
            "C:\ProgramData\anaconda3\Scripts\conda.exe"
        )
        foreach ($c in $candidates) { if (Test-Path $c) { return $c } }
        return $null
    }

    $script:CondaExe = Find-Conda
    if (-not $script:CondaExe) {
        Write-Warn "conda was not found on this machine."
        $shouldInstall = $false
        if ($NonInteractive) {
            Write-Info "-NonInteractive specified - auto-installing Miniconda via winget."
            $shouldInstall = $true
        } else {
            $ans = Read-Host "Install Miniconda now via winget? [Y/n]"
            $shouldInstall = ($ans -eq '' -or $ans -match '^[Yy]')
        }
        if ($shouldInstall) {
            Write-Info "Running: winget install -e --id Anaconda.Miniconda3"
            winget install -e --id Anaconda.Miniconda3 --accept-source-agreements --accept-package-agreements | Out-Host
            $wingetExit = $LASTEXITCODE
            Refresh-Path
            $script:CondaExe = Find-Conda
            if (-not $script:CondaExe) {
                Write-Warn "Miniconda silent install failed (winget exit=$wingetExit)."
                Write-Warn "This often means Application Control / WDAC blocked the bundled '_conda.exe' extractor."
                # Best-effort cleanup of partial install dir so a venv fallback isn't confused later
                $partial = "$env:USERPROFILE\AppData\Local\miniconda3"
                if (Test-Path $partial) {
                    Remove-Item -Recurse -Force $partial -ErrorAction SilentlyContinue
                }
                return $false
            }
        } else {
            return $false
        }
    }
    Write-Ok "conda: $script:CondaExe"

    $base = & $script:CondaExe info --base 2>$null
    if (-not $base -or $LASTEXITCODE -ne 0) {
        Write-Warn "Could not determine conda base directory."
        return $false
    }
    $script:CondaBase = $base.Trim()
    Write-Info "conda base: $script:CondaBase"

    # Anaconda's mid-2025 ToS gate
    foreach ($channel in @('https://repo.anaconda.com/pkgs/main', 'https://repo.anaconda.com/pkgs/r')) {
        & $script:CondaExe tos accept --override-channels --channel $channel 2>$null | Out-Null
    }

    Write-Info "Creating conda env '$EnvName' (Python 3.11) ..."
    $prefix = Join-Path $script:CondaBase "envs\$EnvName"
    if (Test-Path $prefix) {
        Write-Info "Existing conda env '$EnvName' found at $prefix - reusing it"
    } else {
        & $script:CondaExe create -n $EnvName python=3.11 -y | Out-Host
        if ($LASTEXITCODE -ne 0) {
            Write-Warn "conda create failed."
            return $false
        }
        Write-Ok "Created conda env at $prefix"
    }

    $py  = Join-Path $prefix 'python.exe'
    $pip = Join-Path $prefix 'Scripts\pip.exe'
    if (-not (Test-Path $py))  { Write-Warn "Env python not found at $py";  return $false }
    if (-not (Test-Path $pip)) { Write-Warn "Env pip not found at $pip"; return $false }

    $script:EnvKind   = 'conda'
    $script:EnvPrefix = $prefix
    $script:EnvPy     = $py
    $script:EnvPip    = $pip
    return $true
}

function Try-SetupVenv {
    # Build a self-contained venv at <repo>/.venv using the system python.
    # pyproject.toml says requires-python = ">=3.9", so any modern python works.
    # As with Try-SetupConda, all external-command output is sent to
    # Out-Host so it doesn't pollute the function's return value.

    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $py) {
        $py = (Get-Command py -ErrorAction SilentlyContinue).Source
        if ($py) {
            # `py` is the launcher; resolve to a real interpreter
            $resolved = & py -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $resolved) { $py = $resolved.Trim() }
        }
    }
    if (-not $py) {
        Write-Err "No system Python found on PATH. Install Python 3.9+ from https://www.python.org/downloads/"
        Write-Err "or via:  winget install -e --id Python.Python.3.12"
        return $false
    }
    Write-Info "System python: $py"

    $venvDir = Join-Path $RepoRoot '.venv'
    $venvPy  = Join-Path $venvDir 'Scripts\python.exe'
    if (Test-Path $venvPy) {
        Write-Info "Existing venv found at $venvDir - reusing it"
    } else {
        Write-Info "Creating venv at $venvDir ..."
        & $py -m venv $venvDir | Out-Host
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) {
            Write-Warn "python -m venv failed."
            return $false
        }
        Write-Ok "Created venv at $venvDir"
    }

    $script:EnvKind   = 'venv'
    $script:EnvPrefix = $venvDir
    $script:EnvPy     = $venvPy
    $script:EnvPip    = Join-Path $venvDir 'Scripts\pip.exe'
    return $true
}

switch ($EnvStrategy) {
    'conda' {
        if (-not (Try-SetupConda)) {
            Write-Err "Conda setup failed and -EnvStrategy=conda forbids fallback."
            Write-Err "Re-run with -EnvStrategy auto (or venv) to use a plain venv instead."
            exit 1
        }
    }
    'venv' {
        if (-not (Try-SetupVenv)) { exit 1 }
    }
    default {
        # auto: prefer conda, fall back to venv
        if (-not (Try-SetupConda)) {
            Write-Warn "Falling back to a plain virtualenv at <repo>\.venv"
            if (-not (Try-SetupVenv)) {
                Write-Err "Both conda and venv setup failed. Cannot continue."
                exit 1
            }
        }
    }
}

Write-Ok "Environment ready (kind=$EnvKind, python=$EnvPy)"

# ── Step 2: (now folded into Step 1) ───────────────────────────────────
# Kept the step heading so the user-visible numbering stays consistent.
Write-Step "Step 2 / 7 : Python environment selected"
Write-Info "kind:   $EnvKind"
Write-Info "prefix: $EnvPrefix"
Write-Info "python: $EnvPy"

# ── Step 3: pip install ────────────────────────────────────────────────
Write-Step "Step 3 / 7 : Installing Python dependencies (this takes a few minutes)"

& $EnvPy -m pip install --upgrade pip setuptools wheel
if ($LASTEXITCODE -ne 0) { Write-Err "pip upgrade failed"; exit 1 }

& $EnvPy -m pip install -r (Join-Path $RepoRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Write-Err "pip install -r requirements.txt failed"; exit 1 }

# Install the package itself so `python -m copanion.main` resolves
& $EnvPy -m pip install -e .
if ($LASTEXITCODE -ne 0) { Write-Err "pip install -e . failed"; exit 1 }
Write-Ok "Python dependencies installed"

# ── Step 4: Playwright browser ─────────────────────────────────────────
if (-not $SkipPlaywright) {
    Write-Step "Step 4 / 7 : Installing Playwright Chromium browser"
    & $EnvPy -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        Write-Warn "playwright install failed - web browsing tools may not work."
        Write-Warn "You can retry later with:  `"$EnvPy`" -m playwright install chromium"
    } else {
        Write-Ok "Chromium installed"
    }
} else {
    Write-Info "Skipping Playwright install (--SkipPlaywright)"
}

# ── Step 5: .env setup ─────────────────────────────────────────────────
Write-Step "Step 5 / 7 : Configuring .env"

$EnvFile     = Join-Path $RepoRoot '.env'
$EnvTemplate = Join-Path $RepoRoot '.env.windows.example'
if (-not (Test-Path $EnvTemplate)) {
    # Fall back to the generic template
    $EnvTemplate = Join-Path $RepoRoot '.env.example'
}

if (Test-Path $EnvFile) {
    Write-Info ".env already exists - leaving it untouched"
} else {
    if (-not (Test-Path $EnvTemplate)) {
        Write-Err "No .env template found (.env.windows.example or .env.example)"
        exit 1
    }
    Copy-Item $EnvTemplate $EnvFile
    Write-Ok "Copied template -> .env"

    # Substitute FILE_BASE_PATH with a Windows-friendly default.
    # PowerShell's -replace replacement string treats `$` specially
    # (e.g. `$0`, `$&`, `$1`) but NOT `\` — earlier versions doubled
    # the backslashes, which produced literal `\\` in the .env file
    # since python-dotenv parses unquoted values without de-escaping.
    $DefaultData = Join-Path $env:USERPROFILE '.copanion\data'
    $content = Get-Content $EnvFile -Raw
    $content = $content -replace '(?m)^FILE_BASE_PATH=.*$', "FILE_BASE_PATH=$DefaultData"
    Set-Content -Path $EnvFile -Value $content -Encoding UTF8
    Write-Ok "FILE_BASE_PATH set to $DefaultData"

    if (-not (Test-Path $DefaultData)) {
        New-Item -ItemType Directory -Path $DefaultData -Force | Out-Null
        Write-Ok "Created data directory $DefaultData"
    }
}

# ── Helper: rewrite or append a .env KEY=VALUE line ────────────────────
function Set-EnvVar {
    param(
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Value
    )
    $text = Get-Content $EnvFile -Raw
    $pattern = "(?m)^$([regex]::Escape($Key))=.*$"
    if ($text -match $pattern) {
        $text = [regex]::Replace($text, $pattern, "$Key=$Value")
    } else {
        if ($text -and -not $text.EndsWith("`n")) { $text += "`n" }
        $text += "$Key=$Value`n"
    }
    Set-Content -Path $EnvFile -Value $text -Encoding UTF8
}

# ── LLM auth configuration (APIKey vs EntraID) ─────────────────────────
if (-not $NonInteractive) {
    Write-Host ""
    Write-Host "  How do you want to authenticate to the LLM?" -ForegroundColor Yellow
    Write-Host "    [1] APIKey    - Standard OpenAI, or Azure OpenAI with an API key"
    Write-Host "    [2] EntraID   - Azure OpenAI with Entra ID (az login); common in corporate setups"
    Write-Host "    [Enter] Skip  - I'll edit .env myself"
    $choice = Read-Host "  Choose [1/2/Enter]"

    switch ($choice) {
        '1' {
            # ── APIKey flow ────────────────────────────────────────────
            Write-Host ""
            Write-Host "  Standard OpenAI key: https://platform.openai.com/api-keys" -ForegroundColor Gray
            Write-Host "  Azure OpenAI API key: from the Azure Portal under your resource" -ForegroundColor Gray
            $key = Read-Host "  Paste your API key"
            if ($key -and $key.Trim().Length -gt 0) {
                Set-EnvVar 'API_TYPE'       'APIKey'
                Set-EnvVar 'OPENAI_API_KEY' $key.Trim()
                Write-Ok "API_TYPE=APIKey, API key saved to .env"

                $baseUrl = Read-Host "  OPENAI_BASE_URL (Enter for https://api.openai.com/v1)"
                if ($baseUrl -and $baseUrl.Trim().Length -gt 0) {
                    Set-EnvVar 'OPENAI_BASE_URL' $baseUrl.Trim()
                }
                $model = Read-Host "  OPENAI_MODEL (Enter for gpt-4o)"
                if ($model -and $model.Trim().Length -gt 0) {
                    Set-EnvVar 'OPENAI_MODEL' $model.Trim()
                }
            } else {
                Write-Warn "No key entered. Edit .env manually before running the agent."
            }
        }

        '2' {
            # ── EntraID flow ───────────────────────────────────────────
            Write-Host ""
            Write-Host "  Entra ID (Azure AD) auth - no API key needed." -ForegroundColor Gray
            Write-Host "  You'll run 'az login' with your corporate account before each session." -ForegroundColor Gray

            # Required: base URL + model (deployment name)
            $baseUrl = Read-Host "  OPENAI_BASE_URL (e.g. https://<your-resource>.openai.azure.com/)"
            if (-not $baseUrl -or $baseUrl.Trim().Length -eq 0) {
                Write-Warn "OPENAI_BASE_URL is required for EntraID mode. Edit .env before running."
            } else {
                $model = Read-Host "  OPENAI_MODEL (your Azure deployment name, e.g. gpt-4o)"
                if (-not $model -or $model.Trim().Length -eq 0) {
                    Write-Warn "OPENAI_MODEL is required. Edit .env before running."
                }
                $apiVer = Read-Host "  AZURE_API_VERSION (Enter for 2024-12-01-preview)"

                Set-EnvVar 'API_TYPE'        'EntraID'
                Set-EnvVar 'OPENAI_BASE_URL' $baseUrl.Trim()
                if ($model -and $model.Trim().Length -gt 0) {
                    Set-EnvVar 'OPENAI_MODEL' $model.Trim()
                }
                if ($apiVer -and $apiVer.Trim().Length -gt 0) {
                    Set-EnvVar 'AZURE_API_VERSION' $apiVer.Trim()
                }
                # OPENAI_API_KEY is ignored in EntraID mode but pydantic-settings
                # still parses it; leave a placeholder so validators don't trip.
                Set-EnvVar 'OPENAI_API_KEY' 'not-used-in-entraid-mode'
                Write-Ok "API_TYPE=EntraID, endpoint/model saved to .env"
            }

            # Azure CLI check + optional install
            $azCmd = Get-Command az -ErrorAction SilentlyContinue
            if (-not $azCmd) {
                Write-Warn "Azure CLI not found (required for EntraID auth)."
                $ans = Read-Host "  Install Azure CLI now via winget? [Y/n]"
                if ($ans -eq '' -or $ans -match '^[Yy]') {
                    Write-Info "Running: winget install -e --id Microsoft.AzureCLI"
                    winget install -e --id Microsoft.AzureCLI --accept-source-agreements --accept-package-agreements
                    Refresh-Path
                    $azCmd = Get-Command az -ErrorAction SilentlyContinue
                }
            }

            # Install azure-identity into the active env (conda or venv)
            & $EnvPy -m pip install --quiet azure-identity
            if ($LASTEXITCODE -eq 0) {
                Write-Ok "azure-identity installed into $EnvKind env"
            } else {
                Write-Warn "Failed to install azure-identity - EntraID auth will not work until it's installed"
            }

            if ($azCmd) {
                Write-Ok "Azure CLI available: $($azCmd.Source)"
                # Check whether the user is already logged in
                $loggedIn = $false
                try {
                    $acct = & az account show --query 'user.name' -o tsv 2>$null
                    if ($LASTEXITCODE -eq 0 -and $acct) {
                        Write-Ok "Already signed in to Azure as: $acct"
                        $loggedIn = $true
                    }
                } catch { }

                if (-not $loggedIn) {
                    Write-Host ""
                    Write-Host "  You are not signed in to Azure yet." -ForegroundColor Yellow
                    $ans = Read-Host "  Run 'az login' now? [Y/n]"
                    if ($ans -eq '' -or $ans -match '^[Yy]') {
                        & az login
                        if ($LASTEXITCODE -eq 0) { Write-Ok "az login succeeded" }
                        else { Write-Warn "az login did not complete. Run it yourself before launching the agent." }
                    } else {
                        Write-Warn "Remember to run 'az login' in PowerShell before launching the agent."
                    }
                }
            } else {
                Write-Warn "Azure CLI still not available. Install it from https://aka.ms/installazurecliwindows"
                Write-Warn "Then run 'az login' before launching the agent."
            }
        }

        default {
            Write-Info "Skipped LLM auth setup. Edit .env manually before running the agent."
            Write-Info "  APIKey:   set API_TYPE=APIKey and OPENAI_API_KEY"
            Write-Info "  EntraID:  set API_TYPE=EntraID, OPENAI_BASE_URL, OPENAI_MODEL, then 'az login'"
        }
    }
}

# ── Step 6: Write launch config so launch.bat can find the env ─────────
Write-Step "Step 6 / 7 : Writing launch config"

$LaunchConf = Join-Path $RepoRoot '.copanion-launch.conf'
if ($EnvKind -eq 'conda') {
    $confLines = @(
        "ENV_KIND=conda",
        "CONDA_ENV_NAME=$EnvName",
        "CONDA_BASE=$CondaBase",
        "ENV_PYTHON=$EnvPy"
    )
} else {
    $confLines = @(
        "ENV_KIND=venv",
        "VENV_DIR=$EnvPrefix",
        "ENV_PYTHON=$EnvPy"
    )
}
Set-Content -Path $LaunchConf -Value $confLines -Encoding ASCII
Write-Ok "Wrote $LaunchConf (kind=$EnvKind)"

# ── Step 7: Desktop shortcut ───────────────────────────────────────────
if (-not $SkipShortcut) {
    Write-Step "Step 7 / 7 : Creating Desktop shortcut"
    try {
        $Desktop    = [Environment]::GetFolderPath('Desktop')
        $Shortcut   = Join-Path $Desktop 'Copanion.lnk'
        $LauncherBat = Join-Path $ScriptDir 'launch.bat'

        $wsh = New-Object -ComObject WScript.Shell
        $lnk = $wsh.CreateShortcut($Shortcut)
        $lnk.TargetPath       = $LauncherBat
        $lnk.WorkingDirectory = $RepoRoot
        $lnk.IconLocation     = "$env:SystemRoot\System32\shell32.dll,13"
        $lnk.Description      = 'Launch the Copanion web interface'
        $lnk.Save()
        Write-Ok "Shortcut created: $Shortcut"
    } catch {
        Write-Warn "Could not create Desktop shortcut: $_"
    }
} else {
    Write-Info "Skipping Desktop shortcut (--SkipShortcut)"
}

# ── Done ───────────────────────────────────────────────────────────────
Write-Host ""
Write-Host ("=" * 70) -ForegroundColor Green
Write-Host " Copanion installed successfully!" -ForegroundColor Green
Write-Host ("=" * 70) -ForegroundColor Green
Write-Host ""
if ($EnvKind -eq 'conda') {
    Write-Host "  Conda env: $EnvName  ($EnvPrefix)"
} else {
    Write-Host "  Virtualenv: $EnvPrefix"
    Write-Host "  (conda was unavailable or its installer failed; using a plain venv instead)"
}
Write-Host ""
Write-Host "  To start the agent:"
Write-Host "    * Double-click the 'Copanion' shortcut on your Desktop, OR"
Write-Host "    * Run:  .\windows\launch.bat"
Write-Host ""
Write-Host "  The Web UI will open in your default browser at:"
Write-Host "    http://localhost:8000" -ForegroundColor Cyan
Write-Host ""
Write-Host "  To change settings, edit:  .env"
Write-Host ""

if (-not $NonInteractive) {
    $ans = Read-Host "Launch Copanion now? [Y/n]"
    if ($ans -eq '' -or $ans -match '^[Yy]') {
        & (Join-Path $ScriptDir 'launch.bat')
    }
}
