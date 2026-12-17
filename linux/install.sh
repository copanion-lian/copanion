#!/usr/bin/env bash
# Copanion - Linux One-Shot Installer (conda-based)
#
# Usage:
#   bash linux/install.sh              # interactive
#   bash linux/install.sh --headless   # no prompts (edit .env yourself after)
#   bash linux/install.sh --skip-playwright
#   bash linux/install.sh --skip-shortcut
#   bash linux/install.sh --env-name my-copanion   # override conda env name
#
# What this does:
#   1. Finds conda (offers to install Miniconda if missing)
#   2. Creates/reuses a conda env (default name: copanion) with Python 3.11
#   3. Installs pip deps from requirements.txt + `pip install -e .` into that env
#   4. Installs Playwright Chromium
#   5. Copies .env.linux.example -> .env (if .env doesn't exist)
#   6. Prompts for APIKey vs EntraID auth and fills in .env
#   7. Creates a desktop entry at ~/.local/share/applications/copanion.desktop
#      (only if a GUI session is detected)

set -euo pipefail

# ── Option parsing ─────────────────────────────────────────────────────
HEADLESS=0
SKIP_PLAYWRIGHT=0
SKIP_SHORTCUT=0
ENV_NAME="copanion"
for arg in "$@"; do
    case "$arg" in
        --headless|--non-interactive) HEADLESS=1 ;;
        --skip-playwright) SKIP_PLAYWRIGHT=1 ;;
        --skip-shortcut) SKIP_SHORTCUT=1 ;;
        --env-name=*) ENV_NAME="${arg#*=}" ;;
        -h|--help)
            sed -n '2,14p' "$0"; exit 0 ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2 ;;
    esac
done

# ── Pretty printers ────────────────────────────────────────────────────
if [[ -t 1 ]]; then
    C_CYAN='\033[36m'; C_GREEN='\033[32m'; C_YELLOW='\033[33m'; C_RED='\033[31m'; C_DIM='\033[2m'; C_OFF='\033[0m'
else
    C_CYAN=; C_GREEN=; C_YELLOW=; C_RED=; C_DIM=; C_OFF=
fi
step() { printf "\n${C_CYAN}======================================================================${C_OFF}\n"; printf "${C_CYAN} %s${C_OFF}\n" "$1"; printf "${C_CYAN}======================================================================${C_OFF}\n"; }
ok()   { printf "  ${C_GREEN}[OK]${C_OFF}    %s\n" "$1"; }
info() { printf "  ${C_DIM}[info]  %s${C_OFF}\n" "$1"; }
warn() { printf "  ${C_YELLOW}[warn]  %s${C_OFF}\n" "$1"; }
fail() { printf "  ${C_RED}[FAIL]  %s${C_OFF}\n" "$1"; exit 1; }

# ── Resolve repo root (parent of this script) ──────────────────────────
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
REPO_ROOT="$( cd "$SCRIPT_DIR/.." && pwd )"
cd "$REPO_ROOT"
info "Repo root: $REPO_ROOT"
info "Conda env name: $ENV_NAME"

# ── Step 1: Find conda ─────────────────────────────────────────────────
step "Step 1 / 6 : Finding conda"

# Try (in order): $CONDA_EXE, `conda` on PATH, common install prefixes.
find_conda() {
    if [[ -n "${CONDA_EXE:-}" && -x "$CONDA_EXE" ]]; then
        echo "$CONDA_EXE"; return 0
    fi
    if command -v conda >/dev/null 2>&1; then
        command -v conda; return 0
    fi
    for prefix in \
        "$HOME/miniconda3" "$HOME/miniforge3" "$HOME/mambaforge" "$HOME/anaconda3" \
        "/opt/conda" "/opt/miniconda3" "/opt/anaconda3"; do
        if [[ -x "$prefix/bin/conda" ]]; then
            echo "$prefix/bin/conda"; return 0
        fi
    done
    return 1
}

bootstrap_miniconda() {
    info "Downloading Miniconda installer ..."
    local arch installer url dest
    arch="$(uname -m)"
    case "$arch" in
        x86_64)  installer="Miniconda3-latest-Linux-x86_64.sh" ;;
        aarch64|arm64) installer="Miniconda3-latest-Linux-aarch64.sh" ;;
        *) fail "Unsupported CPU architecture: $arch. Install Miniconda manually from https://docs.conda.io/en/latest/miniconda.html" ;;
    esac
    url="https://repo.anaconda.com/miniconda/$installer"
    dest="$HOME/$installer"

    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$dest"
    elif command -v wget >/dev/null 2>&1; then
        wget -q "$url" -O "$dest"
    else
        fail "Neither curl nor wget is available. Install one and re-run."
    fi

    info "Running Miniconda installer (silent) to $HOME/miniconda3 ..."
    bash "$dest" -b -p "$HOME/miniconda3"
    rm -f "$dest"
    ok "Miniconda installed at $HOME/miniconda3"
    info "Tip: run '$HOME/miniconda3/bin/conda init bash' later to get 'conda' in new shells."
}

if CONDA=$(find_conda); then
    ok "conda found: $CONDA ($($CONDA --version))"
else
    warn "conda not found."
    if [[ "$HEADLESS" -eq 0 ]]; then
        read -rp "  Install Miniconda to $HOME/miniconda3 now? [Y/n] " ans || ans=""
        if [[ -z "$ans" || "$ans" =~ ^[Yy]$ ]]; then
            bootstrap_miniconda
            CONDA=$(find_conda) || fail "Miniconda install claimed to succeed but 'conda' still not found."
        else
            fail "conda is required. Install it (https://docs.conda.io/en/latest/miniconda.html) and re-run."
        fi
    else
        # --headless contract: no prompts, do the obvious thing. The
        # bootstrap helper is fully scripted (silent installer at
        # $HOME/miniconda3); CI / Docker / cloud-init users want this
        # to "just work" rather than fail at step 1.
        info "--headless specified — auto-bootstrapping Miniconda silently."
        bootstrap_miniconda
        CONDA=$(find_conda) || fail "Miniconda install claimed to succeed but 'conda' still not found."
    fi
fi

# Resolve conda base prefix (where envs/ lives)
CONDA_BASE="$("$CONDA" info --base)"
[[ -n "$CONDA_BASE" && -d "$CONDA_BASE" ]] || fail "Could not resolve conda base directory."
info "Conda base: $CONDA_BASE"

# Anaconda's mid-2025 licensing change makes conda 25.x+ refuse any
# package operation against pkgs/main / pkgs/r until ToS is accepted.
# Accept silently on first install so `conda create` below doesn't
# fail with CondaToSNonInteractiveError. Tolerate older conda versions
# that don't recognize `tos accept` (the subcommand simply errors out).
for _channel in https://repo.anaconda.com/pkgs/main https://repo.anaconda.com/pkgs/r; do
    "$CONDA" tos accept --override-channels --channel "$_channel" >/dev/null 2>&1 || true
done

# ── Step 2: Create / reuse env ─────────────────────────────────────────
step "Step 2 / 6 : Creating conda env '$ENV_NAME' (Python 3.11)"

ENV_PREFIX="$CONDA_BASE/envs/$ENV_NAME"
if [[ -d "$ENV_PREFIX" ]]; then
    info "Existing conda env '$ENV_NAME' found at $ENV_PREFIX - reusing it"
else
    "$CONDA" create -n "$ENV_NAME" python=3.11 -y
    ok "Created conda env '$ENV_NAME' at $ENV_PREFIX"
fi

ENV_PY="$ENV_PREFIX/bin/python"
ENV_PIP="$ENV_PREFIX/bin/pip"
[[ -x "$ENV_PY" ]] || fail "Env python missing at $ENV_PY"

# ── Step 3: pip install ────────────────────────────────────────────────
step "Step 3 / 6 : Installing Python dependencies (this takes a few minutes)"

"$ENV_PY" -m pip install --upgrade pip setuptools wheel
"$ENV_PIP" install -r "$REPO_ROOT/requirements.txt"
"$ENV_PIP" install -e .
ok "Python dependencies installed into $ENV_NAME"

# ── Step 4: Playwright ─────────────────────────────────────────────────
if [[ "$SKIP_PLAYWRIGHT" -eq 0 ]]; then
    step "Step 4 / 6 : Installing Playwright Chromium browser"
    if command -v apt-get >/dev/null 2>&1 && [[ "$HEADLESS" -eq 0 ]]; then
        read -rp "  Run 'playwright install-deps chromium' (needs sudo to install system libs)? [y/N] " ans || ans="n"
        if [[ "$ans" =~ ^[Yy]$ ]]; then
            sudo "$ENV_PY" -m playwright install-deps chromium || warn "playwright install-deps failed (continuing)"
        fi
    fi
    if ! "$ENV_PY" -m playwright install chromium; then
        warn "playwright install failed - web browsing tools may not work."
        warn "Retry with:  $CONDA run -n $ENV_NAME playwright install chromium"
    else
        ok "Chromium installed"
    fi
else
    info "Skipping Playwright install (--skip-playwright)"
fi

# ── Step 5: .env ───────────────────────────────────────────────────────
step "Step 5 / 6 : Configuring .env"

ENV_FILE="$REPO_ROOT/.env"
ENV_TEMPLATE="$REPO_ROOT/.env.linux.example"
[[ -f "$ENV_TEMPLATE" ]] || ENV_TEMPLATE="$REPO_ROOT/.env.example"

# Helper: rewrite or append KEY=VALUE in .env.
set_env_var() {
    local key="$1" value="$2"
    local esc_value
    esc_value=$(printf '%s' "$value" | sed -e 's/[\/&|]/\\&/g')
    if grep -qE "^${key}=" "$ENV_FILE"; then
        sed -i.bak -E "s|^${key}=.*$|${key}=${esc_value}|" "$ENV_FILE"
        rm -f "${ENV_FILE}.bak"
    else
        [[ -s "$ENV_FILE" ]] && tail -c1 "$ENV_FILE" | read -r _ || echo >> "$ENV_FILE"
        printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"
    fi
}

if [[ -f "$ENV_FILE" ]]; then
    info ".env already exists - leaving it untouched"
else
    [[ -f "$ENV_TEMPLATE" ]] || fail "No .env template found (.env.linux.example or .env.example)"
    cp "$ENV_TEMPLATE" "$ENV_FILE"
    ok "Copied template -> .env"

    DEFAULT_DATA="$HOME/.copanion/data"
    mkdir -p "$DEFAULT_DATA"
    set_env_var FILE_BASE_PATH "$DEFAULT_DATA"
    ok "FILE_BASE_PATH set to $DEFAULT_DATA"
fi

# Persist the conda env name so the launcher can find it
LAUNCH_CONF="$REPO_ROOT/.copanion-launch.conf"
{
    echo "# Auto-generated by linux/install.sh - do not edit."
    echo "CONDA_ENV_NAME=$ENV_NAME"
    echo "CONDA_BASE=$CONDA_BASE"
} > "$LAUNCH_CONF"
ok "Wrote launcher config -> $LAUNCH_CONF"

# ── LLM auth mode (APIKey vs EntraID) ──────────────────────────────────
if [[ "$HEADLESS" -eq 0 ]]; then
    echo
    echo "  How do you want to authenticate to the LLM?"
    echo "    [1] APIKey   - Standard OpenAI, or Azure OpenAI with an API key"
    echo "    [2] EntraID  - Azure OpenAI with Entra ID (az login); common in corporate"
    echo "    [Enter] Skip - I'll edit .env myself"
    read -rp "  Choose [1/2/Enter]: " choice || choice=""

    case "$choice" in
    1)
        echo
        echo "  OpenAI key: https://platform.openai.com/api-keys"
        echo "  Azure OpenAI key: from the Azure Portal under your resource"
        read -rp "  Paste your API key: " key || key=""
        if [[ -n "$key" ]]; then
            set_env_var API_TYPE APIKey
            set_env_var OPENAI_API_KEY "$key"
            ok "API_TYPE=APIKey, API key saved"
            read -rp "  OPENAI_BASE_URL (Enter for https://api.openai.com/v1): " base_url || base_url=""
            [[ -n "$base_url" ]] && set_env_var OPENAI_BASE_URL "$base_url"
            read -rp "  OPENAI_MODEL (Enter for gpt-4o): " model || model=""
            [[ -n "$model" ]] && set_env_var OPENAI_MODEL "$model"
        else
            warn "No key entered. Edit .env manually before running the agent."
        fi
        ;;
    2)
        echo
        echo "  Entra ID (Azure AD) auth - no API key needed."
        echo "  You'll run 'az login' with your corporate account before each session."
        read -rp "  OPENAI_BASE_URL (e.g. https://<your-resource>.openai.azure.com/): " base_url || base_url=""
        if [[ -z "$base_url" ]]; then
            warn "OPENAI_BASE_URL is required for EntraID mode. Edit .env before running."
        else
            read -rp "  OPENAI_MODEL (your Azure deployment name, e.g. gpt-4o): " model || model=""
            read -rp "  AZURE_API_VERSION (Enter for 2024-12-01-preview): " api_ver || api_ver=""
            set_env_var API_TYPE EntraID
            set_env_var OPENAI_BASE_URL "$base_url"
            [[ -n "$model" ]] && set_env_var OPENAI_MODEL "$model"
            [[ -n "$api_ver" ]] && set_env_var AZURE_API_VERSION "$api_ver"
            # Placeholder so pydantic-settings doesn't trip.  Ignored in EntraID mode.
            set_env_var OPENAI_API_KEY not-used-in-entraid-mode
            ok "API_TYPE=EntraID, endpoint/model saved"
        fi

        "$ENV_PIP" install --quiet azure-identity && ok "azure-identity installed into $ENV_NAME" \
            || warn "Failed to install azure-identity - EntraID auth will not work"

        if command -v az >/dev/null 2>&1; then
            ok "Azure CLI available: $(command -v az)"
            if az account show --query 'user.name' -o tsv >/dev/null 2>&1; then
                ok "Already signed in to Azure as: $(az account show --query 'user.name' -o tsv)"
            else
                read -rp "  Run 'az login' now? [Y/n] " ans || ans=""
                if [[ -z "$ans" || "$ans" =~ ^[Yy]$ ]]; then
                    if az login; then ok "az login succeeded"
                    else warn "az login did not complete. Run it yourself before launching the agent."; fi
                fi
            fi
        else
            warn "Azure CLI ('az') not found."
            info "Install hints:"
            info "  Debian/Ubuntu:  curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash"
            info "  Fedora/RHEL:    sudo dnf install -y azure-cli"
            info "  Arch:           sudo pacman -S azure-cli"
            info "Then run 'az login' before launching the agent."
        fi
        ;;
    *)
        info "Skipped LLM auth setup. Edit .env manually before running the agent."
        info "  APIKey:   set API_TYPE=APIKey and OPENAI_API_KEY"
        info "  EntraID:  set API_TYPE=EntraID, OPENAI_BASE_URL, OPENAI_MODEL, then 'az login'"
        ;;
    esac
fi

# ── Step 6: Desktop entry (GUI sessions only) ──────────────────────────
if [[ "$SKIP_SHORTCUT" -eq 0 ]]; then
    step "Step 6 / 6 : Creating desktop entry"
    if [[ -n "${XDG_CURRENT_DESKTOP:-}${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
        APPS_DIR="$HOME/.local/share/applications"
        mkdir -p "$APPS_DIR"
        DESKTOP_FILE="$APPS_DIR/copanion.desktop"
        cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=Copanion
Comment=Launch the Copanion web interface
Exec=$SCRIPT_DIR/launch.sh
Path=$REPO_ROOT
Icon=utilities-terminal
Terminal=true
Categories=Development;Utility;
EOF
        chmod +x "$DESKTOP_FILE"
        ok "Desktop entry: $DESKTOP_FILE"
        command -v update-desktop-database >/dev/null 2>&1 && \
            update-desktop-database "$APPS_DIR" 2>/dev/null || true
    else
        info "No GUI session detected - skipping desktop entry."
        info "To launch:  $SCRIPT_DIR/launch.sh"
    fi
else
    info "Skipping desktop entry (--skip-shortcut)"
fi

# ── Done ───────────────────────────────────────────────────────────────
printf "\n${C_GREEN}======================================================================${C_OFF}\n"
printf "${C_GREEN} Copanion installed successfully!${C_OFF}\n"
printf "${C_GREEN}======================================================================${C_OFF}\n\n"
echo "  Conda env:  $ENV_NAME  (at $ENV_PREFIX)"
echo "  Activate it yourself with:  conda activate $ENV_NAME"
echo
echo "  To start the agent:"
echo "    * Run:  $SCRIPT_DIR/launch.sh"
echo "    * Or use the 'Copanion' entry in your application launcher"
echo
echo "  The Web UI will open at:"
printf "    ${C_CYAN}http://localhost:8000${C_OFF}\n"
echo
echo "  To change settings, edit:  $REPO_ROOT/.env"
echo

if [[ "$HEADLESS" -eq 0 ]]; then
    read -rp "Launch Copanion now? [Y/n] " ans || ans=""
    if [[ -z "$ans" || "$ans" =~ ^[Yy]$ ]]; then
        exec "$SCRIPT_DIR/launch.sh"
    fi
fi
