"""Tests for ask_human tool."""

import pytest
import pytest_asyncio
from unittest.mock import patch, AsyncMock

from copanion.tools.human_ai_coo.ask_human import AskHumanTool


pytestmark = pytest.mark.asyncio(loop_scope="module")


class TestAskHumanTool:
    """Test suite for ask_human tool."""

    def test_tool_metadata(self):
        tool = AskHumanTool()
        assert tool.name == "ask_human"
        assert "question" in tool.input_schema["properties"]
        assert "question" in tool.input_schema["required"]
        assert tool.description  # non-empty

    def test_to_dict_format(self):
        tool = AskHumanTool()
        d = tool.to_dict()
        assert d["type"] == "function"
        assert d["function"]["name"] == "ask_human"
        assert "parameters" in d["function"]

    async def test_bypass_approvals_yes_no_question(self):
        """When BYPASS_APPROVALS=True with a yes/no gate, should auto-approve."""
        tool = AskHumanTool()
        with patch("copanion.tools.human_ai_coo.ask_human.get_settings") as mock_settings:
            mock_settings.return_value.bypass_approvals = True
            result = await tool.execute(
                question="Should I proceed with experiments?",
                context="Novelty check passed",
            )
        assert "proceed" in result.lower()

    async def test_bypass_approvals_open_ended_question_with_llm(self):
        """When BYPASS_APPROVALS=True with open-ended question and llm_client,
        should use LLM simulator to generate a human-like response."""
        mock_llm = AsyncMock()
        mock_llm.call.return_value = {
            "content": "Let's go with closed-source models and an overall balanced comparison.",
        }
        tool = AskHumanTool(llm_client=mock_llm)
        with patch("copanion.tools.human_ai_coo.ask_human.get_settings") as mock_settings:
            mock_settings.return_value.bypass_approvals = True
            result = await tool.execute(
                question="1. Do you want closed-source or open-source LLMs?\n2. Focus area?",
                context="Scope verification",
            )
        assert "closed-source" in result.lower()
        mock_llm.call.assert_called_once()

    async def test_bypass_approvals_open_ended_no_llm_falls_back(self):
        """When BYPASS_APPROVALS=True with open-ended question but no llm_client,
        should fall back to rule-based default acceptance."""
        tool = AskHumanTool()  # no llm_client
        with patch("copanion.tools.human_ai_coo.ask_human.get_settings") as mock_settings:
            mock_settings.return_value.bypass_approvals = True
            result = await tool.execute(
                question="1. Do you want closed-source or open-source LLMs?\n2. Focus area?",
                context="Scope verification",
            )
        assert "proceed" in result.lower() or "default" in result.lower()

    async def test_custom_input_fn(self):
        """When a custom input_fn is provided, should use it."""
        async def mock_input(prompt: str) -> str:
            return "Yes, proceed with plan A"

        tool = AskHumanTool(input_fn=mock_input)
        with patch("copanion.tools.human_ai_coo.ask_human.get_settings") as mock_settings:
            mock_settings.return_value.bypass_approvals = False
            result = await tool.execute(
                question="Which hypothesis should we test first?",
            )
        assert result == "Yes, proceed with plan A"

    async def test_custom_input_fn_with_context(self):
        """Context should be passed to input_fn in the prompt."""
        received_prompts = []

        async def mock_input(prompt: str) -> str:
            received_prompts.append(prompt)
            return "Approved"

        tool = AskHumanTool(input_fn=mock_input)
        with patch("copanion.tools.human_ai_coo.ask_human.get_settings") as mock_settings:
            mock_settings.return_value.bypass_approvals = False
            await tool.execute(
                question="Proceed?",
                context="3 hypotheses generated",
            )
        assert len(received_prompts) == 1
        assert "3 hypotheses generated" in received_prompts[0]
        assert "Proceed?" in received_prompts[0]

    async def test_custom_input_fn_error_returns_graceful_message(self):
        """If custom input_fn raises, should return an error message."""
        async def failing_input(prompt: str) -> str:
            raise ConnectionError("Channel disconnected")

        tool = AskHumanTool(input_fn=failing_input)
        with patch("copanion.tools.human_ai_coo.ask_human.get_settings") as mock_settings:
            mock_settings.return_value.bypass_approvals = False
            result = await tool.execute(question="Test?")
        assert "Error" in result
        assert "Channel disconnected" in result

    async def test_stdin_fallback_eof(self):
        """When no stdin and no custom fn, should auto-approve."""
        tool = AskHumanTool()  # no input_fn
        with patch("copanion.tools.human_ai_coo.ask_human.get_settings") as mock_settings:
            mock_settings.return_value.bypass_approvals = False
            # Simulate EOFError from input() (no terminal available)
            with patch("asyncio.get_event_loop") as mock_loop:
                mock_executor = AsyncMock(side_effect=EOFError())
                mock_loop.return_value.run_in_executor = mock_executor
                result = await tool.execute(question="Test question")
        assert "Auto-approved" in result
