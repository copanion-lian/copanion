"""Feishu / Lark messaging channel adapter.

Uses the official ``lark-oapi`` SDK to:
- Receive messages via WebSocket event subscription (``im.message.receive_v1``)
- Send text/image/file responses via the Bot API

Required Feishu App Permissions:
    ``im:message:send_as_bot``, ``im:message.p2p_msg:readonly``,
    ``im:message.group_at_msg:readonly``, ``im:message:readonly``,
    ``im:resource``, ``contact:user.employee_id:readonly``
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

from loguru import logger

from copanion.channels.base import BaseChannel
from copanion.channels.feishu.message_parser import normalize_feishu_event
from copanion.channels.types import ChannelType, InboundMessage, OutboundMessage


class FeishuChannel(BaseChannel):
    """Feishu / Lark messaging channel."""

    channel_type = ChannelType.FEISHU
    name = "Feishu"
    supports_file_attachments = True

    def __init__(self, config: Any) -> None:
        self._config = config
        self._client: Any = None          # lark_oapi.Client
        self._ws_client: Any = None       # lark_oapi.ws.Client
        self._callback: Optional[Callable[[InboundMessage], Awaitable[None]]] = None
        self._running = False
        self._bot_open_id: str = ""
        self._sender_name_cache: Dict[str, str] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ── BaseChannel interface ──────────────────────────────────────────

    def on_message(self, callback: Callable[[InboundMessage], Awaitable[None]]) -> None:
        self._callback = callback

    async def start(self) -> None:  # noqa: C901
        if self._running:
            return

        try:
            import lark_oapi as lark
        except ImportError:
            logger.error(
                "lark-oapi is not installed.  Install with:  pip install lark-oapi"
            )
            raise RuntimeError("lark-oapi not installed")

        app_id = self._config.feishu_app_id
        app_secret = self._config.feishu_app_secret
        domain = getattr(self._config, "feishu_domain", "feishu")

        if not app_id or not app_secret:
            raise RuntimeError("Feishu app_id and app_secret are required")

        # Choose API domain
        if domain == "lark":
            lark_domain = lark.LARK_DOMAIN
        else:
            lark_domain = lark.FEISHU_DOMAIN

        # Create API client
        self._client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .domain(lark_domain)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

        # Fetch bot info to get open_id (for @mention detection)
        await self._fetch_bot_info()

        self._loop = asyncio.get_event_loop()

        connection_mode = getattr(self._config, "feishu_connection_mode", "websocket")

        if connection_mode == "websocket":
            await self._start_websocket(app_id, app_secret, lark_domain)
        else:
            await self._start_webhook()

        self._running = True
        logger.info(f"Feishu channel started (mode={connection_mode}, domain={domain})")

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        # The lark SDK WS client runs in a daemon thread; setting _running=False
        # is enough — the thread will be cleaned up on process exit.
        logger.info("Feishu channel stopped")

    async def send(self, message: OutboundMessage) -> bool:
        if self._client is None:
            logger.error("Feishu client not initialized")
            return False

        try:
            import lark_oapi as lark
            from lark_oapi.api.im.v1 import (
                CreateMessageRequest,
                CreateMessageRequestBody,
            )

            chat_id = message.chat_id

            # Build message content
            if message.text:
                content = json.dumps({"text": message.text})
                msg_type = "text"
            elif message.image_path:
                # Upload image first, then send image message
                image_key = await self._upload_image(message.image_path)
                if not image_key:
                    return False
                content = json.dumps({"image_key": image_key})
                msg_type = "image"
            elif message.file_path:
                file_key = await self._upload_file(message.file_path)
                if not file_key:
                    return False
                content = json.dumps({"file_key": file_key})
                msg_type = "file"
            else:
                logger.warning("OutboundMessage has no text, image, or file — skipping")
                return False

            # Chunk long text messages
            limit = getattr(self._config, "feishu_text_chunk_limit", 2000)
            if msg_type == "text" and message.text and len(message.text) > limit:
                # Let ChannelManager handle chunking — just send what we got
                pass

            body = (
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )

            request = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(body)
                .build()
            )

            response = self._client.im.v1.message.create(request)
            if not response.success():
                logger.error(
                    f"Feishu send failed: code={response.code}, msg={response.msg}"
                )
                return False

            return True

        except Exception as e:
            logger.error(f"Feishu send error: {e}")
            return False

    async def health_check(self) -> Dict[str, Any]:
        return {
            "status": "running" if self._running else "stopped",
            "channel": "feishu",
            "bot_open_id": self._bot_open_id,
            "mode": getattr(self._config, "feishu_connection_mode", "websocket"),
        }

    # ── WebSocket mode ─────────────────────────────────────────────────

    async def _start_websocket(
        self, app_id: str, app_secret: str, lark_domain: Any
    ) -> None:
        """Start the Feishu WebSocket long-connection listener in a background thread."""

        def _run_ws() -> None:
            import lark_oapi as lark
            from lark_oapi.ws import client as ws_client_module

            # The lark SDK captures a module-level `loop = asyncio.get_event_loop()`
            # at import time (lark_oapi/ws/client.py line ~25).  Under uvicorn this
            # grabs the already-running uvloop, so every call to
            # `loop.run_until_complete()` inside start() fails.
            #
            # Fix: create a fresh event loop for this thread and patch the
            # module-level variable so the SDK uses our loop instead.
            new_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(new_loop)
            ws_client_module.loop = new_loop

            event_handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(self._on_ws_message)
                .build()
            )

            self._ws_client = lark.ws.Client(
                app_id,
                app_secret,
                event_handler=event_handler,
                domain=lark_domain,
                log_level=lark.LogLevel.WARNING,
            )

            try:
                self._ws_client.start()
            finally:
                new_loop.close()

        thread = threading.Thread(
            target=_run_ws,
            daemon=True,
            name="feishu-ws",
        )
        thread.start()
        logger.info("Feishu WebSocket listener started (background thread)")

    def _on_ws_message(self, data: Any) -> None:
        """Callback invoked by the lark SDK on each ``im.message.receive_v1`` event.

        Runs in the WS thread — we schedule processing on the main asyncio loop.
        """
        try:
            event_data = data.event if hasattr(data, "event") else {}
            # The SDK may wrap in a Pydantic-like object; convert to dict
            if hasattr(event_data, "dict"):
                event_dict = event_data.dict()
            elif hasattr(event_data, "__dict__"):
                event_dict = _deep_dict(event_data)
            else:
                event_dict = event_data

            msg = normalize_feishu_event(event_dict, self._bot_open_id)
            if msg is None:
                return

            if self._callback and self._loop:
                asyncio.run_coroutine_threadsafe(self._callback(msg), self._loop)
        except Exception as e:
            logger.error(f"Feishu WS message handler error: {e}")

    # ── Webhook mode (stub) ────────────────────────────────────────────

    async def _start_webhook(self) -> None:
        """Start an HTTP webhook receiver (for environments without WS)."""
        logger.warning(
            "Feishu webhook mode is not yet implemented — use websocket mode"
        )

    # ── Helpers ─────────────────────────────────────────────────────────

    async def _fetch_bot_info(self) -> None:
        """Retrieve the bot's own ``open_id`` via the Feishu API.

        Uses the raw ``GET /bot/v3/info`` endpoint because the ``lark_oapi``
        SDK may not ship a dedicated ``api.bot`` module.
        """
        try:
            import lark_oapi as lark

            request = lark.RawRequest.builder() \
                .http_method(lark.HttpMethod.GET) \
                .uri("/open-apis/bot/v3/info") \
                .build()
            response = self._client.request(request)

            if response.success():
                import json as _json
                data = _json.loads(response.raw.content)
                bot = data.get("bot", {})
                self._bot_open_id = bot.get("open_id", "")
                logger.info(f"Feishu bot open_id: {self._bot_open_id}")
            else:
                logger.warning(f"Failed to fetch bot info: code={response.code}, msg={response.msg}")
        except Exception as e:
            logger.warning(f"Could not fetch Feishu bot info: {e}")

    async def _upload_image(self, path: str) -> Optional[str]:
        """Upload a local image and return the ``image_key``."""
        try:
            import lark_oapi as lark
            from lark_oapi.api.im.v1 import (
                CreateImageRequest,
                CreateImageRequestBody,
            )

            with open(path, "rb") as f:
                body = (
                    CreateImageRequestBody.builder()
                    .image_type("message")
                    .image(f)
                    .build()
                )
                request = CreateImageRequest.builder().request_body(body).build()
                response = self._client.im.v1.image.create(request)

            if response.success():
                return response.data.image_key
            logger.error(f"Feishu image upload failed: {response.msg}")
            return None
        except Exception as e:
            logger.error(f"Feishu image upload error: {e}")
            return None

    async def _upload_file(self, path: str) -> Optional[str]:
        """Upload a local file and return the Feishu ``file_key``."""
        file_path = Path(path).expanduser()
        if not file_path.is_file():
            logger.error(f"Feishu file upload path is not a file: {file_path}")
            return None

        try:
            from lark_oapi.api.im.v1 import (
                CreateFileRequest,
                CreateFileRequestBody,
            )

            with file_path.open("rb") as f:
                body = (
                    CreateFileRequestBody.builder()
                    .file_type(_feishu_file_type(file_path))
                    .file_name(file_path.name)
                    .file(f)
                    .build()
                )
                request = CreateFileRequest.builder().request_body(body).build()
                response = self._client.im.v1.file.create(request)

            if response.success():
                return response.data.file_key
            logger.error(f"Feishu file upload failed: {response.msg}")
            return None
        except Exception as e:
            logger.error(f"Feishu file upload error: {e}")
            return None


# ── Utilities ──────────────────────────────────────────────────────────


def _deep_dict(obj: Any) -> Any:
    """Recursively convert a Pydantic-like object tree to plain dicts."""
    if hasattr(obj, "__dict__"):
        result = {}
        for key, val in obj.__dict__.items():
            if key.startswith("_"):
                continue
            result[key] = _deep_dict(val)
        return result
    if isinstance(obj, list):
        return [_deep_dict(item) for item in obj]
    return obj


def _feishu_file_type(path: Path) -> str:
    """Map a local filename to Feishu's upload file_type primitive."""
    ext = path.suffix.lower().lstrip(".")
    if ext in {"opus", "mp4", "pdf", "doc", "xls", "ppt", "stream"}:
        return ext
    if ext == "docx":
        return "doc"
    if ext == "xlsx":
        return "xls"
    if ext == "pptx":
        return "ppt"
    return "stream"
