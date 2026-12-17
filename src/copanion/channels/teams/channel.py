"""Microsoft Teams messaging channel adapter.

Uses the Bot Framework REST API to:
- Receive messages via HTTP webhook (Teams sends Activity objects)
- Send text responses by posting Activity objects to the conversation endpoint
- Authenticate via Microsoft App ID + App Secret (OAuth client_credentials)

Setup:
    1. Register a bot in the Azure Bot Service / Bot Framework portal
    2. Set ``TEAMS_APP_ID`` and ``TEAMS_APP_SECRET`` (from the Azure app registration)
    3. Set the messaging endpoint in Azure to ``https://<host>/teams/callback``
    4. Install the bot in your Teams tenant
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Optional

from loguru import logger

from copanion.channels.base import BaseChannel
from copanion.channels.teams.message_parser import normalize_teams_activity
from copanion.channels.types import ChannelType, InboundMessage, OutboundMessage

# Microsoft login endpoint for Bot Framework token
_LOGIN_URL = "https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token"
_BOT_FRAMEWORK_SCOPE = "https://api.botframework.com/.default"


class TeamsChannel(BaseChannel):
    """Microsoft Teams messaging channel."""

    channel_type = ChannelType.TEAMS
    name = "Teams"

    def __init__(self, config: Any) -> None:
        self._config = config
        self._callback: Optional[Callable[[InboundMessage], Awaitable[None]]] = None
        self._running = False
        self._site: Any = None   # aiohttp.web.TCPSite
        self._runner: Any = None  # aiohttp.web.AppRunner

        # OAuth token cache
        self._access_token: str = ""
        self._token_expires_at: float = 0.0

        # Bot identity (resolved from first inbound activity)
        self._bot_id: str = ""

        # Map conversation_id → serviceUrl so we can reply later
        self._service_urls: Dict[str, str] = {}

    # ── BaseChannel interface ──────────────────────────────────────────

    def on_message(self, callback: Callable[[InboundMessage], Awaitable[None]]) -> None:
        self._callback = callback

    async def start(self) -> None:
        if self._running:
            return

        try:
            import aiohttp.web
        except ImportError:
            raise RuntimeError(
                "aiohttp is not installed.  Install with:  pip install aiohttp"
            )

        app_id = self._config.teams_app_id
        app_secret = self._config.teams_app_secret
        if not app_id or not app_secret:
            raise RuntimeError("Teams app_id and app_secret are required")

        # Pre-fetch an access token to validate credentials
        await self._ensure_token()

        # Build aiohttp application
        app = aiohttp.web.Application()
        path = getattr(self._config, "teams_webhook_path", "/teams/callback") or "/teams/callback"
        app.router.add_post(path, self._handle_webhook)

        self._runner = aiohttp.web.AppRunner(app)
        await self._runner.setup()

        host = getattr(self._config, "teams_webhook_host", "127.0.0.1") or "127.0.0.1"
        port = getattr(self._config, "teams_webhook_port", 3002) or 3002

        self._site = aiohttp.web.TCPSite(self._runner, host, port)
        await self._site.start()

        self._running = True
        logger.info(f"Teams channel started (webhook={host}:{port}{path})")

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._site:
            await self._site.stop()
        if self._runner:
            await self._runner.cleanup()
        logger.info("Teams channel stopped")

    async def send(self, message: OutboundMessage) -> bool:
        if not message.text:
            logger.warning("Teams OutboundMessage has no text — skipping")
            return False

        service_url = self._service_urls.get(message.chat_id)
        if not service_url:
            logger.error(f"No serviceUrl cached for conversation {message.chat_id}")
            return False

        try:
            await self._ensure_token()

            import aiohttp

            url = f"{service_url.rstrip('/')}/v3/conversations/{message.chat_id}/activities"
            if message.reply_to_message_id:
                url = f"{service_url.rstrip('/')}/v3/conversations/{message.chat_id}/activities/{message.reply_to_message_id}"

            payload: Dict[str, Any] = {
                "type": "message",
                "text": message.text,
                "textFormat": "markdown",
            }

            headers = {
                "Authorization": f"Bearer {self._access_token}",
                "Content-Type": "application/json",
            }

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    if resp.status in (200, 201, 202):
                        return True
                    body = await resp.text()
                    logger.error(
                        f"Teams send failed: status={resp.status}, body={body[:500]}"
                    )
                    return False

        except Exception as e:
            logger.error(f"Teams send error: {e}")
            return False

    async def health_check(self) -> Dict[str, Any]:
        return {
            "status": "running" if self._running else "stopped",
            "channel": "teams",
            "bot_id": self._bot_id,
            "cached_conversations": len(self._service_urls),
        }

    # ── Webhook handler ────────────────────────────────────────────────

    async def _handle_webhook(self, request: Any) -> Any:
        """Handle inbound Bot Framework activities (POST).

        Teams sends JSON Activity objects to this endpoint.
        We respond with 200 immediately and process asynchronously.
        """
        import aiohttp.web

        try:
            activity = await request.json()
        except Exception:
            return aiohttp.web.Response(status=400, text="Invalid JSON")

        # Cache the serviceUrl for this conversation
        service_url = activity.get("serviceUrl", "")
        conversation = activity.get("conversation", {})
        conversation_id = conversation.get("id", "")
        if service_url and conversation_id:
            self._service_urls[conversation_id] = service_url

        # Track bot identity from the recipient field
        recipient = activity.get("recipient", {})
        if recipient.get("id") and not self._bot_id:
            self._bot_id = recipient["id"]
            logger.info(f"Teams bot ID resolved: {self._bot_id}")

        # Normalize and dispatch
        msg = normalize_teams_activity(activity, self._bot_id)
        if msg and self._callback:
            asyncio.create_task(self._safe_callback(msg))

        return aiohttp.web.Response(status=200)

    async def _safe_callback(self, msg: InboundMessage) -> None:
        """Invoke the callback with error handling."""
        try:
            if self._callback:
                await self._callback(msg)
        except Exception as e:
            logger.exception(f"Teams callback error: {e}")

    # ── OAuth token management ─────────────────────────────────────────

    async def _ensure_token(self) -> None:
        """Ensure we have a valid Bot Framework access token.

        Uses the OAuth 2.0 client_credentials flow with the bot's
        Microsoft App ID and App Secret.
        """
        # Token still valid (with 60s margin)
        if self._access_token and time.time() < self._token_expires_at - 60:
            return

        import aiohttp

        data = {
            "grant_type": "client_credentials",
            "client_id": self._config.teams_app_id,
            "client_secret": self._config.teams_app_secret,
            "scope": _BOT_FRAMEWORK_SCOPE,
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(_LOGIN_URL, data=data) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    raise RuntimeError(
                        f"Failed to obtain Bot Framework token: {resp.status} {body[:500]}"
                    )
                result = await resp.json()

        self._access_token = result["access_token"]
        self._token_expires_at = time.time() + result.get("expires_in", 3600)
        logger.debug("Teams Bot Framework token refreshed")
