# Windows install scripts

Drop-in helpers to run the Copanion as a personal assistant on a Windows PC. Defaults to **conda**, with an automatic fallback to a plain `python -m venv` when conda isn't available (or its silent installer is blocked, e.g. on WDAC / Application Control machines).

| File | Purpose |
| --- | --- |
| [`install.ps1`](install.ps1) | One-click installer: env (conda or venv) + pip deps + Playwright + `.env` + Desktop shortcut |
| [`launch.bat`](launch.bat)   | Double-click launcher: starts the API server and opens the Web UI in your browser |
| [`uninstall.ps1`](uninstall.ps1) | Removes whichever env was created and the Desktop shortcut (data preserved unless `-PurgeData`) |

## Quick install

Open PowerShell, then:

```powershell
# 1. Get the repo (or download the ZIP from GitHub and extract)
git clone https://github.com/research-release/copanion.git
cd copanion

# 2. Run the installer (handles env, deps, Playwright, .env, shortcut)
powershell -ExecutionPolicy Bypass -File .\windows\install.ps1
```

Then double-click the **"Copanion"** shortcut on your Desktop, or run `.\windows\launch.bat`.

### Environment strategy

`install.ps1 -EnvStrategy <auto|conda|venv>` (default `auto`):

| Strategy | Behaviour |
| --- | --- |
| `auto`  | Try conda first (offer to install Miniconda via winget if missing). If conda fails — including the common case where the Miniconda silent installer is blocked by Application Control / WDAC — fall back to `python -m venv .venv` using your system Python. |
| `conda` | Force conda; abort if it can't be installed. |
| `venv`  | Skip conda entirely; create `<repo>\.venv` using the system Python (3.10+; 3.11 recommended). |

The chosen env is recorded in `.copanion-launch.conf` (`ENV_KIND=conda` or `ENV_KIND=venv`, plus `ENV_PYTHON=...`) so `launch.bat` can pick the right interpreter automatically.

> No `pip install copanion` from PyPI yet — clone or download this repo.

---

## Launching the agent after install

You have three equivalent ways to start it. All three end up running the same FastAPI server (Web UI + REST + WebSocket).

### A. Web UI — Desktop shortcut or `launch.bat`

```powershell
.\windows\launch.bat
```

Or double-click the **Copanion** shortcut on your Desktop. A console window opens, your default browser opens to <http://localhost:8000>, and you chat in the page. Close the console (or `Ctrl+C`) to stop the server.

### B. Web UI — `copanion serve`

The installer registers an `copanion` console script. Activate the env first so it's on PATH:

```powershell
# Conda install
conda activate copanion
cd <repo-root>           # important — see "Working directory" below
copanion serve           # = python -m copanion.main --api

# Venv install
.\.venv\Scripts\Activate.ps1
cd <repo-root>
copanion serve
```

Or call the shim directly without activation:

```powershell
cd <repo-root>
.\.venv\Scripts\copanion.exe serve                    # venv install
<conda-base>\envs\copanion\Scripts\copanion.exe serve  # conda install
```

### C. CLI / REPL mode — `copanion chat`

For an interactive terminal experience (no browser):

```powershell
conda activate copanion     # or .\.venv\Scripts\Activate.ps1
cd <repo-root>
copanion chat               # interactive REPL
copanion chat "summarize today's headlines"   # one-shot prompt then continue
```

Inside the REPL: `/help`, `/tools`, `/skills`, `/history`, `/clear`, `/exit`. Other useful subcommands:

```powershell
copanion run "find all .py files larger than 50 KB"   # one-shot, no REPL
copanion scheduler                                    # run only the scheduler
copanion version
```

### Configuration and working directory

Copanion checks `COPANION_ENV_FILE` first, then `.env` in the current directory,
the user configuration directories, and the editable installation's source
directory. You can therefore launch an editable installation from another
directory. Process environment values override the selected `.env` file.

Relative storage paths still depend on the launch directory. Use an absolute
`FILE_BASE_PATH` to share the same stored sessions across launch locations.
`launch.bat` and the Desktop shortcut switch to the repository root automatically.

To select a configuration explicitly in PowerShell:

```powershell
$env:COPANION_ENV_FILE = 'D:\path\to\copanion\.env'
copanion serve
```

See [Model connections](../docs/usage/model-connections.md) for provider settings
and [Configuration](../docs/configuration.md) for precedence and storage.

---

For shared setup, configuration, and troubleshooting, see
[`../QUICKSTART.md`](../QUICKSTART.md) and
[`../docs/configuration.md`](../docs/configuration.md).

