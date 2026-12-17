import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from copanion.channels.feishu.channel import FeishuChannel, _feishu_file_type
from copanion.channels.types import ChannelType, OutboundMessage


class _Builder:
    def __init__(self):
        self.values = {}

    def receive_id(self, value):
        self.values["receive_id"] = value
        return self

    def receive_id_type(self, value):
        self.values["receive_id_type"] = value
        return self

    def msg_type(self, value):
        self.values["msg_type"] = value
        return self

    def content(self, value):
        self.values["content"] = value
        return self

    def request_body(self, value):
        self.values["request_body"] = value
        return self

    def build(self):
        return dict(self.values)


class _Body:
    @staticmethod
    def builder():
        return _Builder()


class _Request:
    @staticmethod
    def builder():
        return _Builder()


class _Response:
    code = 0
    msg = "ok"

    def success(self):
        return True


class _MessageApi:
    def __init__(self):
        self.created = []

    def create(self, request):
        self.created.append(request)
        return _Response()


@pytest.mark.asyncio
async def test_feishu_send_file_message_uses_uploaded_file_key(monkeypatch):
    lark_module = types.ModuleType("lark_oapi")
    im_module = types.ModuleType("lark_oapi.api.im.v1")
    im_module.CreateMessageRequest = _Request
    im_module.CreateMessageRequestBody = _Body
    monkeypatch.setitem(sys.modules, "lark_oapi", lark_module)
    monkeypatch.setitem(sys.modules, "lark_oapi.api.im.v1", im_module)

    channel = FeishuChannel(SimpleNamespace(feishu_text_chunk_limit=2000))
    message_api = _MessageApi()
    channel._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=message_api))
    )

    async def fake_upload(path):
        assert path == "/tmp/report.pdf"
        return "file_key_123"

    channel._upload_file = fake_upload

    ok = await channel.send(
        OutboundMessage(
            channel=ChannelType.FEISHU,
            chat_id="chat1",
            file_path="/tmp/report.pdf",
        )
    )

    assert ok is True
    body = message_api.created[0]["request_body"]
    assert body["msg_type"] == "file"
    assert json.loads(body["content"]) == {"file_key": "file_key_123"}


def test_feishu_file_type_mapping():
    assert _feishu_file_type(Path("report.pdf")) == "pdf"
    assert _feishu_file_type(Path("report.docx")) == "doc"
    assert _feishu_file_type(Path("notes.md")) == "stream"
