# Microsoft Teams Channel Setup

Connect your AI agent to Microsoft Teams so users can chat with it in DMs or group channels.

## Overview

The Teams channel uses the **Bot Framework REST API**. Teams sends inbound messages
(Activity objects) to an HTTP webhook endpoint hosted by the agent, and the agent
replies by posting Activity objects back to the Bot Framework Connector service.

```
Teams Client  ──POST Activity──▶  Agent Webhook (:3002/teams/callback)
                                        │
                                        ▼
                                  ChannelManager → Agent.run_events()
                                        │
                                        ▼
              ◀──POST Activity──  Bot Framework Connector (serviceUrl)
```

## Prerequisites

- **Azure account** with access to create App Registrations
- A **public HTTPS endpoint** reachable from Microsoft's servers (e.g., via ngrok,
  Cloudflare Tunnel, or a cloud VM with a domain)
- Python `aiohttp` package (included in `requirements.txt`)

## Step 1: Create an Azure App Registration

1. Go to [Azure Portal → App registrations](https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade)
2. Click **New registration**
3. Fill in:
   - **Name**: `copanion-teams-bot` (any name you like)
   - **Supported account types**: "Accounts in any organizational directory (Any Azure AD directory - Multitenant)"
   - **Redirect URI**: leave blank
4. Click **Register**
5. On the overview page, copy the **Application (client) ID** → this is `TEAMS_APP_ID`

## Step 2: Create a Client Secret

1. In the app registration, go to **Certificates & secrets** → **Client secrets**
2. Click **New client secret**
3. Enter a description (e.g., `copanion-bot`) and choose an expiry
4. Click **Add**
5. Immediately copy the **Value** (not the Secret ID) → this is `TEAMS_APP_SECRET`

## Step 3: Create an Azure Bot

1. Go to [Azure Portal → Create a resource](https://portal.azure.com/#create/hub) → search **Azure Bot**
2. Click **Create**
3. Fill in:
   - **Bot handle**: `copanion-bot` (globally unique)
   - **Subscription** / **Resource group**: choose yours
   - **Type of App**: "Multi Tenant"
   - **Creation type**: "Use existing app registration"
   - **App ID**: paste the `TEAMS_APP_ID` from Step 1
4. Click **Review + create** → **Create**

## Step 4: Configure the Messaging Endpoint

1. Go to your Azure Bot resource → **Configuration**
2. Set the **Messaging endpoint** to your public URL, e.g.:
   ```
   https://your-domain.com/teams/callback
   ```
   If using ngrok for development:
   ```
   https://abc123.ngrok-free.app/teams/callback
   ```
3. Click **Apply**

## Step 5: Enable the Teams Channel

1. In your Azure Bot resource, go to **Channels**
2. Click **Microsoft Teams** → **Apply** (accept terms)
3. The Teams channel is now connected

## Step 6: Install the Bot in Teams

### Option A: Sideload (Recommended for development)

1. Create a `manifest.json`:
   ```json
   {
     "$schema": "https://developer.microsoft.com/en-us/json-schemas/teams/v1.19/MicrosoftTeams.schema.json",
     "manifestVersion": "1.19",
     "version": "1.0.0",
     "id": "<TEAMS_APP_ID>",
     "developer": {
       "name": "Your Name",
       "websiteUrl": "https://example.com",
       "privacyUrl": "https://example.com/privacy",
       "termsOfUseUrl": "https://example.com/terms"
     },
     "name": { "short": "Copanion" },
     "description": {
       "short": "Copanion Bot",
       "full": "Your personal AI agent, available in Teams."
     },
     "icons": {
       "outline": "outline.png",
       "color": "color.png"
     },
     "accentColor": "#4A90D9",
     "bots": [
       {
         "botId": "<TEAMS_APP_ID>",
         "scopes": ["personal", "team", "groupChat"],
         "supportsFiles": false,
         "isNotificationOnly": false
       }
     ],
     "permissions": ["identity", "messageTeamMembers"],
     "validDomains": []
   }
   ```
2. Create two icon files: `color.png` (192×192) and `outline.png` (32×32)
3. Zip all three files into `copanion-bot.zip`
4. In Teams, go to **Apps** → **Manage your apps** → **Upload a custom app**
5. Select the zip file → **Add**

### Option B: Admin-managed deployment

Ask your Teams admin to upload the app package to the org app catalog.

## Step 7: Configure the Agent

Add to your `.env`:

```bash
# Microsoft Teams
TEAMS_ENABLED=true
TEAMS_APP_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
TEAMS_APP_SECRET=your_client_secret_value

# Optional: customize webhook binding
TEAMS_WEBHOOK_HOST=0.0.0.0     # Bind to all interfaces (needed for external access)
TEAMS_WEBHOOK_PORT=3002
TEAMS_WEBHOOK_PATH=/teams/callback

# Access control (defaults shown)
TEAMS_DM_POLICY=open
TEAMS_GROUP_POLICY=open
TEAMS_GROUP_REQUIRE_MENTION=true
```

## Step 8: Start the Agent

```bash
python -m copanion.main --api
```

You should see:

```
Channel registered: Teams (teams)
Teams channel started (webhook=0.0.0.0:3002/teams/callback)
```

Now send a message to your bot in Teams — you'll get a response from the agent!

## Access Control

| Setting | Default | Description |
|---------|---------|-------------|
| `TEAMS_DM_POLICY` | `open` | `open` / `allowlist` / `pairing` / `disabled` |
| `TEAMS_ALLOW_FROM` | *(empty)* | Comma-separated user IDs or AAD object IDs |
| `TEAMS_GROUP_POLICY` | `open` | `open` / `allowlist` / `disabled` |
| `TEAMS_GROUP_REQUIRE_MENTION` | `true` | Bot only responds when @mentioned in group chats |
| `TEAMS_GROUP_ALLOW_FROM` | *(empty)* | Comma-separated conversation IDs |

## Development with ngrok

For local development, use ngrok to expose your webhook:

```bash
ngrok http 3002
```

Copy the HTTPS URL (e.g., `https://abc123.ngrok-free.app`) and set the messaging
endpoint in your Azure Bot Configuration to:

```
https://abc123.ngrok-free.app/teams/callback
```

> **Note**: The ngrok URL changes each time you restart (unless you have a paid plan
> with a reserved domain). Update the Azure Bot messaging endpoint accordingly.

## Troubleshooting

### Bot doesn't respond

1. Check logs for `Teams channel started` — confirms the webhook is listening
2. Verify the messaging endpoint URL in Azure Bot → Configuration matches your actual endpoint
3. Try `curl -X POST https://your-domain.com/teams/callback -H 'Content-Type: application/json' -d '{"type":"message"}'` — should return 200
4. Check that `TEAMS_APP_ID` and `TEAMS_APP_SECRET` are correct (token fetch would fail on startup otherwise)

### 401 Unauthorized when sending

The bot's access token may have expired. The channel auto-refreshes tokens, but if
the client secret is wrong, check `TEAMS_APP_SECRET`.

### Messages from bot's own account

The channel automatically filters out messages sent by the bot itself (based on
`recipient.id` from inbound activities).

### @mention text in messages

In group chats, Teams prepends `<at>BotName</at>` to the message text. The message
parser automatically strips this so your agent receives clean text.
