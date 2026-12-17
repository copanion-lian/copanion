# Multi-Channel Support — Design Specification

**Author:** jialia  
**Date:** 2026-03-24  
**Status:** Draft  
**Inspired by:** multi-channel gateway architecture patterns

---

## 1. Executive Summary

Add a plugin-based multi-channel messaging layer to copanion so the agent can receive tasks and deliver responses through external chat platforms (starting with **Feishu** and **Microsoft Teams**) in addition to the existing CLI and FastAPI/WebSocket interfaces.

The design follows a **Gateway-centric architecture** where all channels funnel inbound messages into a unified internal format, route them to the agent core, and fan responses back out to the originating channel.

---

## 2. Goals & Non-Goals

### Goals
- **G1:** Define a `BaseChannel` abstraction that any messaging platform can implement.
- **G2:** Implement a `FeishuChannel` using Feishu Open Platform's WebSocket long-connection event subscription.
- **G3:** Support Microsoft Teams through the Bot Framework webhook and REST API.
- **G4:** Messages from any channel enter the same canonical `Agent.run_events()` stream as CLI/API/WebSocket callers, with `Agent.run()` / `Agent.run_stream()` remaining wrappers for compatibility.
- **G5:** Support DMs and group chats with @mention gating.
- **G6:** Per-channel access control (allowlists, pairing).
- **G7:** Channel state survives gateway restarts (reconnect automatically).

### Non-Goals (for v1)
- Voice / audio / video messages (text + image only).
- Multi-agent routing (one agent instance serves all channels).
- End-to-end encryption beyond what the platform provides.
- Rich interactive cards / adaptive cards (plain text + markdown responses).
- Native slash-command menus (use text commands like `/status`, `/reset`).

---

## 3. Architecture Overview

```
 ┌──────────┐  ┌───────────┐  ┌───────────┐  ┌──────────┐
 │  Feishu  │  │   Teams   │  │  WebSocket │  │   CLI    │
 │  Channel │  │  Channel  │  │  (existing)│  │(existing)│
 └────┬─────┘  └─────┬─────┘  └─────┬──────┘  └────┬─────┘
      │              │              │              │
      ▼              ▼              ▼              ▼
 ┌──────────────────────────────────────────────────────────┐
 │                   ChannelManager                         │
 │  ┌────────────────────────────────────────────────────┐  │
 │  │  InboundMessage → SessionRouter → Agent.run_events() │  │
 │  │  Agent response → OutboundMessage → Channel.send() │  │
 │  └────────────────────────────────────────────────────┘  │
 └──────────────────────────────────────────────────────────┘
      │              │              │              │
      ▼              ▼              ▼              ▼
 ┌──────────────────────────────────────────────────────────┐
 │  Agent Core (shared runtime)                             │
 │  ┌────────┐ ┌─────────┐ ┌───────┐ ┌────────┐ ┌───────┐ │
 │  │  LLM   │ │ Memory  │ │ Tools │ │ Skills │ │ Sched │ │
 │  └────────┘ └─────────┘ └───────┘ └────────┘ └───────┘ │
 └──────────────────────────────────────────────────────────┘
```

### Key Principle
The channel layer uses the same agent runtime as every other surface. Each channel session injects its own `Context` while `ChannelManager._run_agent_events()` consumes `Agent.run_events()` and converts the terminal event into an outbound message. Everything else (`LLMClient`, `MemoryManager`, tools, skills, profiles, loop strategies) is shared.

### Agent Core Contract

The current contract accepts an optional `context` on `Agent.run_events()` and its wrappers:

```python
# In agent.py
async def run_events(self, task: str, context: Optional[Context] = None) -> AsyncGenerator:
    """Yield the canonical run-event stream for a task."""
    ...

async def run(self, task: str, context: Optional[Context] = None) -> str:
    """Compatibility wrapper that returns the terminal text result."""
    ...

async def run_stream(self, task: str, context: Optional[Context] = None) -> AsyncGenerator:
    """Compatibility wrapper that forwards the same event stream."""
    ...
```

Memory, tools, LLM client, skills, and the active profile/loop-strategy machinery are shared across sessions; the per-chat `Context` keeps conversation history isolated.

---

## 4. Core Abstractions

### 4.1 `InboundMessage` / `OutboundMessage`

```python
# src/copanion/channels/types.py

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class ChannelType(str, Enum):
    """Supported channel types."""
    FEISHU = "feishu"
    TEAMS = "teams"
    WEBSOCKET = "websocket"
    CLI = "cli"


class MessageType(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    COMMAND = "command"      # /status, /reset, etc.


class ChatType(str, Enum):
    DIRECT = "direct"        # 1:1 DM
    GROUP = "group"          # Group chat


@dataclass
class Sender:
    """Platform-agnostic sender identity."""
    id: str                  # Platform-specific user ID (e.g., Feishu open_id)
    name: str = ""           # Display name (resolved lazily)
    channel: ChannelType = ChannelType.CLI
    raw_metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class InboundMessage:
    """Normalized message received FROM a channel."""
    id: str                              # Platform message ID
    channel: ChannelType
    chat_type: ChatType
    chat_id: str                         # Conversation / group ID
    sender: Sender
    message_type: MessageType
    text: str = ""
    image_url: Optional[str] = None      # Downloaded local path or URL
    file_path: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    mentions_bot: bool = False           # True if bot was @mentioned
    timestamp: datetime = field(default_factory=datetime.now)
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OutboundMessage:
    """Message to be sent TO a channel."""
    channel: ChannelType
    chat_id: str
    text: str = ""
    image_path: Optional[str] = None
    file_path: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
```

### 4.2 `BaseChannel` — Channel Plugin Interface

```python
# src/copanion/channels/base.py

from abc import ABC, abstractmethod
from typing import AsyncGenerator, Callable, Awaitable, Optional, Dict, Any

from copanion.channels.types import (
    ChannelType, InboundMessage, OutboundMessage
)


class BaseChannel(ABC):
    """
    Abstract base class for messaging channel adapters.
    
    Lifecycle:
        1. __init__(config)  — construct with channel-specific config
        2. start()           — connect to platform, begin receiving messages
        3. on_message(cb)    — register the inbound message callback
        4. send(msg)         — send an outbound message
        5. stop()            — gracefully disconnect
    """

    @property
    @abstractmethod
    def channel_type(self) -> ChannelType:
        """Return the channel type enum."""
        ...

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable channel name."""
        ...

    @abstractmethod
    async def start(self) -> None:
        """
        Connect to the messaging platform and start listening for events.
        Must be idempotent: calling start() when already running is a no-op.
        """
        ...

    @abstractmethod
    async def stop(self) -> None:
        """Gracefully disconnect and release resources."""
        ...

    @abstractmethod
    async def send(self, message: OutboundMessage) -> bool:
        """
        Send a message to the platform.
        Returns True on success, False on failure.
        """
        ...

    @abstractmethod
    def on_message(
        self,
        callback: Callable[[InboundMessage], Awaitable[None]]
    ) -> None:
        """
        Register the callback that the ChannelManager will invoke
        for every inbound message.
        """
        ...

    @abstractmethod
    async def health_check(self) -> Dict[str, Any]:
        """Return channel health status."""
        ...

    def is_command(self, text: str) -> bool:
        """Check if text is a bot command (e.g., /status)."""
        return text.strip().startswith("/")
```

### 4.3 `ChannelManager` — Orchestrator

```python
# src/copanion/channels/manager.py

class ChannelManager:
    """
    Central orchestrator that:
    1. Initializes and manages channel plugin lifecycles
    2. Routes inbound messages → Agent
    3. Routes agent responses → originating channel
    4. Manages sessions (one per chat_id)
    5. Enforces access control
    """

    def __init__(self, agent: Agent, settings: Settings):
        self._agent = agent
        self._settings = settings
        self._channels: Dict[ChannelType, BaseChannel] = {}
        self._sessions: Dict[str, ChannelSession] = {}
        self._access_controller = AccessController(settings)

    async def register_channel(self, channel: BaseChannel) -> None:
        """Register and start a channel."""

    async def start_all(self) -> None:
        """Start all registered channels."""

    async def stop_all(self) -> None:
        """Gracefully stop all channels."""

    async def _handle_inbound(self, message: InboundMessage) -> None:
        """
        Core message handler:
        1. Check access control (allowlist / pairing)
        2. Check group @mention requirement
        3. Handle commands (/status, /reset, /new)
        4. Route through _run_agent_events() / agent.run_events()
        5. Send response back via channel.send()
        """

    async def _handle_command(
        self, message: InboundMessage, channel: BaseChannel
    ) -> None:
        """Handle /status, /reset, /new, etc."""

    def _get_or_create_session(self, message: InboundMessage) -> ChannelSession:
        """
        Get or create a session keyed by (channel, chat_id).
        Each DM and each group chat gets its own Context.
        """
```

### 4.4 `ChannelSession`

```python
# src/copanion/channels/session.py

@dataclass
class ChannelSession:
    """
    A session binds a (channel, chat_id) pair to an Agent Context.
    This provides conversation isolation: your Feishu DM has a separate
    history from your Microsoft Teams group chat.
    """
    session_id: str               # "{channel}:{chat_id}"
    channel: ChannelType
    chat_id: str
    chat_type: ChatType
    context: Context              # Agent conversation context (separate per session)
    created_at: datetime
    last_active: datetime
    message_count: int = 0
```

### 4.5 `AccessController`

```python
# src/copanion/channels/access.py

class AccessController:
    """
    Per-channel access control.
    Inspired by the dmPolicy + allowFrom + groupPolicy pattern.
    
    Policies:
    - "open"      : allow all senders
    - "allowlist"  : only allow sender IDs in the allowlist
    - "pairing"   : unknown senders get a pairing code; must be approved
    - "disabled"   : reject all messages
    """
```

---

## 5. Feishu Channel Implementation

### 5.1 Connection Mode

Feishu supports two event delivery modes:
- **WebSocket long-connection** (recommended, no public URL needed)  
- **HTTP webhook** (requires public URL + verification token + encrypt key)

We will support **both**, defaulting to WebSocket.

### 5.2 Dependencies

```
lark-oapi >= 1.4.0    # Official Feishu/Lark SDK (supports WebSocket events)
```

### 5.3 Configuration

```python
# Added to Settings class

# Feishu Channel
feishu_enabled: bool = False
feishu_app_id: str = ""
feishu_app_secret: str = ""
feishu_domain: str = "feishu"              # "feishu" or "lark" (international)
feishu_connection_mode: str = "websocket"  # "websocket" or "webhook"
feishu_verification_token: str = ""        # Required for webhook mode
feishu_encrypt_key: str = ""               # Required for webhook mode
feishu_webhook_host: str = "127.0.0.1"     # Webhook bind host
feishu_webhook_port: int = 3000
feishu_dm_policy: str = "allowlist"        # "open" | "allowlist" | "pairing" | "disabled"
feishu_allow_from: str = ""                # Comma-separated open_id list
feishu_group_policy: str = "open"          # "open" | "allowlist" | "disabled"
feishu_group_require_mention: bool = True
feishu_text_chunk_limit: int = 2000        # Max chars per message chunk
feishu_media_max_mb: int = 30
```

### 5.4 Class: `FeishuChannel`

```python
# src/copanion/channels/feishu/channel.py

class FeishuChannel(BaseChannel):
    """
    Feishu / Lark messaging channel.
    
    Uses the official lark-oapi SDK to:
    - Receive messages via WebSocket event subscription (im.message.receive_v1)
    - Send text/image/file responses via Bot API
    - Resolve sender names via Contact API
    
    Required Feishu App Permissions:
    - im:message:send_as_bot
    - im:message.p2p_msg:readonly
    - im:message.group_at_msg:readonly
    - im:message:readonly
    - im:resource
    - contact:user.employee_id:readonly
    """

    channel_type = ChannelType.FEISHU
    name = "Feishu"

    def __init__(self, config: Settings):
        self._config = config
        self._client = None        # lark_oapi.Client
        self._ws_client = None     # lark_oapi.ws.Client  
        self._callback = None      # Inbound message callback
        self._running = False

    async def start(self) -> None:
        """
        1. Initialize lark_oapi.Client with app_id + app_secret.
        2. Start WebSocket event listener for im.message.receive_v1.
        3. Register event handler that normalizes Feishu events → InboundMessage.
        """

    async def stop(self) -> None:
        """Close WebSocket connection."""

    async def send(self, message: OutboundMessage) -> bool:
        """
        Send via Feishu Bot API (POST /im/v1/messages).
        Handles:
        - Text chunking (split at feishu_text_chunk_limit)
        - Image upload (/im/v1/images, type=message)
        - File upload (/im/v1/files)
        - Reply threading (reply_in_thread)
        """

    async def _normalize_event(self, event) -> InboundMessage:
        """
        Convert a Feishu im.message.receive_v1 event to InboundMessage.
        
        Event payload includes:
        - message.message_type: "text", "image", "post", "file", etc.
        - message.content: JSON string (e.g., '{"text":"hello"}')
        - message.chat_id: group or DM conversation ID
        - message.chat_type: "p2p" or "group"
        - sender.sender_id.open_id: user ID
        - message.mentions: list of @mentions
        """

    async def _resolve_sender_name(self, open_id: str) -> str:
        """
        Call GET /contact/v3/users/{open_id} to get display name.
        Cache results to reduce API calls.
        """
```

### 5.5 Feishu App Setup Checklist

| Step | Action |
|------|--------|
| 1    | Create app at [open.feishu.cn/app](https://open.feishu.cn/app) |
| 2    | Copy App ID (`cli_xxx`) and App Secret |
| 3    | Add permissions: `im:message:send_as_bot`, `im:message.p2p_msg:readonly`, `im:message.group_at_msg:readonly`, `im:message:readonly`, `im:resource`, `contact:user.employee_id:readonly` |
| 4    | Enable Bot capability |
| 5    | Event Subscription → "Use long connection" → add `im.message.receive_v1` |
| 6    | Publish the app, wait for admin approval |
| 7    | Set `FEISHU_APP_ID` and `FEISHU_APP_SECRET` in `.env` |

---

## 6. Microsoft Teams Channel

The Teams adapter receives Bot Framework activities over an HTTP webhook and sends responses through the Bot Framework REST API. See the [Teams setup guide](channels-teams.md) for registration, credentials, and webhook configuration.

---

## 7. Session Management

### 7.1 Session Isolation

Each `(channel, chat_id)` pair gets a separate `Context` instance, ensuring:
- Your Feishu DM with the bot has its own conversation history.
- Each group chat has its own conversation history.
- Microsoft Teams and Feishu conversations don't bleed into each other.

Session key format: `"{channel}:{chat_id}"` (e.g., `"feishu:oc_abc123"`, `"teams:conversation_123"`).

### 7.2 Session Lifecycle

```
                             ┌──────────────┐
                             │  No Session   │
                             └──────┬───────┘
                                    │ First message from (channel, chat_id)
                                    ▼
                             ┌──────────────┐
     /reset or /new ────────▶│   Active      │◀──── Subsequent messages
                             │   Session     │
                             └──────┬───────┘
                                    │ Timeout (configurable, default 1h)
                                    ▼
                             ┌──────────────┐
                             │   Expired     │
                             │  (auto-clear) │
                             └──────────────┘
```

### 7.3 Concurrency

Multiple channels can deliver messages concurrently. The `ChannelManager` uses `asyncio.Lock` per session to serialize agent calls within a session, while allowing different sessions to run in parallel.

```python
class ChannelManager:
    def __init__(self, ...):
        self._session_locks: Dict[str, asyncio.Lock] = {}

    async def _handle_inbound(self, message: InboundMessage) -> None:
        session_key = f"{message.channel.value}:{message.chat_id}"
        
        # setdefault is atomic within a single event loop tick
        lock = self._session_locks.setdefault(session_key, asyncio.Lock())
        
        async with lock:
            # Only one message processed per session at a time
            session = self._get_or_create_session(message)
            response = await self._run_agent_events(
                task=message.text,
                context=session.context,
            )
            await self._channels[message.channel].send(
                OutboundMessage(
                    channel=message.channel,
                    chat_id=message.chat_id,
                    text=response,
                    reply_to_message_id=message.id,
                )
            )
```

---

## 8. Access Control

### 8.1 Policy Model (per channel)

| Policy      | Behavior |
|-------------|----------|
| `"open"`    | Accept all messages. |
| `"allowlist"` | Only accept messages from sender IDs in `allow_from`. |
| `"pairing"` | Unknown senders receive a pairing code. Admin approves via CLI: `python -m copanion.main channel approve feishu <CODE>`. |
| `"disabled"` | Reject all messages on this channel. |

### 8.2 Group Chat Rules

| Setting | Default | Effect |
|---------|---------|--------|
| `group_policy` | `"open"` | Whether group chats are accepted at all. |
| `group_require_mention` | `True` | In groups, bot only responds when @mentioned. |
| `group_allow_from` | `[]` | If `group_policy="allowlist"`, only these group IDs are allowed. |

### 8.3 Pairing Flow

```
  User                     Bot                      Admin
   │                        │                         │
   │  "Hello"               │                         │
   │───────────────────────▶│                         │
   │                        │  (unknown sender)       │
   │  "Pairing code: A7X3"  │                         │
   │◀───────────────────────│                         │
   │                        │                         │
   │                        │  CLI notification       │
   │                        │────────────────────────▶│
   │                        │                         │
   │                        │  approve feishu A7X3    │
   │                        │◀────────────────────────│
   │                        │                         │
   │  "Paired! You can now  │                         │
   │   chat with me."       │                         │
   │◀───────────────────────│                         │
```

---

## 9. Text Commands

Unified commands across all channels (sent as regular text messages):

| Command | Action |
|---------|--------|
| `/status` | Show agent status (model, memory usage, uptime) |
| `/reset` or `/new` | Clear the current session context |
| `/compact` | Summarize and compact conversation history |
| `/model` | Show current LLM model name |
| `/help` | List available commands |

---

## 10. File & Directory Structure

```
src/copanion/
├── channels/                          # NEW - Multi-channel subsystem
│   ├── __init__.py
│   ├── types.py                       # InboundMessage, OutboundMessage, enums
│   ├── base.py                        # BaseChannel ABC
│   ├── manager.py                     # ChannelManager orchestrator
│   ├── session.py                     # ChannelSession dataclass
│   ├── access.py                      # AccessController + PairingStore
│   ├── commands.py                    # Text command handler (/status, /reset)
│   ├── feishu/
│   │   ├── __init__.py
│   │   ├── channel.py                 # FeishuChannel implementation
│   │   └── message_parser.py          # Feishu event → InboundMessage
│   └── teams/
│       ├── __init__.py
│       ├── channel.py                 # TeamsChannel implementation
│       └── message_parser.py          # Bot Framework Activity → InboundMessage
├── core/
│   ├── bootstrap.py                   # MODIFIED - add channel initialization
│   └── ...
├── utils/
│   ├── config.py                      # MODIFIED - add channel settings
│   └── ...
└── ...
```

---

## 11. Configuration Examples

### .env

```bash
# Feishu
FEISHU_ENABLED=true
FEISHU_APP_ID=cli_xxxxxxxxxx
FEISHU_APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxx
FEISHU_DOMAIN=feishu
FEISHU_DM_POLICY=allowlist
FEISHU_ALLOW_FROM=ou_user1,ou_user2

# Microsoft Teams
TEAMS_ENABLED=true
TEAMS_APP_ID=your-app-id
TEAMS_APP_SECRET=your-app-secret
TEAMS_WEBHOOK_PORT=3002
TEAMS_DM_POLICY=open
```

---

## 12. Bootstrap Integration

The `ChannelManager` is initialized in `bootstrap.py` alongside other components:

```python
# In bootstrap.py — additions

async def initialize_channels(
    agent: Agent,
    settings: Settings,
) -> Optional[ChannelManager]:
    """Initialize and start messaging channels."""
    manager = ChannelManager(agent=agent, settings=settings)

    if settings.feishu_enabled:
        from copanion.channels.feishu.channel import FeishuChannel
        feishu = FeishuChannel(config=settings)
        await manager.register_channel(feishu)
        logger.info("Feishu channel registered")

    if settings.teams_enabled:
        from copanion.channels.teams.channel import TeamsChannel
        teams = TeamsChannel(config=settings)
        await manager.register_channel(teams)
        logger.info("Microsoft Teams channel registered")

    await manager.start_all()
    return manager
```

The API server's `lifespan()` is updated to start/stop channels:

```python
# In api/server.py — additions in lifespan()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # ... existing startup code ...

    # Start channels
    channel_manager = await initialize_channels(
        agent=shared_state['components'].agent,
        settings=settings,
    )
    shared_state['channel_manager'] = channel_manager

    yield

    # Shutdown
    if shared_state.get('channel_manager'):
        await shared_state['channel_manager'].stop_all()
    # ... existing shutdown code ...
```

---

## 13. Sequence Diagram — Full Message Flow

```
  Feishu App     FeishuChannel    ChannelManager   AccessCtrl    Agent    FeishuChannel    Feishu App
     │                │                │               │            │           │              │
     │ WS event       │                │               │            │           │              │
     │ (im.message    │                │               │            │           │              │
     │  .receive_v1)  │                │               │            │           │              │
     │───────────────▶│                │               │            │           │              │
     │                │ _normalize()   │               │            │           │              │
     │                │────────┐       │               │            │           │              │
     │                │◀───────┘       │               │            │           │              │
     │                │ InboundMessage │               │            │           │              │
     │                │───────────────▶│               │            │           │              │
     │                │                │ check_access() │            │           │              │
     │                │                │──────────────▶│            │           │              │
     │                │                │   allowed ✓   │            │           │              │
     │                │                │◀──────────────│            │           │              │
     │                │                │               │            │           │              │
     │                │                │ agent.run_events(task, context)        │              │
     │                │                │──────────────────────────▶│           │              │
     │                │                │               │ response   │           │              │
     │                │                │◀──────────────────────────│           │              │
     │                │                │               │            │           │              │
     │                │                │ OutboundMessage             │           │              │
     │                │                │───────────────────────────────────────▶│              │
     │                │                │               │            │           │ Bot API POST │
     │                │                │               │            │           │─────────────▶│
     │                │                │               │            │           │              │
```

---

## 14. Error Handling & Resilience

| Scenario | Handling |
|----------|----------|
| Channel disconnects (e.g., Feishu WS drops) | Auto-reconnect with exponential backoff (1s, 2s, 4s, max 60s). Log warning. |
| Agent `run()` times out | Send "Sorry, I'm taking too long. Please try again." to the user. |
| Agent `run()` raises exception | Send "Something went wrong. Error has been logged." Log full traceback. |
| SendMessage API failure | Retry up to 3 times with 1s delay. Log failure. |
| Access denied | Send "Access denied. Contact admin for access." |
| Rate limiting (platform-side) | Respect `Retry-After` headers. Queue outbound messages with rate limiter. |
| Oversized response text | Chunk at `text_chunk_limit` boundary (prefer splitting at paragraph/sentence). |

---

## 15. Testing Strategy

| Level | Scope | Approach |
|-------|-------|----------|
| **Unit** | `InboundMessage` / `OutboundMessage` serialization | pytest |
| **Unit** | `AccessController` policy logic | pytest with mock senders |
| **Unit** | `FeishuChannel._normalize_event()` | pytest with fixture Feishu event payloads |
| **Unit** | `normalize_teams_activity()` | pytest with fixture Bot Framework Activity payloads |
| **Unit** | `ChannelManager._handle_command()` | pytest |
| **Integration** | `ChannelManager` → mock channel → mock agent | Full message round-trip |
| **Integration** | Feishu webhook/WS with test app | Real Feishu API calls (dev app) |

---

## 16. Implementation Plan

### Phase 1 — Foundation (Week 1)
- [ ] Implement `channels/types.py` (message types, enums)
- [ ] Implement `channels/base.py` (BaseChannel ABC)
- [ ] Implement `channels/manager.py` (ChannelManager)
- [ ] Implement `channels/session.py` (ChannelSession)
- [ ] Implement `channels/access.py` (AccessController)
- [ ] Implement `channels/commands.py` (command handler)
- [ ] Add channel settings to `config.py`
- [ ] Unit tests for foundation layer

### Phase 2 — Feishu Channel (Week 2)
- [ ] Implement `channels/feishu/channel.py`
- [ ] Implement `channels/feishu/message_parser.py`
- [ ] Integrate with `bootstrap.py` and API server lifespan
- [ ] Test with real Feishu dev app (WebSocket mode)
- [ ] Document Feishu app setup steps

### Phase 3 — Polish & Hardening
- [ ] Integration tests (end-to-end message flows)
- [ ] Auto-reconnect / resilience testing
- [ ] Response chunking and rate limiting
- [ ] Image/file sending support
- [ ] Update README.md and QUICKSTART.md
- [ ] `.env.example` with channel config

---

## 17. Future Extensions (Post-v1)

| Feature | Description |
|---------|-------------|
| **Streaming responses** | Feishu interactive cards for incremental updates |
| **Slack channel** | Use Bolt SDK |
| **Telegram channel** | Use grammY or python-telegram-bot |
| **DingTalk channel** | Use DingTalk Stream SDK |
| **Multi-agent routing** | Route different DMs/groups to different agent instances |
| **Media messages** | Voice-to-text (Whisper), image understanding (vision model) |
| **Persistent sessions** | Save/restore sessions across restarts (JSON or SQLite) |
| **Admin Dashboard** | Web UI showing active channels, sessions, and message counts |
| **Channel actions** | Pin messages, reactions, thread replies (platform-specific) |

---

## 18. Design Principles

The design uses proven patterns (BaseChannel interface, ChannelManager routing, session isolation, access control policies) adapted to Python/asyncio and copanion's simpler single-process architecture.
