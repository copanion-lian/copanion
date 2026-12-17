# Feishu Channel Setup Guide

This guide walks you through connecting the AI agent to **Feishu (飞书)** or **Lark** (international version) as a bot.

## Prerequisites

- A Feishu/Lark organization with admin access (or access to create apps)
- Python dependencies installed: `pip install lark-oapi>=1.4.0`

## Step 1: Create a Feishu App

1. Go to [Feishu Open Platform](https://open.feishu.cn/app) (飞书开放平台) and log in with your Feishu account.
   - For Lark (international): go to [Lark Developer](https://open.larksuite.com/app) instead.
2. Click **Create Custom App** (创建自建应用).
3. Fill in the app name (e.g., "Copanion Bot") and description, then click Create.
4. On the app's main page, you will find:
   - **App ID** (应用 ID) — starts with `cli_`, e.g. `cli_a5xxxxxxxxxxxx`
   - **App Secret** (应用密钥) — click "Show" (显示) to reveal it
5. Copy both values — you'll need them for your `.env` file in Step 6.

## Step 2: Configure Permissions

In the app's **Permissions & Scopes** (权限管理) page, search for and add each of the following permissions:

| Permission | Purpose |
|-----------|---------|
| `im:message:send_as_bot` | Send messages as the bot |
| `im:message.p2p_msg:readonly` | Receive DMs |
| `im:message.group_at_msg:readonly` | Receive @mentions in groups |
| `im:message:readonly` | Read message content |
| `im:resource` | Download images and files |
| `contact:user.employee_id:readonly` | Resolve user names |

## Step 3: Enable Bot Capability

1. Go to **Features** (应用功能) → **Bot** (机器人).
2. Toggle on **Enable Bot** (启用机器人).
3. This allows users in your organization to find and message the bot.

## Step 4: Configure Event Subscription

### WebSocket Mode (Recommended)

WebSocket mode requires **no public URL** — the bot maintains a persistent outbound connection to Feishu's servers.

1. Go to **Event Subscriptions** (事件订阅).
2. Select **Use Long Connection** (使用长连接).
3. Click **Add Event** (添加事件), search for `im.message.receive_v1` (接收消息), and add it.
4. Click **Save** (保存).

### Webhook Mode (Alternative)

Use this if your environment does not support outbound WebSocket connections.

1. Go to **Event Subscriptions** (事件订阅).
2. Select **Use HTTP Push** (使用HTTP推送).
3. Enter your **Request URL** (请求地址), e.g., `https://your-domain.com/feishu/callback`.
4. Set a **Verification Token** (验证令牌) and **Encrypt Key** (加密密钥) — Feishu can auto-generate these for you.
5. Click **Add Event**, search for `im.message.receive_v1`, and add it.
6. Click **Save**.

> **Note:** For local development, use [ngrok](https://ngrok.com/) or [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) to expose your local webhook.

## Step 5: Publish the App

1. Go to **Version Management & Release** (版本管理与发布).
2. Click **Create Version** (创建版本), fill in the version number and description.
3. Click **Submit for Review** (申请发布).
4. If you are the organization admin, go to the [Admin Console](https://feishu.cn/admin/) → **Workspace** (工作台) → **App Review** (应用审核), and approve the app.
5. Once published, users in your organization can search for and message the bot in the Feishu app.

## Step 6: Configure the Agent

Add these variables to your `.env` file:

```bash
# ── Feishu Channel ────────────────────────────────────────
FEISHU_ENABLED=true
FEISHU_APP_ID=cli_xxxxxxxxxx
FEISHU_APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxx

# Domain: "feishu" for China, "lark" for international
FEISHU_DOMAIN=feishu

# Connection mode: "websocket" (default, recommended) or "webhook"
FEISHU_CONNECTION_MODE=websocket

# Webhook mode only:
# FEISHU_VERIFICATION_TOKEN=your_token
# FEISHU_ENCRYPT_KEY=your_encrypt_key
# FEISHU_WEBHOOK_HOST=0.0.0.0
# FEISHU_WEBHOOK_PORT=3000

# Access control
FEISHU_DM_POLICY=allowlist
FEISHU_ALLOW_FROM=ou_user1_open_id,ou_user2_open_id

# Group chats
FEISHU_GROUP_POLICY=open
FEISHU_GROUP_REQUIRE_MENTION=true
```

## Step 7: Start the Agent

```bash
python -m copanion.main --api
```

Look for the log line:

```
Feishu channel started (mode=websocket, domain=feishu)
```

## Testing

1. Open Feishu and search for your bot by name.
2. Send a direct message like "Hello".
3. The agent should respond through the bot.
4. In a group, add the bot and @mention it with a question.

## Access Control

### Finding User open_id

To add users to the allowlist, you need their Feishu `open_id`:

1. Send a test message from the user to the bot.
2. If `DM_POLICY=allowlist` and the user is not in the list, check the agent logs — the sender's `open_id` is logged.
3. Alternatively, use `DM_POLICY=pairing` and the bot will send the user a pairing code.

### Example Policies

**Open + Feishu visibility control** (recommended):
```bash
FEISHU_DM_POLICY=open
```
> **Why this is safe:** When you created the Feishu app, you set a **visible range** (可用范围) that controls which employees can discover and message the bot. Only users within that range can reach the bot at all — so Feishu itself acts as the gatekeeper. No `open_id` management needed on your side.

**Pairing mode** (requires an administrative integration):
```bash
FEISHU_DM_POLICY=pairing
```
New users receive a pairing code. Administrative integrations can approve it
through `ChannelManager.approve_pairing(code)`; approvals persist across restarts.
The current CLI does not implement a `channel approve` subcommand. Use an
allowlist for a standard CLI/API deployment that needs explicit sender control.

**Allowlist only** (manual `open_id` management):
```bash
FEISHU_DM_POLICY=allowlist
FEISHU_ALLOW_FROM=ou_abc123,ou_def456
```
Add each permitted user's `open_id` to `.env` and restart the service after
changing the list.

## Message Types

| Type | Supported | Notes |
|------|-----------|-------|
| Text | ✅ | Full support |
| Rich Text (Post) | ✅ | Extracted as plain text |
| Image | ✅ | Received as `image_key` reference |
| File | ✅ | Received as `file_key` reference |
| Audio/Video | ❌ | Not supported in v1 |
| Interactive Card | ❌ | Bot replies in plain text |

## Troubleshooting

### Bot doesn't respond

1. Check logs for `Feishu channel started` — if missing, the channel failed to initialize.
2. Verify `FEISHU_APP_ID` and `FEISHU_APP_SECRET` are correct.
3. Ensure the app is published and approved.
4. Check that `im.message.receive_v1` event is subscribed.

### "Access denied" reply

The sender is not in your allowlist. Either:
- Add their `open_id` to `FEISHU_ALLOW_FROM`, or
- Change `FEISHU_DM_POLICY=open` for testing.

### WebSocket connection drops

The Feishu SDK automatically reconnects. If disconnections are frequent:
- Check network stability.
- Ensure the app credentials are still valid.
- The bot auto-reconnects — no manual intervention needed.

### Lark (international) domain

If you're using Lark instead of Feishu:
```bash
FEISHU_DOMAIN=lark
```

## Architecture

```
 User on Feishu
       │
       │  im.message.receive_v1 (via WebSocket)
       ▼
 ┌──────────────────────┐
 │   FeishuChannel      │
 │  ┌────────────────┐  │
 │  │ message_parser  │──┼── normalize_feishu_event() → InboundMessage
 │  └────────────────┘  │
 └──────────┬───────────┘
            │ callback(InboundMessage)
            ▼
 ┌──────────────────────┐
 │   ChannelManager     │
 │  access check →      │
 │  session lookup →    │
 │  Agent.run_events(   │
 │    task, context=...)│
 └──────────┬───────────┘
            │ OutboundMessage
            ▼
 ┌──────────────────────┐
 │   FeishuChannel      │
 │  POST /im/v1/messages│── Bot API (text / image / file)
 └──────────────────────┘
            │
            ▼
       User on Feishu
```
