# ── Stage 1: Build stage ──────────────────────────────────────────────
FROM python:3.11-slim AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── Stage 2: Runtime stage ────────────────────────────────────────────
FROM python:3.11-slim

LABEL maintainer="Copanion Team"
LABEL description="Copanion - LLM-driven agentic loop for complex task automation"

WORKDIR /app

# Install runtime system dependencies:
#   - CJK fonts for Chinese screenshot support
#   - LaTeX for auto-research paper compilation
#   - Azure CLI for Entra ID authentication
#   - Misc utilities
RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-noto-cjk fonts-wqy-zenhei fonts-wqy-microhei \
    texlive-latex-base texlive-latex-extra texlive-bibtex-extra biber \
    curl ca-certificates gnupg lsb-release \
    && fc-cache -fv \
    && curl -sL https://aka.ms/InstallAzureCLIDeb | bash \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages from builder
COPY --from=builder /install /usr/local

# Install Playwright browsers (chromium only)
RUN playwright install --with-deps chromium

# Copy only the application inputs allowed by .dockerignore.
COPY . .

# Install the package itself (editable-style, source in src/)
RUN pip install --no-cache-dir -e . && \
    pip install --no-cache-dir azure-identity

# Create default data directory
RUN mkdir -p /data

# ── Default environment ──────────────────────────────────────────────
# Users should override via `docker run --env-file .env` or `-e KEY=VAL`
ENV FILE_BASE_PATH=/data \
    API_HOST=0.0.0.0 \
    API_PORT=8000 \
    BROWSER_HEADLESS=true \
    PYTHONUNBUFFERED=1

EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/docs || exit 1

# Default: start the Gateway (multi-user mode, spawns per-user workers)
CMD ["python", "-m", "copanion.gateway"]
