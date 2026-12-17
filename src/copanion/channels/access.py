"""Per-channel access control: allowlists, pairing, policies."""

import json
import os
import secrets
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from loguru import logger

from copanion.channels.types import ChannelType, ChatType, InboundMessage


class PairingStore:
    """Persistent store for pairing codes and approved sender IDs.

    Data is kept in a single JSON file at ``{base_path}/channel_pairing.json``.
    """

    def __init__(self, base_path: str) -> None:
        self._path = os.path.join(base_path, "channel_pairing.json")
        self._approved: Dict[str, Set[str]] = {}   # channel -> {sender_id, ...}
        self._pending: Dict[str, Dict[str, str]] = {}  # code -> {channel, sender_id, ts}
        self._load()

    # ── persistence ────────────────────────────────────────────────────

    def _load(self) -> None:
        if not os.path.exists(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for ch, ids in data.get("approved", {}).items():
                self._approved[ch] = set(ids)
            self._pending = data.get("pending", {})
        except Exception as e:
            logger.warning(f"Failed to load pairing store: {e}")

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        data = {
            "approved": {ch: sorted(ids) for ch, ids in self._approved.items()},
            "pending": self._pending,
        }
        with open(self._path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    # ── public API ─────────────────────────────────────────────────────

    def is_approved(self, channel: str, sender_id: str) -> bool:
        return sender_id in self._approved.get(channel, set())

    def create_pairing_code(self, channel: str, sender_id: str) -> str:
        """Generate a short pairing code for *sender_id*."""
        code = secrets.token_hex(2).upper()  # e.g. "A7X3"
        self._pending[code] = {
            "channel": channel,
            "sender_id": sender_id,
            "timestamp": datetime.now().isoformat(),
        }
        self._save()
        logger.info(f"Pairing code {code} created for {channel}:{sender_id}")
        return code

    def approve(self, code: str) -> Optional[Dict[str, str]]:
        """Approve a pending pairing code.

        Returns the pairing record on success, ``None`` if code not found.
        """
        record = self._pending.pop(code.upper(), None)
        if record is None:
            return None
        channel = record["channel"]
        sender_id = record["sender_id"]
        self._approved.setdefault(channel, set()).add(sender_id)
        self._save()
        logger.info(f"Approved pairing for {channel}:{sender_id}")
        return record

    def list_pending(self, channel: Optional[str] = None) -> List[Dict[str, Any]]:
        """List pending pairing requests, optionally filtered by channel."""
        results = []
        for code, rec in self._pending.items():
            if channel and rec["channel"] != channel:
                continue
            results.append({"code": code, **rec})
        return results

    def add_approved(self, channel: str, sender_id: str) -> None:
        """Directly approve a sender ID (e.g. from allowlist config)."""
        self._approved.setdefault(channel, set()).add(sender_id)
        self._save()


class AccessController:
    """Per-channel access control.

    Policies (configured per channel):
        - ``"open"``      — allow all senders
        - ``"allowlist"`` — only allow sender IDs in the allowlist
        - ``"pairing"``   — unknown senders get a pairing code
        - ``"disabled"``  — reject all messages
    """

    def __init__(self, settings: Any) -> None:
        self._settings = settings
        base_path = getattr(settings, "file_base_path", "/tmp") or "/tmp"
        self._pairing = PairingStore(base_path)
        self._policies: Dict[str, str] = {}
        self._allowlists: Dict[str, Set[str]] = {}
        self._group_policies: Dict[str, str] = {}
        self._group_require_mention: Dict[str, bool] = {}
        self._group_allowlists: Dict[str, Set[str]] = {}
        self._load_from_settings()

    def _load_from_settings(self) -> None:
        s = self._settings
        # Feishu
        if getattr(s, "feishu_enabled", False):
            ch = ChannelType.FEISHU.value
            self._policies[ch] = getattr(s, "feishu_dm_policy", "allowlist")
            allow_str = getattr(s, "feishu_allow_from", "")
            if allow_str:
                self._allowlists[ch] = {x.strip() for x in allow_str.split(",") if x.strip()}
            self._group_policies[ch] = getattr(s, "feishu_group_policy", "open")
            self._group_require_mention[ch] = getattr(s, "feishu_group_require_mention", True)
            group_allow = getattr(s, "feishu_group_allow_from", "")
            if group_allow:
                self._group_allowlists[ch] = {x.strip() for x in group_allow.split(",") if x.strip()}

        # Teams
        if getattr(s, "teams_enabled", False):
            ch = ChannelType.TEAMS.value
            self._policies[ch] = getattr(s, "teams_dm_policy", "open")
            allow_str = getattr(s, "teams_allow_from", "")
            if allow_str:
                self._allowlists[ch] = {x.strip() for x in allow_str.split(",") if x.strip()}
            self._group_policies[ch] = getattr(s, "teams_group_policy", "open")
            self._group_require_mention[ch] = getattr(s, "teams_group_require_mention", True)
            group_allow = getattr(s, "teams_group_allow_from", "")
            if group_allow:
                self._group_allowlists[ch] = {x.strip() for x in group_allow.split(",") if x.strip()}

    # ── public API ─────────────────────────────────────────────────────

    def check_access(self, message: InboundMessage) -> "AccessResult":
        """Check whether *message* is allowed through.

        Returns an :class:`AccessResult` describing the verdict.
        """
        ch = message.channel.value

        # Group-level gating
        if message.chat_type == ChatType.GROUP:
            gp = self._group_policies.get(ch, "open")
            if gp == "disabled":
                return AccessResult(allowed=False, reason="Group messages disabled")
            if gp == "allowlist" and message.chat_id not in self._group_allowlists.get(ch, set()):
                return AccessResult(allowed=False, reason="Group not in allowlist")
            if self._group_require_mention.get(ch, True) and not message.mentions_bot:
                return AccessResult(allowed=False, reason="Bot not mentioned in group", silent=True)

        # DM / sender-level gating
        policy = self._policies.get(ch, "allowlist")
        sender_id = message.sender.id

        if policy == "disabled":
            return AccessResult(allowed=False, reason="Channel disabled")

        if policy == "open":
            return AccessResult(allowed=True)

        if policy == "allowlist":
            in_list = sender_id in self._allowlists.get(ch, set())
            in_approved = self._pairing.is_approved(ch, sender_id)
            if in_list or in_approved:
                return AccessResult(allowed=True)
            return AccessResult(allowed=False, reason="Sender not in allowlist")

        if policy == "pairing":
            if self._pairing.is_approved(ch, sender_id):
                return AccessResult(allowed=True)
            code = self._pairing.create_pairing_code(ch, sender_id)
            return AccessResult(
                allowed=False,
                reason="pairing_required",
                pairing_code=code,
            )

        return AccessResult(allowed=False, reason=f"Unknown policy: {policy}")

    @property
    def pairing_store(self) -> PairingStore:
        return self._pairing


class AccessResult:
    """Outcome of an access-control check."""

    __slots__ = ("allowed", "reason", "pairing_code", "silent")

    def __init__(
        self,
        allowed: bool,
        reason: str = "",
        pairing_code: Optional[str] = None,
        silent: bool = False,
    ) -> None:
        self.allowed = allowed
        self.reason = reason
        self.pairing_code = pairing_code
        self.silent = silent  # True → don't send rejection message
