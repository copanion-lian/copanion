#!/usr/bin/env bash
# Copanion - Linux launcher
#
# Starts the API server and opens the Web UI in your default browser.
# Press Ctrl+C in this terminal to stop the server.

set -euo pipefail

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
REPO_ROOT="$( cd "$SCRIPT_DIR/.." && pwd )"
LAUNCH_CONF="$REPO_ROOT/.copanion-launch.conf"

# ── Resolve the conda env's Python ─────────────────────────────────────
# install.sh writes .copanion-launch.conf with CONDA_ENV_NAME + CONDA_BASE.
# We use the env's interpreter directly — no `conda activate` needed.
if [[ ! -f "$LAUNCH_CONF" ]]; then
    echo
    echo "[ERROR] Launch config not found: $LAUNCH_CONF"
    echo "        Run the installer first:"
    echo "            bash $SCRIPT_DIR/install.sh"
    echo
    exit 1
fi

# shellcheck disable=SC1090
source "$LAUNCH_CONF"

CONDA_ENV_NAME="${CONDA_ENV_NAME:-copanion}"
CONDA_BASE="${CONDA_BASE:-}"

if [[ -z "$CONDA_BASE" || ! -d "$CONDA_BASE" ]]; then
    echo
    echo "[ERROR] CONDA_BASE is missing or invalid in $LAUNCH_CONF"
    echo "        Re-run:  bash $SCRIPT_DIR/install.sh"
    echo
    exit 1
fi

ENV_PY="$CONDA_BASE/envs/$CONDA_ENV_NAME/bin/python"

if [[ ! -x "$ENV_PY" ]]; then
    echo
    echo "[ERROR] Conda env '$CONDA_ENV_NAME' not found at $CONDA_BASE/envs/$CONDA_ENV_NAME"
    echo "        Re-run the installer:"
    echo "            bash $SCRIPT_DIR/install.sh"
    echo
    exit 1
fi

cd "$REPO_ROOT"

# ── If API_TYPE=EntraID, make sure the user is signed in to Azure ──────
if [[ -f "$REPO_ROOT/.env" ]]; then
    # Read API_TYPE from .env (strip inline comments, whitespace, CR)
    API_TYPE_VAL=$(
        awk -F= '
            /^[[:space:]]*API_TYPE[[:space:]]*=/ {
                sub(/^[[:space:]]*API_TYPE[[:space:]]*=[[:space:]]*/, "")
                sub(/[[:space:]]*#.*$/, "")
                sub(/[[:space:]]+$/, "")
                gsub(/\r/, "")
                print
                exit
            }
        ' "$REPO_ROOT/.env" 2>/dev/null || true
    )
else
    API_TYPE_VAL=""
fi

if [[ "${API_TYPE_VAL,,}" == "entraid" ]]; then
    if ! command -v az >/dev/null 2>&1; then
        echo
        echo "[WARN] API_TYPE=EntraID but 'az' command was not found."
        echo "       Install the Azure CLI:"
        echo "         Debian/Ubuntu:  curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash"
        echo "         Fedora/RHEL:    sudo dnf install -y azure-cli"
        echo
    elif ! az account show >/dev/null 2>&1; then
        echo
        echo "  API_TYPE=EntraID requires an Azure login."
        echo "  Launching 'az login' ..."
        echo
        if ! az login; then
            echo
            echo "[ERROR] az login failed. The agent cannot authenticate."
            echo
            exit 1
        fi
    fi
fi

echo
echo "======================================================================"
echo " Starting Copanion ..."
echo "======================================================================"
echo
echo "  Conda env:           $CONDA_ENV_NAME  ($CONDA_BASE/envs/$CONDA_ENV_NAME)"
echo "  Web UI will open at: http://localhost:8000"
echo "  Press Ctrl+C here to stop the server."
echo

# --api           : start FastAPI server (Web UI + REST + WebSocket)
# --host 127.0.0.1: localhost-only (safer on a personal machine)
# --open-browser  : auto-open default browser once the server is ready
exec "$ENV_PY" -m copanion.main --api --host 127.0.0.1 --open-browser "$@"
