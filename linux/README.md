# Linux install scripts

One-command helpers to run the Copanion on a Linux machine (desktop or server). Uses **conda** for the Python environment.

| File | Purpose |
| --- | --- |
| [`install.sh`](install.sh) | One-shot installer: conda env `copanion` (Python 3.11) + pip deps + Playwright + `.env` + desktop entry |
| [`launch.sh`](launch.sh) | Starts the API server on `127.0.0.1:8000` and opens the Web UI in your default browser (checks `az login` first if `API_TYPE=EntraID`) |
| [`uninstall.sh`](uninstall.sh) | Removes the conda env and desktop entry (data preserved unless `--purge-data`) |

## Quick install

From the **repo root**:

```bash
# 1. Get the repo (or download the ZIP from GitHub and extract)
git clone https://github.com/research-release/copanion.git
cd copanion

# 2. Run the installer
bash linux/install.sh

# 3. Start the agent
bash linux/launch.sh
```

The installer creates a named conda env `copanion` with Python 3.11, installs Python deps + Playwright Chromium, copies `.env.linux.example → .env` with `FILE_BASE_PATH=~/.copanion/data`, and prompts for your LLM auth (APIKey or EntraID). If conda isn't installed, it offers to bootstrap Miniconda silently into `~/miniconda3`.

## Options

```bash
bash linux/install.sh --headless          # no prompts; edit .env yourself after
bash linux/install.sh --skip-playwright   # don't install Chromium
bash linux/install.sh --skip-shortcut     # don't create desktop entry
bash linux/install.sh --env-name=my-env   # use a different conda env name
```

## Prerequisites

- **conda** (Miniconda, Miniforge, Mambaforge, or Anaconda). If you don't have it, the installer can bootstrap Miniconda for you.
  - Manual install: https://docs.conda.io/projects/miniconda/en/latest/
- Internet access during install
- ~3 GB free disk (Miniconda + Python deps + Chromium)

**For EntraID auth (Azure OpenAI with `az login`):**
- Azure CLI (`az`): `curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash` on Debian/Ubuntu
- The installer runs `az login` for you and installs `azure-identity` into the conda env

**For CJK screenshots (Chinese/Japanese/Korean text):**
```bash
# Debian/Ubuntu
sudo apt-get install -y fonts-noto-cjk fonts-wqy-zenhei fonts-wqy-microhei
# Fedora/RHEL
sudo dnf install -y google-noto-sans-cjk-fonts google-noto-serif-cjk-fonts
```

## How the launcher finds the env

`install.sh` writes `./.copanion-launch.conf` at the repo root with two lines:

```
CONDA_ENV_NAME=copanion
CONDA_BASE=/home/you/miniconda3
```

`launch.sh` reads this file and invokes the env's Python directly (`$CONDA_BASE/envs/$CONDA_ENV_NAME/bin/python`) — no `conda activate` needed, so the launcher works from cron, systemd, or any non-interactive shell.

## Compared to manual installation

After creating and activating a virtual environment, the manual flow in
[`QUICKSTART.md`](../QUICKSTART.md) is:

```bash
python -m pip install -e .
python -m playwright install chromium
cp .env.example .env && vi .env
copanion serve
```

The installer does the same thing, plus: a conda env (so your system/base Python stays clean), auth-mode prompt, desktop entry, CRLF-safe `.env` editing, and a launcher that auto-refreshes your Azure session. Use the manual flow when you want full control; use `install.sh` when you want it to just work.

For shared setup concepts, see [`../QUICKSTART.md`](../QUICKSTART.md) and
[`../docs/configuration.md`](../docs/configuration.md) for `.env`, Entra ID,
data layout, and troubleshooting.
