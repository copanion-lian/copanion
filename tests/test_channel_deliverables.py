from pathlib import Path
from types import SimpleNamespace

import pytest

from copanion.channels.manager import ChannelManager
from copanion.channels.types import (
    ChannelType,
    ChatType,
    InboundMessage,
    MessageType,
    OutboundMessage,
    Sender,
)


class AttachmentChannel:
    supports_file_attachments = True

    def __init__(self):
        self.sent: list[OutboundMessage] = []

    async def send(self, message: OutboundMessage) -> bool:
        self.sent.append(message)
        return True


@pytest.mark.asyncio
async def test_channel_manager_lifts_download_links_into_file_attachments(
    tmp_path: Path,
    monkeypatch,
):
    base = tmp_path / "base"
    target = base / "sessions" / "s1" / "deliverables" / "paper.md"
    target.parent.mkdir(parents=True)
    target.write_text("paper", encoding="utf-8")
    monkeypatch.setenv("FILE_BASE_PATH", str(base))

    manager = ChannelManager.__new__(ChannelManager)
    manager._settings = SimpleNamespace(feishu_text_chunk_limit=2000)
    channel = AttachmentChannel()
    original = InboundMessage(
        id="m1",
        channel=ChannelType.FEISHU,
        chat_type=ChatType.DIRECT,
        chat_id="chat1",
        sender=Sender(id="u1", channel=ChannelType.FEISHU),
        message_type=MessageType.TEXT,
        text="make report",
    )

    await manager._send_chunked(
        channel,
        original,
        "Done: [📥 paper.md](/download?path=sessions/s1/deliverables/paper.md)",
    )

    assert len(channel.sent) == 2
    assert channel.sent[0].text == "Done: 📥 paper.md"
    assert "/download?path=" not in channel.sent[0].text
    assert channel.sent[1].file_path == str(target.resolve())
    assert channel.sent[1].metadata["label"] == "📥 paper.md"
