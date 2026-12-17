#!/usr/bin/env bash
# Auto-research skill setup — installs non-pip dependencies.
# Called automatically by SkillExecutor on first skill activation.
# Failures here are logged but do NOT block skill activation.
set -euo pipefail

# ── Helper ──────────────────────────────────────────────────────────────────
log()  { echo "[auto-research setup] $*"; }
warn() { echo "[auto-research setup] WARNING: $*" >&2; }

# ── 1. TeX engine (tectonic preferred, pdflatex fallback) ──────────────────
install_tectonic_binary() {
    # Download pre-built tectonic binary into conda env or ~/.local/bin
    local dest
    if [[ -n "${CONDA_PREFIX:-}" ]]; then
        dest="$CONDA_PREFIX/bin/tectonic"
    else
        mkdir -p "$HOME/.local/bin"
        dest="$HOME/.local/bin/tectonic"
    fi

    local url="https://github.com/tectonic-typesetting/tectonic/releases/latest/download/tectonic-0.15.0-x86_64-unknown-linux-gnu.tar.gz"
    log "Downloading tectonic binary to $dest ..."
    if command -v curl &>/dev/null; then
        curl -fsSL "$url" | tar xz -C "$(dirname "$dest")" tectonic
    elif command -v wget &>/dev/null; then
        wget -qO- "$url" | tar xz -C "$(dirname "$dest")" tectonic
    else
        warn "Neither curl nor wget available; cannot download tectonic"
        return 1
    fi
    chmod +x "$dest"
    log "tectonic installed at $dest"
}

if command -v tectonic &>/dev/null; then
    log "tectonic already available: $(command -v tectonic)"
elif command -v xelatex &>/dev/null; then
    log "xelatex already available: $(command -v xelatex) — skipping tectonic install"
elif command -v pdflatex &>/dev/null; then
    log "pdflatex already available: $(command -v pdflatex) — skipping tectonic install"
else
    log "No TeX engine found. Attempting to install tectonic..."

    # Try 1: conda (if available)
    if command -v conda &>/dev/null; then
        log "Trying: conda install tectonic ..."
        if conda install -y -c conda-forge tectonic 2>/dev/null; then
            log "tectonic installed via conda"
        else
            warn "conda install tectonic failed; trying binary download"
            install_tectonic_binary || warn "Could not install tectonic. LaTeX compilation will be skipped."
        fi
    else
        install_tectonic_binary || warn "Could not install tectonic. LaTeX compilation will be skipped."
    fi
fi

# ── 2. CJK / Chinese TeX support ──────────────────────────────────────────
# If xelatex is missing but pdflatex exists, try to install texlive-xetex
# for CJK support. xelatex handles Chinese/Japanese/Korean natively via
# system fonts without needing ctex or CJK packages.
if ! command -v xelatex &>/dev/null && command -v pdflatex &>/dev/null; then
    log "xelatex not found (pdflatex present but cannot handle CJK). Trying to install..."
    if command -v apt-get &>/dev/null; then
        if sudo -n apt-get install -y texlive-xetex texlive-fonts-recommended 2>/dev/null; then
            log "texlive-xetex installed via apt-get"
        else
            warn "Cannot install texlive-xetex (no sudo or apt failed). CJK PDF compilation may fail."
        fi
    elif command -v conda &>/dev/null; then
        if conda install -y -c conda-forge texlive-core 2>/dev/null; then
            log "texlive-core installed via conda"
        else
            warn "Cannot install xelatex via conda. CJK PDF compilation may fail."
        fi
    else
        warn "No package manager available to install xelatex. CJK PDF compilation may fail."
    fi
fi

# ── 3. Fast repository search ─────────────────────────────────────────────
# Research skills use ripgrep for targeted source inspection. Derive the
# runtime environment from the parent Python process because CONDA_PREFIX may
# still name the shell's environment when Copanion is launched by absolute path.
runtime_prefix=""
if [[ -e "/proc/$PPID/exe" ]]; then
    runtime_python="$(readlink -f "/proc/$PPID/exe" 2>/dev/null || true)"
    if [[ "$(basename "$runtime_python")" == python* ]]; then
        runtime_prefix="$(dirname "$(dirname "$runtime_python")")"
    fi
fi
if [[ -z "$runtime_prefix" ]]; then
    runtime_prefix="${CONDA_PREFIX:-}"
fi

if command -v rg &>/dev/null; then
    log "ripgrep already available: $(command -v rg)"
elif [[ -n "$runtime_prefix" && -x "$runtime_prefix/bin/rg" ]]; then
    log "ripgrep already available: $runtime_prefix/bin/rg"
elif command -v conda &>/dev/null; then
    if [[ -n "$runtime_prefix" ]] && conda install -y -p "$runtime_prefix" -c conda-forge ripgrep 2>/dev/null; then
        log "ripgrep installed into $runtime_prefix"
    else
        warn "Could not install ripgrep; use grep/find fallbacks for repository search."
    fi
else
    warn "ripgrep is unavailable; use grep/find fallbacks for repository search."
fi

log "Setup complete."
