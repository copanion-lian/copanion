# Quick Start

Install Copanion, configure a model service, and start a conversation.
Use **Python 3.10+** (3.11 recommended). The same installation supports
terminal tasks, the WebUI, and the HTTP API.

## Install from PyPI

```bash
pip install copanion
python -m playwright install chromium
```

Then [configure a model service](#configure-a-model-service) in `~/.copanion/.env`.

## Install from source

```bash
git clone https://github.com/copanion-lian/copanion.git
cd copanion
```

Create and activate a virtual environment. On Linux or macOS:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

On Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

The Windows example selects Python 3.11; use another installed version if it
meets the minimum requirement. If script activation is blocked, run commands
with `.\.venv\Scripts\python.exe` instead of `python`.

Install Copanion and the browser used by its browser tools:

```bash
python -m pip install -e .
python -m playwright install chromium
```

The editable installation includes runtime dependencies. On Linux, if Playwright
reports missing system libraries, follow its platform instructions or run
`python -m playwright install --with-deps chromium` where you have permission to
install system packages.

Prefer an installer or container? See the [Windows installer](windows/README.md),
[Linux installer](linux/README.md), or [Docker guide](DOCKER_README.md).

## Configure a model service

Copy the configuration template:

```bash
cp .env.example .env
```

In PowerShell, use `Copy-Item .env.example .env`. Then edit `.env`:

```env
LLM_PROTOCOL=openai
API_TYPE=APIKey
OPENAI_BASE_URL=https://your-provider.example/v1
OPENAI_API_KEY=your-api-key
OPENAI_MODEL=your-model-id
OPENAI_USE_RESPONSES_API=false
```

Replace the placeholders with your provider's API base, credential, and model ID.
Choose an endpoint and model that support tool calling and streaming. The
`OPENAI_*` names configure the compatibility client and can be used with hosted
providers, gateways, and local model servers.

Vector memory also needs an embedding service. If your chat endpoint does not
provide embeddings, configure `MEMORY_EMBEDDING_BASE_URL` and
`MEMORY_EMBEDDING_MODEL`. Embedding authentication inherits `API_TYPE` and
`OPENAI_API_KEY`. If you want to start without vector memory, set
`MEMORY_ENABLED=false` and enable it after configuring embeddings.

See [Model connections](docs/usage/model-connections.md) for provider examples,
local servers, and connection checks. [Configuration](docs/configuration.md)
explains runtime settings and precedence. Keep credentials out of Git.

The source configuration stores data under `./data` relative to the launch
directory. Set an absolute `FILE_BASE_PATH` if you launch from different
directories. Optional search credentials and messaging channels can be configured
later. For images, choose a vision-capable model or set `IMAGE2TEXT_ENABLED=false`;
image generation requires its own compatible model configuration.

## Start a conversation

```bash
copanion chat
```

Ask a concrete task, for example:

> Inspect this repository and explain its architecture. Point out the main entry
> points and show me how the pieces connect.

Use a new session for an unrelated task:

```bash
copanion chat --new-session
```

Reopen a saved conversation with `copanion resume`, or use
`copanion resume --last` for the most recently updated session. Restoration
loads saved context and waits for your next instruction.

## Use the WebUI

```bash
copanion serve --host 127.0.0.1 --port 8000
```

Open [http://127.0.0.1:8000/chat](http://127.0.0.1:8000/chat).
The API schema is available at
[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

For a single task from the terminal:

```bash
copanion run --stream --new-session "Inspect this repository and explain its architecture."
```

If `copanion` is not on PATH, use the Python entry point from your environment:

```bash
python -m copanion.main --chat
python -m copanion.main --api --host 127.0.0.1 --port 8000
```

See [Running Copanion](docs/usage/running-copanion.md) for profiles, API examples,
multiple instances, and CLI options.

## Start a research study

In a fresh conversation, describe the research objective and available materials:

> Use auto-research to investigate [research question]. Use [data and code] and
> preserve [evaluation requirements]. Work within [available resources]. Deliver
> the implementation, experimental analysis, and a paper draft.

The [Auto Research guide](docs/usage/auto-research.md) explains the stages,
experimental evidence, research Memory, and live progress. The
[recommendation example](examples/recommendation/README.md) provides pinned
code, dataset preparation, baseline checks, and a concrete task prompt.

## Check the setup

From the repository root:

```bash
python scripts/check_llm_provider.py
python scripts/check_system_deps.py
```

The provider check requests model metadata. To send a small generation request,
use `python scripts/check_llm_provider.py --smoke`; this consumes model quota.
Some services restrict model listing, so use their catalog to confirm model IDs.
Text generation and embeddings are separate capabilities.

## Troubleshooting

| Problem | Check |
| --- | --- |
| `copanion` command not found | Activate the environment used for `python -m pip install -e .`, or use the Python entry point. |
| Authentication or unknown-model error | Confirm the API base, credential, model ID, and supported protocol using the provider guide. |
| Embedding request fails | Configure an embedding endpoint and model compatible with the inherited credentials, or disable vector memory while setting it up. |
| Browser executable or library missing | Run the Playwright install command; install the reported system dependencies on Linux. |
| Missing characters in screenshots | Install fonts for the required languages. On Debian/Ubuntu, `fonts-noto-cjk` covers CJK text. |
| Legacy Office files or OCR unavailable | Follow the optional-reader instructions in [Working with files](docs/usage/files.md). |
| Session or output files cannot be written | Check permissions on `FILE_BASE_PATH` and any explicitly configured storage paths. |

## Next steps

- [Auto Research](docs/usage/auto-research.md): run and follow a study.
- [Memory and experience](docs/usage/memory-and-experience.md): configure retained knowledge.
- [Skills](docs/usage/skills.md) and [MCP](docs/design/mcp.md): add capabilities.
- [Channels](docs/usage/channels/channels.md): connect messaging services.
- [Documentation index](docs/README.md): all user and developer guides.
