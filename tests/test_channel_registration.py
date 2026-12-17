"""Channel startup, policy isolation, and routing regressions without live services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from copanion.channels.access import AccessController
from copanion.channels.feishu.channel import FeishuChannel
from copanion.channels.manager import ChannelManager
from copanion.channels.teams.channel import TeamsChannel
from copanion.channels.types import ChannelType, ChatType, InboundMessage, MessageType, Sender
from copanion.core.bootstrap import initialize_channels


def _message(channel, sender="allowed", **kwargs):
    return InboundMessage(
        id="message-1",
        channel=channel,
        chat_type=kwargs.pop("chat_type", ChatType.DIRECT),
        chat_id=kwargs.pop("chat_id", "chat-1"),
        sender=Sender(id=sender, channel=channel),
        message_type=MessageType.TEXT,
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("feishu,teams", [(False, False), (True, False), (False, True), (True, True)])
async def test_enabled_channels_register_and_start_independently(tmp_path, monkeypatch, feishu, teams):
    starts = {}
    stops = {}
    for channel, adapter in [(ChannelType.FEISHU, FeishuChannel), (ChannelType.TEAMS, TeamsChannel)]:
        starts[channel] = AsyncMock()
        stops[channel] = AsyncMock()
        monkeypatch.setattr(adapter, "start", starts[channel])
        monkeypatch.setattr(adapter, "stop", stops[channel])

    settings = SimpleNamespace(feishu_enabled=feishu, teams_enabled=teams, file_base_path=str(tmp_path))
    manager = await initialize_channels(agent=object(), settings=settings)
    expected = {channel for channel, enabled in [(ChannelType.FEISHU, feishu), (ChannelType.TEAMS, teams)] if enabled}
    if not expected:
        assert manager is None
    else:
        assert set(manager._channels) == expected
        for adapter in manager._channels.values():
            assert adapter._callback == manager._handle_inbound
        await manager.stop_all()
    for channel in starts:
        assert starts[channel].await_count == int(channel in expected)
        assert stops[channel].await_count == int(channel in expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_adapter,healthy_adapter", [(FeishuChannel, TeamsChannel), (TeamsChannel, FeishuChannel)])
async def test_channel_start_failure_does_not_block_other_channel(tmp_path, monkeypatch, failed_adapter, healthy_adapter):
    monkeypatch.setattr(failed_adapter, "start", AsyncMock(side_effect=RuntimeError("unavailable")))
    healthy_start = AsyncMock()
    monkeypatch.setattr(healthy_adapter, "start", healthy_start)
    manager = await initialize_channels(
        agent=object(),
        settings=SimpleNamespace(feishu_enabled=True, teams_enabled=True, file_base_path=str(tmp_path)),
    )
    assert healthy_adapter.channel_type in manager._channels
    healthy_start.assert_awaited_once()


@pytest.mark.parametrize("channel,other", [(ChannelType.FEISHU, ChannelType.TEAMS), (ChannelType.TEAMS, ChannelType.FEISHU)])
def test_allowlists_mentions_and_pairing_stay_channel_scoped(tmp_path, channel, other):
    settings = SimpleNamespace(
        file_base_path=str(tmp_path), feishu_enabled=True, teams_enabled=True,
        **{f"{kind.value}_{key}": value for kind in (channel, other) for key, value in {
            "dm_policy": "allowlist", "allow_from": "allowed",
            "group_policy": "allowlist", "group_allow_from": "allowed-group",
            "group_require_mention": True,
        }.items()},
    )
    access = AccessController(settings)
    assert access.check_access(_message(channel)).allowed
    assert not access.check_access(_message(channel, sender="unknown")).allowed
    assert not access.check_access(_message(channel, chat_type=ChatType.GROUP, mentions_bot=True)).allowed
    unmentioned = _message(channel, chat_type=ChatType.GROUP, chat_id="allowed-group")
    assert access.check_access(unmentioned).silent
    unmentioned.mentions_bot = True
    assert access.check_access(unmentioned).allowed

    setattr(settings, f"{channel.value}_dm_policy", "pairing")
    access = AccessController(settings)
    result = access.check_access(_message(channel, sender="unknown"))
    assert not result.allowed and result.pairing_code
    access.pairing_store.approve(result.pairing_code)
    # Approval survives a reload, without granting access through another channel.
    access = AccessController(settings)
    assert access.check_access(_message(channel, sender="unknown")).allowed
    assert not access.check_access(_message(other, sender="unknown")).allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("channel,limit", [(ChannelType.FEISHU, 80), (ChannelType.TEAMS, 120), (ChannelType.CLI, 2000), (ChannelType.WEBSOCKET, 2000)])
async def test_chunking_preserves_content_destination_and_reply(channel, limit, tmp_path):
    manager = ChannelManager(object(), SimpleNamespace(
        file_base_path=str(tmp_path), feishu_text_chunk_limit=80, teams_text_chunk_limit=120,
    ))
    adapter = SimpleNamespace(send=AsyncMock(return_value=True), supports_file_attachments=False)
    text = "x" * (2 * limit + 1)
    assert await manager._send_chunked(adapter, _message(channel), text)
    messages = [call.args[0] for call in adapter.send.await_args_list]
    assert [len(message.text) for message in messages] == [limit, limit, 1]
    assert "".join(message.text for message in messages) == text
    assert all(message.channel == channel and message.chat_id == "chat-1" for message in messages)
    assert [message.reply_to_message_id for message in messages] == ["message-1", None, None]
