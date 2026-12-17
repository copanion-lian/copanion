"""Tests for two native-multimodal enhancements:

1. The first-step planner now receives the current turn's images as NATIVE
   content parts (so complexity classification can depend on visual content),
   and falls back to a text-only planner call if the backbone rejects images.
2. ``_call_llm`` proactively folds images to text when the backbone is known to
   be text-only (config ``LLM_VISION_INPUT=text`` or learned this session),
   honors ``native`` mode by surfacing the error instead of degrading, and
   records the text-only capability after a rejection.
"""

from __future__ import annotations

import copy

import pytest
from PIL import Image

from copanion.core.agent import Agent
from copanion.core.context import MessageRole
from copanion.core.exceptions import VisionNotSupportedError
from copanion.core.multimodal import ImageInput


class _ScriptedLLM:
    """Fake LLM that returns/raises a scripted sequence and records calls."""

    def __init__(self, responses):
        self.calls = []
        self._responses = list(responses)
        self.model = "fake-model"

    def validate_config(self) -> bool:
        return True

    async def call(self, **kwargs):
        # Snapshot by value: the planner mutates its messages list in place on
        # the text-only retry, so a by-reference record would show the mutated
        # state for the earlier call too.
        self.calls.append(copy.deepcopy(kwargs))
        item = self._responses.pop(0) if self._responses else {"content": "DIRECT", "tool_calls": None, "usage": {}}
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_CACHE_POLICY_ENABLED", "false")
    monkeypatch.setenv("LLM_VISION_INPUT", "auto")
    from copanion.utils.config import get_settings

    settings = get_settings()
    settings.file_base_path = str(tmp_path)
    settings.agent_cache_policy_enabled = False
    yield settings


@pytest.fixture
def png(tmp_path) -> str:
    p = tmp_path / "tiny.png"
    Image.new("RGB", (8, 8), "red").save(p)
    return str(p)


def _last_content(call):
    return call["messages"][-1]["content"]


# ----------------------------------------------------------------------
# 1. Image-aware first-step planner
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_planner_attaches_images_natively(png):
    llm = _ScriptedLLM([{"content": "DIRECT", "tool_calls": None, "usage": {}}])
    agent = Agent(llm, tools=[], debug=False)
    agent.context.add_message(MessageRole.USER, "Fix the bug shown in this screenshot.")

    created = await agent._maybe_plan_first(
        "Fix the bug shown in this screenshot.",
        "system",
        images=[ImageInput(source=png, role="user_input")],
    )

    assert created is False  # DIRECT
    assert len(llm.calls) == 1
    content = _last_content(llm.calls[0])
    assert isinstance(content, list)
    assert any(p.get("type") == "image_url" for p in content)
    assert "Attached media" in llm.calls[0]["system_prompt"]


@pytest.mark.asyncio
async def test_planner_without_images_stays_text(png):
    llm = _ScriptedLLM([{"content": "DIRECT", "tool_calls": None, "usage": {}}])
    agent = Agent(llm, tools=[], debug=False)
    agent.context.add_message(MessageRole.USER, "What is 2+2?")

    created = await agent._maybe_plan_first("What is 2+2?", "system", images=None)

    assert created is False
    assert isinstance(_last_content(llm.calls[0]), str)
    assert "Attached media" not in llm.calls[0]["system_prompt"]


@pytest.mark.asyncio
async def test_planner_falls_back_to_text_when_vision_rejected(png):
    llm = _ScriptedLLM([
        VisionNotSupportedError("text-only backbone"),
        {"content": "DIRECT", "tool_calls": None, "usage": {}},
    ])
    agent = Agent(llm, tools=[], debug=False)
    agent.context.add_message(MessageRole.USER, "Describe this image.")

    created = await agent._maybe_plan_first(
        "Describe this image.",
        "system",
        images=[ImageInput(source=png, role="user_input")],
    )

    assert created is False
    assert agent._model_vision_unsupported is True
    assert len(llm.calls) == 2
    # First attempt carried native image parts; the retry was text-only.
    assert isinstance(_last_content(llm.calls[0]), list)
    assert isinstance(_last_content(llm.calls[1]), str)


@pytest.mark.asyncio
async def test_planner_skips_images_when_known_text_only(png, monkeypatch):
    monkeypatch.setenv("LLM_VISION_INPUT", "text")
    llm = _ScriptedLLM([{"content": "DIRECT", "tool_calls": None, "usage": {}}])
    agent = Agent(llm, tools=[], debug=False)
    agent.context.add_message(MessageRole.USER, "Describe this image.")

    await agent._maybe_plan_first(
        "Describe this image.",
        "system",
        images=[ImageInput(source=png, role="user_input")],
    )

    # text-only mode -> never attach native image parts to the planner.
    assert isinstance(_last_content(llm.calls[0]), str)


# ----------------------------------------------------------------------
# 2. Vision-input mode resolution + proactive / reactive degradation
# ----------------------------------------------------------------------


def test_should_degrade_proactively_modes(monkeypatch):
    agent = Agent(_ScriptedLLM([]), tools=[], debug=False)

    monkeypatch.setenv("LLM_VISION_INPUT", "auto")
    agent._model_vision_unsupported = False
    assert agent._should_degrade_images_proactively() is False
    agent._model_vision_unsupported = True
    assert agent._should_degrade_images_proactively() is True

    monkeypatch.setenv("LLM_VISION_INPUT", "text")
    agent._model_vision_unsupported = False
    assert agent._should_degrade_images_proactively() is True

    monkeypatch.setenv("LLM_VISION_INPUT", "native")
    agent._model_vision_unsupported = True
    assert agent._should_degrade_images_proactively() is False


@pytest.mark.asyncio
async def test_call_llm_proactively_degrades_when_text_only(monkeypatch):
    monkeypatch.setenv("LLM_VISION_INPUT", "text")
    llm = _ScriptedLLM([{"content": "ok", "tool_calls": None, "usage": {}}])
    agent = Agent(llm, tools=[], debug=False)

    degrade_calls = {"n": 0}

    async def fake_degrade():
        degrade_calls["n"] += 1
        return True

    agent._degrade_images_to_text = fake_degrade

    text, tool_calls = await agent._call_llm("system", [{"role": "user", "content": "hi"}])

    assert degrade_calls["n"] == 1  # proactively folded before the call
    assert text == "ok"


@pytest.mark.asyncio
async def test_call_llm_native_mode_surfaces_vision_error(monkeypatch):
    monkeypatch.setenv("LLM_VISION_INPUT", "native")
    llm = _ScriptedLLM([VisionNotSupportedError("rejected native image")])
    agent = Agent(llm, tools=[], debug=False)

    degrade_calls = {"n": 0}

    async def fake_degrade():
        degrade_calls["n"] += 1
        return True

    agent._degrade_images_to_text = fake_degrade

    with pytest.raises(VisionNotSupportedError):
        await agent._call_llm("system", [{"role": "user", "content": "hi"}])

    # native mode must NOT silently degrade.
    assert degrade_calls["n"] == 0


@pytest.mark.asyncio
async def test_call_llm_auto_mode_learns_after_rejection(monkeypatch):
    monkeypatch.setenv("LLM_VISION_INPUT", "auto")
    llm = _ScriptedLLM([
        VisionNotSupportedError("rejected native image"),
        {"content": "ok-after-degrade", "tool_calls": None, "usage": {}},
    ])
    agent = Agent(llm, tools=[], debug=False)

    async def fake_degrade():
        return True

    agent._degrade_images_to_text = fake_degrade

    text, _ = await agent._call_llm("system", [{"role": "user", "content": "hi"}])

    assert text == "ok-after-degrade"
    # The session now remembers the backbone is text-only.
    assert agent._model_vision_unsupported is True
    assert agent._should_degrade_images_proactively() is True
