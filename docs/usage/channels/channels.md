# Multi-Channel Messaging

Connect your AI agent to external messaging platforms so you can chat with it directly from **Feishu (飞书)** or **Microsoft Teams** — in addition to the existing CLI and Web UI.

## Overview

The multi-channel system acts as a **transport layer** between messaging platforms and the agent core. Each platform adapter (called a *channel*) converts platform-specific events into a unified `InboundMessage`, routes it through `Agent.run_events()` via `ChannelManager._run_agent_events()`, and sends the terminal response back through the originating platform.

```text
Feishu / Lark ─┐
               ├─ ChannelManager ─ Agent ─ Response to the originating channel
Microsoft Teams┘
```

### Key Properties

- **Session isolation** — Each DM and each group chat gets its own conversation context, so histories don't bleed across channels or chats.
- **Access control** — Per-channel policies (open, allowlist, pairing, disabled) control who can talk to the bot.
- **Text commands** — `/status`, `/reset`, `/new`, `/compact`, `/model`, `/help` work in every channel.
- **Long message chunking** — Responses exceeding the platform's limit are automatically split at paragraph / sentence boundaries.
- **Shared agent runtime** — Channels consume the same event stream as the CLI, API, ACP, scheduler, and Web UI while keeping per-chat context isolated.

## Quick Start

### 1. Install Dependencies

```bash
python -m pip install "lark-oapi>=1.4.0"      # Feishu SDK
python -m pip install "aiohttp>=3.9.0"        # HTTP server for Teams webhooks
```

These dependencies are already included in the standard source installation:

```bash
python -m pip install -e .
```

### 2. Enable Channels in `.env`

```bash
# Feishu
FEISHU_ENABLED=true
FEISHU_APP_ID=cli_xxxxxxxxxx
FEISHU_APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxx

# Microsoft Teams
TEAMS_ENABLED=true
TEAMS_APP_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
TEAMS_APP_SECRET=your_client_secret_value
```

### 3. Start the API Server

```bash
python -m copanion.main --api
```

Channels start automatically alongside the API server. You'll see log lines like:

```
Channel registered: Feishu (feishu)
Feishu channel started (mode=websocket, domain=feishu)
Channel registered: Teams (teams)
Teams channel started (webhook=127.0.0.1:3002/teams/callback)
```

That's it — send a message to your Feishu bot or Teams bot and the agent will respond.

## Supported Channels

| Channel | Connection Model | Supported Modes |
|---------|-----------------|-----------------|
| **Feishu / Lark** | WebSocket (default) or Webhook | Feishu (飞书) or Lark (international) |
| **Microsoft Teams** | HTTP Webhook (Bot Framework) | DM + Group chats |

For detailed setup instructions, see:
- [Feishu Channel Setup Guide](channels-feishu.md)
- [Teams Channel Setup Guide](channels-teams.md)

## Text Commands

All channels support the same set of text commands (sent as regular chat messages):

| Command | Description |
|---------|-------------|
| `/status` | Show agent status — model, memory usage, uptime |
| `/reset` | Clear the current session context and start fresh |
| `/new` | Alias for `/reset` |
| `/compact` | Summarize and compact conversation history |
| `/model` | Show the current LLM model name |
| `/help` | List available commands |

## Access Control

Each channel can independently configure who is allowed to talk to the bot.

### Policies

| Policy | Behavior |
|--------|----------|
| `open` | Accept messages from everyone |
| `allowlist` | Only accept messages from sender IDs listed in `ALLOW_FROM` |
| `pairing` | Unknown senders receive a pairing code; an admin approves them |
| `disabled` | Reject all messages on this channel |

### Pairing Flow

When `dm_policy` is set to `pairing`:

1. An unknown user sends a message to the bot.
2. The bot replies with a short pairing code (e.g., `A7X3`).
3. An administrative integration approves the code through
   `ChannelManager.approve_pairing(code)`.
4. The approved sender can use the bot, subject to the channel's group policy.

The current CLI does not implement a `channel approve` subcommand. For a standard
CLI/API deployment, configure `*_DM_POLICY=allowlist` and `*_ALLOW_FROM` to manage
permitted senders, then restart the service after changing `.env`.

### Group Chat Rules

| Setting | Default | Effect |
|---------|---------|--------|
| `GROUP_POLICY` | `open` | Whether group chats are allowed |
| `GROUP_REQUIRE_MENTION` | `true` | Bot only responds when @mentioned in groups |
| `GROUP_ALLOW_FROM` | *(empty)* | If `GROUP_POLICY=allowlist`, only these group IDs are allowed |

## Session Management

Each `(channel, chat_id)` pair gets an isolated `Context` instance:

- Your Feishu DM has a separate history from your Teams DM.
- Each group chat has its own conversation history.
- Sessions expire after 1 hour of inactivity (configurable).
- `/reset` or `/new` clears the session immediately.

## Configuration Reference

### Feishu Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `FEISHU_ENABLED` | `false` | Enable Feishu channel |
| `FEISHU_APP_ID` | | Feishu App ID (`cli_xxx`) |
| `FEISHU_APP_SECRET` | | Feishu App Secret |
| `FEISHU_DOMAIN` | `feishu` | `feishu` (China) or `lark` (international) |
| `FEISHU_CONNECTION_MODE` | `websocket` | `websocket` or `webhook` |
| `FEISHU_VERIFICATION_TOKEN` | | Required for webhook mode |
| `FEISHU_ENCRYPT_KEY` | | Required for webhook mode |
| `FEISHU_WEBHOOK_HOST` | `127.0.0.1` | Webhook bind host |
| `FEISHU_WEBHOOK_PORT` | `3000` | Webhook bind port |
| `FEISHU_DM_POLICY` | `allowlist` | DM access policy |
| `FEISHU_ALLOW_FROM` | | Comma-separated open_id list |
| `FEISHU_GROUP_POLICY` | `open` | Group chat access policy |
| `FEISHU_GROUP_REQUIRE_MENTION` | `true` | Require @mention in groups |
| `FEISHU_GROUP_ALLOW_FROM` | | Comma-separated group chat_id list |
| `FEISHU_TEXT_CHUNK_LIMIT` | `2000` | Max characters per message chunk |
| `FEISHU_MEDIA_MAX_MB` | `30` | Max media file size (MB) |

### Teams Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `TEAMS_ENABLED` | `false` | Enable Teams channel |
| `TEAMS_APP_ID` | | Azure App Registration: Application (client) ID |
| `TEAMS_APP_SECRET` | | Azure App Registration: Client secret value |
| `TEAMS_WEBHOOK_HOST` | `127.0.0.1` | Webhook bind host |
| `TEAMS_WEBHOOK_PORT` | `3002` | Webhook bind port |
| `TEAMS_WEBHOOK_PATH` | `/teams/callback` | Webhook URL path |
| `TEAMS_DM_POLICY` | `open` | DM access policy |
| `TEAMS_ALLOW_FROM` | | Comma-separated user ID / AAD object ID list |
| `TEAMS_GROUP_POLICY` | `open` | Group chat access policy |
| `TEAMS_GROUP_REQUIRE_MENTION` | `true` | Require @mention in groups |
| `TEAMS_GROUP_ALLOW_FROM` | | Comma-separated conversation ID list |
| `TEAMS_TEXT_CHUNK_LIMIT` | `4000` | Max characters per message chunk |

## Architecture

```
src/copanion/channels/
├── __init__.py              # Package exports
├── types.py                 # InboundMessage, OutboundMessage, enums
├── base.py                  # BaseChannel abstract base class
├── manager.py               # ChannelManager orchestrator
├── session.py               # ChannelSession (Context per chat_id)
├── access.py                # AccessController + PairingStore
├── commands.py              # Text command handler (/status, /reset, etc.)
├── feishu/
│   ├── __init__.py
│   ├── channel.py           # FeishuChannel (WebSocket + Bot API)
│   └── message_parser.py    # Feishu event → InboundMessage
└── teams/
    ├── __init__.py
    ├── channel.py           # TeamsChannel (Bot Framework REST API)
    └── message_parser.py    # Bot Framework Activity → InboundMessage
```

### Adding a New Channel

To add a new messaging platform:

1. Create a new directory under `channels/` (e.g., `channels/telegram/`).
2. Implement a class that extends `BaseChannel`:
   ```python
   from copanion.channels.base import BaseChannel
   from copanion.channels.types import ChannelType, InboundMessage, OutboundMessage

   class TelegramChannel(BaseChannel):
       channel_type = ChannelType.TELEGRAM  # Add to ChannelType enum first
       name = "Telegram"

       async def start(self) -> None: ...
       async def stop(self) -> None: ...
       async def send(self, message: OutboundMessage) -> bool: ...
       def on_message(self, callback) -> None: ...
       async def health_check(self) -> dict: ...
   ```
3. Add channel settings to `utils/config.py`.
4. Register the channel in `core/bootstrap.py` → `initialize_channels()`.
