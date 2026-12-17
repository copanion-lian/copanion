#!/usr/bin/env bash
# Copanion - Linux uninstaller
#
# Removes:
#   - conda env `copanion` (or whatever .copanion-launch.conf points to)
#   - ./.copanion-launch.conf
#   - ~/.local/share/applications/copanion.desktop
#
# Preserves by default (your data + config):
#   - .env
#   - ~/.copanion         (memory, scheduler, logs, uploaded files)
#
# Pass --purge-data to also delete ~/.copanion.

set -euo pipefail

PURGE=0
for arg in "$@"; do
    case "$arg" in
        --purge-data) PURGE=1 ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
REPO_ROOT="$( cd "$SCRIPT_DIR/.." && pwd )"
LAUNCH_CONF="$REPO_ROOT/.copanion-launch.conf"

# ── Remove conda env (if we can find conda + a launch conf) ─────────────
ENV_NAME=""
CONDA_BASE=""
if [[ -f "$LAUNCH_CONF" ]]; then
    # shellcheck disable=SC1090
    source "$LAUNCH_CONF"
    ENV_NAME="${CONDA_ENV_NAME:-}"
fi

# Fall back to default env name if conf is missing
ENV_NAME="${ENV_NAME:-copanion}"

# Locate the conda binary
CONDA=""
if [[ -n "${CONDA_BASE:-}" && -x "$CONDA_BASE/bin/conda" ]]; then
    CONDA="$CONDA_BASE/bin/conda"
elif [[ -n "${CONDA_EXE:-}" && -x "$CONDA_EXE" ]]; then
    CONDA="$CONDA_EXE"
elif command -v conda >/dev/null 2>&1; then
    CONDA="$(command -v conda)"
else
    for p in "$HOME/miniconda3" "$HOME/miniforge3" "$HOME/mambaforge" "$HOME/anaconda3" "/opt/conda" "/opt/miniconda3" "/opt/anaconda3"; do
        if [[ -x "$p/bin/conda" ]]; then
            CONDA="$p/bin/conda"
            break
        fi
    done
fi

if [[ -n "$CONDA" ]]; then
    CONDA_BASE_RESOLVED="$("$CONDA" info --base 2>/dev/null || true)"
    ENV_PREFIX="${CONDA_BASE_RESOLVED:-${CONDA_BASE:-}}/envs/$ENV_NAME"
    if [[ -n "$CONDA_BASE_RESOLVED" && -d "$ENV_PREFIX" ]]; then
        echo "Removing conda env '$ENV_NAME' at $ENV_PREFIX ..."
        "$CONDA" env remove -n "$ENV_NAME" -y || {
            echo "[WARN] 'conda env remove' failed; deleting directory directly."
            rm -rf "$ENV_PREFIX"
        }
    else
        echo "No conda env named '$ENV_NAME' found under $CONDA_BASE_RESOLVED (skipping)."
    fi
else
    echo "[WARN] conda not found on PATH; skipping env removal."
    echo "       If you want to remove it manually: conda env remove -n $ENV_NAME -y"
fi

# ── Remove launch config ───────────────────────────────────────────────
if [[ -f "$LAUNCH_CONF" ]]; then
    rm -f "$LAUNCH_CONF"
    echo "  removed $LAUNCH_CONF"
fi

# ── Legacy cleanup: old venv path from a pre-conda install ─────────────
if [[ -d "$REPO_ROOT/.venv" ]]; then
    echo "Removing legacy virtualenv ./.venv ..."
    rm -rf "$REPO_ROOT/.venv"
fi

# ── Remove desktop entry ───────────────────────────────────────────────
DESKTOP="$HOME/.local/share/applications/copanion.desktop"
if [[ -f "$DESKTOP" ]]; then
    echo "Removing desktop entry ..."
    rm -f "$DESKTOP"
    echo "  removed $DESKTOP"
    command -v update-desktop-database >/dev/null 2>&1 && \
        update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
fi

# ── Optional: purge data ───────────────────────────────────────────────
if [[ "$PURGE" -eq 1 ]]; then
    DATA="$HOME/.copanion"
    if [[ -d "$DATA" ]]; then
        echo "Purging data directory $DATA ..."
        rm -rf "$DATA"
    fi
else
    echo
    echo "Your data and .env were preserved."
    echo "To also delete them, re-run with:  bash linux/uninstall.sh --purge-data"
fi

echo
echo "Uninstall complete."
