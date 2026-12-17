"""Tests for native multimodal input (Phase 1) and the screenshot
auto-attach drain (Phase 2)."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from copanion.core.multimodal import (
    ImageInput,
    MultimodalInput,
    build_user_content,
    content_text,
    coerce_images,
    normalize_input,
)


def _tiny_png(path: Path) -> Path:
    # 1x1 PNG.
    data = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    path.write_bytes(data)
    return path


# ── normalize_input ────────────────────────────────────────────────────────

def test_normalize_plain_string() -> None:
    text, images = normalize_input("hello world")
    assert text == "hello world"
    assert images == []


def test_normalize_string_with_images_arg() -> None:
    text, images = normalize_input("look", images=["/tmp/a.png", "https://x/y.png"])
    assert text == "look"
    assert [i.source for i in images] == ["/tmp/a.png", "https://x/y.png"]
    assert images[1].is_remote


def test_normalize_dict() -> None:
    text, images = normalize_input({"text": "desc", "images": ["/tmp/a.png"]})
    assert text == "desc"
    assert images[0].source == "/tmp/a.png"


def test_normalize_dict_task_alias() -> None:
    text, _ = normalize_input({"task": "via-task-key"})
    assert text == "via-task-key"


def test_normalize_multimodal_input_envelope() -> None:
    mm = MultimodalInput(text="t", images=[ImageInput(source="/tmp/a.png")])
    text, images = normalize_input(mm, images=["/tmp/b.png"])
    assert text == "t"
    assert [i.source for i in images] == ["/tmp/a.png", "/tmp/b.png"]


def test_coerce_images_from_openai_style_dict() -> None:
    imgs = coerce_images([{"image_url": {"url": "https://x/y.png"}}])
    assert imgs[0].source == "https://x/y.png"


def test_coerce_images_drops_invalid() -> None:
    assert coerce_images([None, "", {}, 123]) == []


# ── build_user_content ─────────────────────────────────────────────────────

def test_build_user_content_text_only_returns_str() -> None:
    out = build_user_content("just text", [])
    assert out == "just text"
    assert isinstance(out, str)


def test_build_user_content_with_image_returns_parts(tmp_path: Path) -> None:
    png = _tiny_png(tmp_path / "a.png")
    out = build_user_content("describe", [ImageInput(source=str(png))])
    assert isinstance(out, list)
    assert out[0] == {"type": "text", "text": "describe"}
    assert out[1]["type"] == "image_url"
    assert out[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_build_user_content_remote_url_passthrough() -> None:
    out = build_user_content("", [ImageInput(source="https://x/y.png", detail="low")])
    assert isinstance(out, list)
    assert out[0]["image_url"] == {"url": "https://x/y.png", "detail": "low"}


def test_build_user_content_missing_local_file_skipped() -> None:
    # A missing local file is skipped; with no text the result falls back to str.
    out = build_user_content("", [ImageInput(source="/no/such/file.png")])
    assert out == ""


def test_build_user_content_missing_file_keeps_text() -> None:
    out = build_user_content("hi", [ImageInput(source="/no/such/file.png")])
    # The only surviving part is the text part -> collapses back to the string.
    assert out == "hi"


# ── content_text ───────────────────────────────────────────────────────────

def test_content_text_from_string() -> None:
    assert content_text("plain") == "plain"


def test_content_text_from_parts() -> None:
    parts = [
        {"type": "text", "text": "a"},
        {"type": "image_url", "image_url": {"url": "x"}},
        {"type": "text", "text": "b"},
    ]
    assert content_text(parts) == "a\nb"


def test_content_text_none() -> None:
    assert content_text(None) == ""


# ── ImageInput ─────────────────────────────────────────────────────────────

def test_image_input_rejects_empty_source() -> None:
    with pytest.raises(ValueError):
        ImageInput(source="")


def test_image_input_mime_from_extension() -> None:
    assert ImageInput(source="/x/y.jpg").resolved_mime_type() == "image/jpeg"
    assert ImageInput(source="/x/y.webp").resolved_mime_type() == "image/webp"


def test_image_input_data_url_passthrough() -> None:
    img = ImageInput(source="data:image/png;base64,AAAA")
    assert img.is_data_url
    assert img.to_data_url() == "data:image/png;base64,AAAA"
    assert img.resolved_mime_type() == "image/png"


def test_oversized_image_is_downscaled(tmp_path: Path) -> None:
    """A very large local image is downscaled below the provider dimension cap
    (regression: Anthropic rejects images >8000px per dimension)."""
    pytest.importorskip("PIL")
    import base64 as _b64
    import io as _io

    from PIL import Image

    big = tmp_path / "big.png"
    Image.new("RGB", (12000, 400), "white").save(big)

    url = ImageInput(source=str(big)).to_data_url()
    decoded = _b64.b64decode(url.split(",", 1)[1])
    with Image.open(_io.BytesIO(decoded)) as out:
        assert max(out.size) <= 1568
        assert max(out.size) < 8000


def test_normal_size_image_not_resized(tmp_path: Path) -> None:
    pytest.importorskip("PIL")
    import base64 as _b64
    import io as _io

    from PIL import Image

    small = tmp_path / "small.png"
    Image.new("RGB", (640, 480), "white").save(small)

    url = ImageInput(source=str(small)).to_data_url()
    decoded = _b64.b64decode(url.split(",", 1)[1])
    with Image.open(_io.BytesIO(decoded)) as out:
        assert out.size == (640, 480)


# ── Graceful degradation helpers (text-only models) ────────────────────────

def test_image_part_sources_extracts_urls() -> None:
    from copanion.core.multimodal import image_part_sources

    content = [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
    ]
    assert image_part_sources(content) == [
        "data:image/png;base64,AAA",
        "https://x/y.png",
    ]
    # Plain string content has no image sources.
    assert image_part_sources("just text") == []


def test_fold_images_to_text_single() -> None:
    from copanion.core.multimodal import fold_images_to_text

    content = [
        {"type": "text", "text": "describe"},
        {"type": "image_url", "image_url": {"url": "x"}},
    ]
    out = fold_images_to_text(content, ["a cat on a mat"])
    assert isinstance(out, str)
    assert "describe" in out
    assert "[Image description]" in out
    assert "a cat on a mat" in out


def test_fold_images_to_text_multiple_numbered() -> None:
    from copanion.core.multimodal import fold_images_to_text

    content = [
        {"type": "text", "text": "two images"},
        {"type": "image_url", "image_url": {"url": "x"}},
        {"type": "image_url", "image_url": {"url": "y"}},
    ]
    out = fold_images_to_text(content, ["first", "second"])
    assert "[Image description 1]" in out
    assert "[Image description 2]" in out
    assert "first" in out and "second" in out


@pytest.mark.asyncio
async def test_agent_degrades_images_to_text(tmp_path: Path, monkeypatch) -> None:
    """The agent rewrites multimodal history to text via the VLM helper."""
    from copanion.core.agent import Agent
    from copanion.core.context import MessageRole

    agent = Agent(llm_client=object(), tools=[])

    png = _tiny_png(tmp_path / "a.png")
    agent.context.add_message(
        MessageRole.USER,
        build_user_content("what is this?", [ImageInput(source=str(png))]),
    )
    # Sanity: stored as list content with an image part.
    assert isinstance(agent.context.conversation_history[0].content, list)

    async def _fake_describe(source, prompt=None, *, settings=None, on_usage=None):
        return "a tiny test image"

    monkeypatch.setattr(
        "copanion.tools.vision.image_to_text.describe_image_source", _fake_describe
    )

    changed = await agent._degrade_images_to_text()

    assert changed is True
    msg = agent.context.conversation_history[0]
    assert isinstance(msg.content, str)
    assert "what is this?" in msg.content
    assert "a tiny test image" in msg.content
    assert msg.metadata.get("images_degraded_to_text") is True


@pytest.mark.asyncio
async def test_agent_degrade_noop_without_images(monkeypatch) -> None:
    from copanion.core.agent import Agent
    from copanion.core.context import MessageRole

    agent = Agent(llm_client=object(), tools=[])
    agent.context.add_message(MessageRole.USER, "plain text only")

    changed = await agent._degrade_images_to_text()

    assert changed is False
    assert agent.context.conversation_history[0].content == "plain text only"



# ── Phase 2: screenshot auto-attach drain ──────────────────────────────────

def _make_runner(context, exec_ctx):
    from copanion.core.tool_runner import ToolRunner

    async def _noop_execute(name, inp):  # pragma: no cover - unused here
        return ""

    return ToolRunner(
        tools={},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=_noop_execute,
        record_failure=lambda *a, **k: None,
        max_tool_concurrency=1,
        disable_parallel_tools=True,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10000,
    )


def test_drain_visual_observations_attaches_user_image_message(tmp_path: Path) -> None:
    from copanion.core.context import Context, MessageRole
    from copanion.core.execution_context import ExecutionContext

    png = _tiny_png(tmp_path / "shot.png")
    ctx = Context()
    exec_ctx = ExecutionContext(session_id="s", cwd=str(tmp_path))
    exec_ctx.pending_visual_observations.append(
        ImageInput(source=str(png), role="environment_observation")
    )
    runner = _make_runner(ctx, exec_ctx)

    runner._drain_visual_observations()

    # Observations consumed.
    assert exec_ctx.pending_visual_observations == []
    # A user message with image content-parts was appended.
    msgs = ctx.conversation_history
    assert len(msgs) == 1
    assert msgs[0].role == MessageRole.USER
    assert isinstance(msgs[0].content, list)
    assert any(p.get("type") == "image_url" for p in msgs[0].content)
    assert msgs[0].metadata.get("source") == "visual_observation"
    # Synthetic observation must NOT pollute the clean interaction log.
    assert ctx.interaction_history == []


def test_drain_no_observations_is_noop(tmp_path: Path) -> None:
    from copanion.core.context import Context
    from copanion.core.execution_context import ExecutionContext

    ctx = Context()
    exec_ctx = ExecutionContext(session_id="s", cwd=str(tmp_path))
    runner = _make_runner(ctx, exec_ctx)

    runner._drain_visual_observations()

    assert ctx.conversation_history == []


def test_execution_context_child_gets_fresh_observation_list(tmp_path: Path) -> None:
    from copanion.core.execution_context import ExecutionContext

    parent = ExecutionContext(session_id="p", cwd=str(tmp_path))
    parent.pending_visual_observations.append(ImageInput(source="/tmp/x.png"))
    child = parent.child(session_id="c")
    # Child must not share the parent's pending observations.
    assert child.pending_visual_observations == []
    parent.pending_visual_observations.clear()
    assert len(parent.pending_visual_observations) == 0


# ── Compaction must not crash on multimodal (list) content ─────────────────

def test_compaction_helpers_handle_multimodal_content(tmp_path: Path) -> None:
    """A multimodal USER message (list content) must not crash the
    char-based compaction summarizers (regression for ``.strip()`` on list)."""
    from copanion.core.context import Context, MessageRole
    from copanion.core.compaction.boundary import render_chunk_for_llm
    from copanion.core.compaction.runner import _recent_user_context

    png = _tiny_png(tmp_path / "a.png")
    ctx = Context()
    ctx.add_message(
        MessageRole.USER,
        build_user_content("describe this", [ImageInput(source=str(png))]),
    )
    ctx.add_message(MessageRole.ASSISTANT, "It is a tiny image.")

    # render_chunk_for_llm must extract the text and not raise.
    rendered = render_chunk_for_llm(ctx.conversation_history)
    assert "describe this" in rendered
    assert "tiny image" in rendered

    # _recent_user_context reads from a fake agent shell.
    class _FakeAgent:
        pass

    agent = _FakeAgent()
    agent.context = ctx
    out = _recent_user_context(agent)
    assert "describe this" in out


