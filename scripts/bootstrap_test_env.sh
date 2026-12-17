#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MANAGER="uv"
ENV_NAME="copanion-tests"

usage() {
    cat <<'EOF'
Usage: bash scripts/bootstrap_test_env.sh [--manager uv|conda] [--env-name NAME]

Creates or updates a development/test environment, installs the matching
Playwright Chromium payload, and verifies imports, app creation, and browser
launch. UV uses the repository .venv; Conda defaults to copanion-tests.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --manager)
            MANAGER="${2:?--manager requires uv or conda}"
            shift 2
            ;;
        --env-name)
            ENV_NAME="${2:?--env-name requires a value}"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

cd "$REPO_ROOT"

case "$MANAGER" in
    uv)
        command -v uv >/dev/null 2>&1 || {
            echo "uv is not installed. See https://docs.astral.sh/uv/getting-started/installation/" >&2
            exit 1
        }
        uv sync --extra dev
        ENV_PY="$REPO_ROOT/.venv/bin/python"
        ACTIVATE_HINT="source .venv/bin/activate"
        ;;
    conda)
        command -v conda >/dev/null 2>&1 || {
            echo "conda is not installed." >&2
            exit 1
        }
        CONDA_BASE="$(conda info --base)"
        ENV_PREFIX="$CONDA_BASE/envs/$ENV_NAME"
        if [[ ! -x "$ENV_PREFIX/bin/python" ]]; then
            conda create -n "$ENV_NAME" python=3.11 -y
        fi
        ENV_PY="$ENV_PREFIX/bin/python"
        "$ENV_PY" -m pip install --upgrade pip setuptools wheel
        "$ENV_PY" -m pip install -e "$REPO_ROOT[dev]"
        ACTIVATE_HINT="conda activate $ENV_NAME"
        ;;
    *)
        echo "Unsupported manager: $MANAGER (expected uv or conda)" >&2
        exit 2
        ;;
esac

"$ENV_PY" -m playwright install chromium
"$ENV_PY" -m copanion.system_deps --skip-fonts
"$ENV_PY" - <<'PY'
from copanion.api.server import create_app

app = create_app()
if not app.routes:
    raise SystemExit("Copanion app was created without routes")
print(f"OK   Copanion app: {len(app.routes)} routes")
PY
if [[ "$MANAGER" == "uv" ]]; then
    uv pip check --python "$ENV_PY"
else
    "$ENV_PY" -m pip check
fi

echo
echo "Test environment is ready."
echo "Activate it with: $ACTIVATE_HINT"
echo "Run tests with:  python -m pytest -m 'not e2e and not integration' -q"
