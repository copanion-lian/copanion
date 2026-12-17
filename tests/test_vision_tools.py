"""Tests for vision tools (text2image, image2text)."""

import hashlib
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_vision_client_uses_injected_entra_token(monkeypatch):
    from copanion.tools.vision.client_factory import build_openai_client

    captured = {}

    def fake_client(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setenv("AZURE_OPENAI_TOKEN", "short-lived-token")
    monkeypatch.setattr("openai.AsyncAzureOpenAI", fake_client)
    monkeypatch.setattr(
        "azure.identity.ChainedTokenCredential",
        lambda *args, **kwargs: pytest.fail("credential chain must not be constructed"),
    )

    build_openai_client(
        "https://example.cognitiveservices.azure.com",
        "",
        api_type="EntraID",
        async_=True,
    )

    assert captured["azure_ad_token"] == "short-lived-token"
    assert "azure_ad_token_provider" not in captured
    assert captured["max_retries"] == 0


# ── TextToImageTool unit tests ───────────────────────────────────────

class TestTextToImageTool:
    """Tests for TextToImageTool that don't require an API call."""

    def _make_tool(self, base_path):
        from copanion.tools.vision.text_to_image import TextToImageTool
        return TextToImageTool(
            base_path=base_path,
            model="test-model",
            endpoint="https://example.com",
            api_type="APIKey",
            api_key="test-key",
        )

    def test_tool_metadata(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        assert tool.name == "text2image"
        assert "image" in tool.description.lower()
        schema = tool.input_schema
        assert "prompt" in schema["properties"]
        assert "output_dir" in schema["properties"]

    def test_path_traversal_blocked(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        with pytest.raises(ValueError, match="traversal"):
            tool._resolve_path("../../etc/passwd")

    def test_resolve_valid_path(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        result = tool._resolve_path("paper/figures")
        assert result == os.path.join(str(tmp_path), "paper", "figures")

    def test_resolve_absolute_path_within_base(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        abs_path = os.path.join(str(tmp_path), "research", "slug", "workspace", "paper", "figures")
        result = tool._resolve_path(abs_path)
        assert result == abs_path

    def test_resolve_absolute_path_outside_base_blocked(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        with pytest.raises(ValueError, match="traversal"):
            tool._resolve_path("/outside/base/path")

    def test_resolve_sibling_with_common_prefix_blocked(self, tmp_path):
        tool = self._make_tool(str(tmp_path / "base"))
        with pytest.raises(ValueError, match="traversal"):
            tool._resolve_path(str(tmp_path / "base-sibling" / "figures"))

    def test_resolve_relative_uses_active_workspace(self, tmp_path):
        """Relative paths should land under the active workspace, not base_path.

        This is the regression test for the bug where ``text2image`` dropped
        figures at ``<base_path>/paper/figures`` instead of the workspace's
        ``<base_path>/research/<slug>/workspace/paper/figures``, breaking
        the figure-path check in stage 11's ``on_complete`` validator.
        """
        from copanion.tools.vision.text_to_image import TextToImageTool

        ws = os.path.join(str(tmp_path), "research", "slug", "workspace")
        os.makedirs(ws, exist_ok=True)
        tool = TextToImageTool(
            base_path=str(tmp_path),
            model="test-model",
            endpoint="https://example.com",
            api_type="APIKey",
            api_key="test-key",
            get_active_workspace=lambda: ws,
        )
        result = tool._resolve_path("paper/figures")
        assert result == os.path.join(ws, "paper", "figures")

    def test_resolve_legacy_filebase_relative_does_not_double_prefix(self, tmp_path):
        """The auto-research validator's hint string passes a path
        relative to FILE_BASE_PATH (e.g. ``research/<slug>/workspace/paper/figures``).
        The resolver must detect that the path already includes the workspace
        prefix and resolve against ``base_path`` instead of doubling it.
        """
        from copanion.tools.vision.text_to_image import TextToImageTool

        ws = os.path.join(str(tmp_path), "research", "slug", "workspace")
        os.makedirs(ws, exist_ok=True)
        tool = TextToImageTool(
            base_path=str(tmp_path),
            model="test-model",
            endpoint="https://example.com",
            api_type="APIKey",
            api_key="test-key",
            get_active_workspace=lambda: ws,
        )
        # Legacy auto-research convention: path includes the workspace
        # prefix relative to FILE_BASE_PATH.
        result = tool._resolve_path("research/slug/workspace/paper/figures")
        # Must NOT double the prefix.
        assert result == os.path.join(
            str(tmp_path), "research", "slug", "workspace", "paper", "figures"
        )
        # Same starting prefix but different sub-path also handled.
        result2 = tool._resolve_path("research/slug/workspace/experiment/figures")
        assert result2 == os.path.join(
            str(tmp_path), "research", "slug", "workspace", "experiment", "figures"
        )

    def test_resolve_relative_falls_back_to_base_path_when_no_workspace(self, tmp_path):
        """When no active workspace is set, fall back to base_path
        (preserves the pre-fix behaviour for one-shot tasks)."""
        from copanion.tools.vision.text_to_image import TextToImageTool

        tool = TextToImageTool(
            base_path=str(tmp_path),
            model="test-model",
            endpoint="https://example.com",
            api_type="APIKey",
            api_key="test-key",
            get_active_workspace=lambda: None,
        )
        result = tool._resolve_path("paper/figures")
        assert result == os.path.join(str(tmp_path), "paper", "figures")

    def test_resolve_traversal_still_blocked_with_workspace(self, tmp_path):
        """Even with an active workspace, traversal that escapes ``base_path``
        must still raise. (Traversal that escapes the workspace but stays
        inside ``base_path`` is intentionally allowed — it's the same
        relaxation the original implementation had.)"""
        from copanion.tools.vision.text_to_image import TextToImageTool

        ws = os.path.join(str(tmp_path), "research", "slug", "workspace")
        tool = TextToImageTool(
            base_path=str(tmp_path),
            model="test-model",
            endpoint="https://example.com",
            api_type="APIKey",
            api_key="test-key",
            get_active_workspace=lambda: ws,
        )
        # Workspace is 3 levels deep under tmp_path, so 5x .. escapes
        # tmp_path entirely → must be blocked.
        with pytest.raises(ValueError, match="traversal"):
            tool._resolve_path("../../../../../etc/passwd")

    def test_resolve_workspace_callable_exception_falls_back_silently(self, tmp_path):
        """A broken ``get_active_workspace`` callable must not crash the tool;
        it should fall back to base_path."""
        from copanion.tools.vision.text_to_image import TextToImageTool

        def boom():
            raise RuntimeError("workspace lookup failed")

        tool = TextToImageTool(
            base_path=str(tmp_path),
            model="test-model",
            endpoint="https://example.com",
            api_type="APIKey",
            api_key="test-key",
            get_active_workspace=boom,
        )
        result = tool._resolve_path("paper/figures")
        assert result == os.path.join(str(tmp_path), "paper", "figures")

    def test_result_summary_uses_url_for_inline_markdown(self):
        """Regression test for the WebUI broken-image bug.

        The tool's result string is read by the LLM when composing its
        user-facing response. If the raw filesystem path appears next to
        a markdown image link with the same filename, the LLM sometimes
        builds ``![alt](D:\\...\\file.png)`` from the raw path — browsers
        cannot fetch local paths, so the image fails to render. The
        format must:
          1. Place the ``/download?path=…&inline=1`` URL inside the
             only ``![]()`` markdown in the output.
          2. Clearly label the raw paths as not-for-markdown.
        """
        from copanion.tools.vision.text_to_image import TextToImageTool

        # Simulate the Windows-path case from the bug report.
        png = r"D:\VSCode-workspace\runtime\copanion002\deliverables\cafe_collage.png"
        out = TextToImageTool._format_result_summary(
            filename="cafe_collage",
            png_path=png,
            pdf_path=r"D:\VSCode-workspace\runtime\copanion002\deliverables\cafe_collage.pdf",
            manifest_path=r"D:\…\cafe_collage_manifest.json",
            revised_prompt="A 2x2 collage…",
        )

        # The only ``![]()`` markdown link in the output must point at
        # the /download URL — never at a raw path.
        import re
        image_links = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", out)
        assert len(image_links) == 1, f"expected exactly 1 image link, got {image_links}"
        assert image_links[0].startswith("/download?path="), image_links[0]
        assert "&inline=1" in image_links[0]
        assert "D:\\" not in image_links[0]
        # And the raw path must be clearly labeled with safe usage:
        # markdown image link requires the URL form; LaTeX/scripts use the raw path.
        assert "TO SHOW THE IMAGE IN A CHAT-PANEL" in out
        assert "LaTeX \\includegraphics" in out
        # The instruction text must NOT itself contain a literal markdown
        # image link pattern (otherwise the regex above matches it as a
        # fake link).
        assert out.count("![") == 1, f"expected exactly one ![ in output, got {out.count('![')}"

    def test_result_summary_handles_failed_pdf(self):
        from copanion.tools.vision.text_to_image import TextToImageTool

        out = TextToImageTool._format_result_summary(
            filename="x",
            png_path="/tmp/x.png",
            pdf_path="",
            manifest_path="/tmp/x_manifest.json",
            revised_prompt="",
        )
        assert "(derivation failed)" in out
        assert "Revised prompt" not in out  # empty revised_prompt suppressed

    @pytest.mark.asyncio
    async def test_manifest_hash_binds_generated_outputs(self, tmp_path):
        from io import BytesIO

        from PIL import Image

        tool = self._make_tool(str(tmp_path))
        buffer = BytesIO()
        Image.new("RGB", (8, 6), "white").save(buffer, format="PNG")
        png_bytes = buffer.getvalue()

        with (
            patch.object(tool, "_build_client", return_value=object()),
            patch.object(
                tool,
                "_generate",
                new=AsyncMock(return_value=(png_bytes, "revised")),
            ),
        ):
            result = await tool.execute(
                prompt="A test framework figure",
                output_dir="paper/figures",
                filename="main_figure",
            )

        manifest_path = tmp_path / "paper/figures/main_figure_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        png_path = tmp_path / manifest["output_file"]
        pdf_path = tmp_path / manifest["pdf_file"]

        assert "Error" not in result
        assert manifest["schema_version"] == 2
        assert manifest["output_sha256"] == hashlib.sha256(png_path.read_bytes()).hexdigest()
        assert manifest["pdf_sha256"] == hashlib.sha256(pdf_path.read_bytes()).hexdigest()

    @pytest.mark.asyncio
    async def test_generation_refuses_in_place_overwrite(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        figures = tmp_path / "paper/figures"
        figures.mkdir(parents=True)
        original = figures / "main_figure.png"
        original.write_bytes(b"reviewed image")

        with patch.object(tool, "_build_client") as build_client:
            result = await tool.execute(
                prompt="Emergency replacement",
                output_dir="paper/figures",
                filename="main_figure",
            )

        assert "refusing to overwrite" in result
        assert original.read_bytes() == b"reviewed image"
        build_client.assert_not_called()

    @pytest.mark.asyncio
    async def test_generation_allows_prewritten_prompt_companion(self, tmp_path):
        from io import BytesIO

        from PIL import Image

        tool = self._make_tool(str(tmp_path))
        figures = tmp_path / "paper/figures"
        figures.mkdir(parents=True)
        prompt_path = figures / "main_figure_prompt.md"
        prompt_path.write_text("Detailed draft prompt", encoding="utf-8")
        buffer = BytesIO()
        Image.new("RGB", (8, 6), "white").save(buffer, format="PNG")

        with (
            patch.object(tool, "_build_client", return_value=object()),
            patch.object(
                tool,
                "_generate",
                new=AsyncMock(return_value=(buffer.getvalue(), "")),
            ),
        ):
            result = await tool.execute(
                prompt="Detailed draft prompt",
                output_dir="paper/figures",
                filename="main_figure",
            )

        assert "Error" not in result
        assert (figures / "main_figure.png").is_file()
        assert (figures / "main_figure_manifest.json").is_file()

    @pytest.mark.asyncio
    async def test_generation_rejects_path_bearing_filename(self, tmp_path):
        tool = self._make_tool(str(tmp_path))

        with patch.object(tool, "_build_client") as build_client:
            result = await tool.execute(
                prompt="test",
                output_dir="paper/figures",
                filename="../main_figure",
            )

        assert "base filename" in result
        build_client.assert_not_called()

    def test_to_dict_format(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        d = tool.to_dict()
        assert d["type"] == "function"
        assert d["function"]["name"] == "text2image"
        assert "parameters" in d["function"]

    def test_normalise_size_valid_passthrough(self, tmp_path):
        from copanion.tools.vision.text_to_image import TextToImageTool
        for s in ("1024x1024", "1024x1536", "1536x1024", "auto"):
            assert TextToImageTool._normalise_size(s) == s

    def test_normalise_size_corrects_1792(self, tmp_path):
        from copanion.tools.vision.text_to_image import TextToImageTool
        assert TextToImageTool._normalise_size("1792x1024") == "1536x1024"
        assert TextToImageTool._normalise_size("1024x1792") == "1024x1536"

    def test_normalise_size_unknown_falls_back(self, tmp_path):
        from copanion.tools.vision.text_to_image import TextToImageTool
        assert TextToImageTool._normalise_size("999x999") == "auto"


# ── ImageToTextTool unit tests ───────────────────────────────────────

class TestImageToTextTool:
    """Tests for the generic ImageToTextTool (VLM)."""

    def _make_tool(self, base_path, **overrides):
        from copanion.tools.vision.image_to_text import ImageToTextTool
        defaults = dict(
            base_path=base_path,
            model="gpt-4-turbo",
            endpoint="https://example.openai.azure.com",
            api_type="APIKey",
            api_key="test-key",
        )
        defaults.update(overrides)
        return ImageToTextTool(**defaults)

    def _create_png(self, path, width=1024, height=1024):
        from PIL import Image
        img = Image.new("RGB", (width, height), color="white")
        img.save(path)

    def test_tool_metadata(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        assert tool.name == "image2text"
        schema = tool.input_schema
        assert "image_path" in schema["properties"]
        assert "prompt" in schema["properties"]
        assert "prompt_file" in schema["properties"]
        assert "prompt_vars" in schema["properties"]
        assert "system_prompt" not in schema["properties"]
        # image_path is required; prompt is not (prompt_file can substitute)
        assert "image_path" in schema.get("required", [])

    def test_path_traversal_blocked(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        with pytest.raises(ValueError, match="traversal"):
            tool._resolve("../../../etc")

    def test_resolve_valid_path(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        result = tool._resolve("paper/figures/main_figure.png")
        assert result == os.path.join(str(tmp_path), "paper", "figures", "main_figure.png")

    def test_resolve_absolute_path_within_base(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        abs_path = os.path.join(str(tmp_path), "research", "slug", "workspace", "paper", "figures", "img.png")
        result = tool._resolve(abs_path)
        assert result == abs_path

    def test_resolve_absolute_path_outside_base_blocked(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        with pytest.raises(ValueError, match="traversal"):
            tool._resolve("/outside/base/path/img.png")

    @pytest.mark.asyncio
    async def test_missing_image_returns_error(self, tmp_path):
        tool = self._make_tool(str(tmp_path))
        result = await tool.execute(
            image_path="paper/figures/main_figure.png",
            prompt="Describe this image.",
        )
        assert "Error" in result
        assert "not found" in result

    @pytest.mark.asyncio
    async def test_returns_vlm_response(self, tmp_path):
        """Mock the async OpenAI client and verify response passthrough."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "main_figure.png"))

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "This is a framework diagram."

        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        with patch.object(tool, "_build_async_client", return_value=mock_client):
            result = await tool.execute(
                image_path="paper/figures/main_figure.png",
                prompt="Describe this image.",
            )

        assert result == "This is a framework diagram."

    @pytest.mark.asyncio
    async def test_only_user_message_sent(self, tmp_path):
        """Verify only a user message (no system message) is sent."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "main_figure.png"))

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "OK"

        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        with patch.object(tool, "_build_async_client", return_value=mock_client):
            await tool.execute(
                image_path="paper/figures/main_figure.png",
                prompt="Describe.",
            )

        call_args = mock_client.chat.completions.create.call_args
        messages = call_args.kwargs["messages"]
        assert len(messages) == 1
        assert messages[0]["role"] == "user"

    @pytest.mark.asyncio
    async def test_vlm_api_error(self, tmp_path):
        """API error returns error message, doesn't raise."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "main_figure.png"))

        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(
            side_effect=RuntimeError("API timeout")
        )

        with patch.object(tool, "_build_async_client", return_value=mock_client):
            result = await tool.execute(
                image_path="paper/figures/main_figure.png",
                prompt="Describe.",
            )

        assert "Error" in result
        assert "API timeout" in result

    @pytest.mark.asyncio
    async def test_prompt_file_used_verbatim(self, tmp_path):
        """prompt_file content is loaded verbatim, not paraphrased."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "img.png"))

        # Write a prompt template with a placeholder
        tpl = tmp_path / "review.txt"
        tpl.write_text("Review context={paper_context} caption={caption}", encoding="utf-8")

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "OK"
        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        with patch.object(tool, "_build_async_client", return_value=mock_client):
            await tool.execute(
                image_path="paper/figures/img.png",
                prompt_file=str(tpl),
                prompt_vars={"paper_context": "MY_CTX", "caption": "MY_CAP"},
            )

        call_args = mock_client.chat.completions.create.call_args
        messages = call_args.kwargs["messages"]
        text_part = messages[0]["content"][0]["text"]
        assert text_part == "Review context=MY_CTX caption=MY_CAP"

    @pytest.mark.asyncio
    async def test_prompt_file_overrides_prompt(self, tmp_path):
        """When both prompt and prompt_file are given, prompt_file wins."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "img.png"))

        tpl = tmp_path / "tpl.txt"
        tpl.write_text("FROM FILE", encoding="utf-8")

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "OK"
        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        with patch.object(tool, "_build_async_client", return_value=mock_client):
            await tool.execute(
                image_path="paper/figures/img.png",
                prompt="INLINE PROMPT",
                prompt_file=str(tpl),
            )

        text_part = mock_client.chat.completions.create.call_args.kwargs["messages"][0]["content"][0]["text"]
        assert text_part == "FROM FILE"

    @pytest.mark.asyncio
    async def test_prompt_file_missing_returns_error(self, tmp_path):
        """Non-existent prompt_file returns an error string."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "img.png"))

        result = await tool.execute(
            image_path="paper/figures/img.png",
            prompt_file=str(tmp_path / "nonexistent.txt"),
        )
        assert "Error" in result
        assert "prompt_file" in result

    @pytest.mark.asyncio
    async def test_prompt_file_outside_base_path(self, tmp_path):
        """prompt_file can be outside base_path (e.g. in skill dir)."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        skill_dir = tmp_path / "skills" / "auto-research" / "templates"
        skill_dir.mkdir(parents=True)
        tool = self._make_tool(str(workspace))

        fig_dir = workspace / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "img.png"))

        # Template lives outside workspace, in the skill directory
        tpl = skill_dir / "review.txt"
        tpl.write_text("SKILL TEMPLATE ctx={paper_context}", encoding="utf-8")

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "OK"
        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        with patch.object(tool, "_build_async_client", return_value=mock_client):
            await tool.execute(
                image_path="paper/figures/img.png",
                prompt_file=str(tpl),
                prompt_vars={"paper_context": "CTX"},
            )

        text_part = mock_client.chat.completions.create.call_args.kwargs["messages"][0]["content"][0]["text"]
        assert text_part == "SKILL TEMPLATE ctx=CTX"

    @pytest.mark.asyncio
    async def test_no_prompt_no_file_returns_error(self, tmp_path):
        """Neither prompt nor prompt_file returns an error string."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "img.png"))

        result = await tool.execute(image_path="paper/figures/img.png")
        assert "Error" in result

    @pytest.mark.asyncio
    async def test_prompt_file_preserves_extra_braces(self, tmp_path):
        """Double-braces in the template survive substitution."""
        tool = self._make_tool(str(tmp_path))
        fig_dir = tmp_path / "paper" / "figures"
        fig_dir.mkdir(parents=True)
        self._create_png(str(fig_dir / "img.png"))

        tpl = tmp_path / "tpl.txt"
        tpl.write_text('{{"key": "val"}} and {var}', encoding="utf-8")

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "OK"
        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        with patch.object(tool, "_build_async_client", return_value=mock_client):
            await tool.execute(
                image_path="paper/figures/img.png",
                prompt_file=str(tpl),
                prompt_vars={"var": "FILLED"},
            )

        text_part = mock_client.chat.completions.create.call_args.kwargs["messages"][0]["content"][0]["text"]
        assert text_part == '{"key": "val"} and FILLED'
