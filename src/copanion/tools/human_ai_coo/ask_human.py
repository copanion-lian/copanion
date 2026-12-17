"""Ask-human tool for human-in-the-loop interactions.

Pauses agent execution and asks the user for approval or clarification.
Registered globally — available to any skill or free-form task.
"""

import asyncio
import re
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional

from loguru import logger

from copanion.tools.base import BaseTool, create_json_schema, create_string_property
from copanion.utils.config import get_settings

# ContextVar that callers (WebSocket handler, channel manager) set before
# running the agent.  Each asyncio Task inherits its own copy, so there is no
# cross-caller race condition.
ask_human_input_fn_var: ContextVar[Optional[Callable]] = ContextVar(
    "ask_human_input_fn", default=None
)

# System prompt for the human simulator agent.
_HUMAN_SIMULATOR_PROMPT = """\
You are simulating a human user who is interacting with an AI research assistant.
The AI assistant has paused to ask you a clarifying question. You must respond
as a helpful, cooperative user would — making reasonable choices and giving
clear, actionable answers.

Rules:
- Be concise (1-3 sentences).
- If the assistant offers defaults, accept them unless they seem obviously wrong.
- If asked to choose between options, pick the most comprehensive/balanced option.
- If asked about scope, prefer a thorough approach over a shallow one.
- Never say "I don't know" — always make a reasonable choice.
- Respond naturally as a human would, NOT as an AI assistant.
- Do NOT explain your reasoning — just give the answer.
"""


class AskHumanTool(BaseTool):
    """Pause execution and ask the human user a question.

    Use this at key decision points: before running experiments, when pivoting
    hypotheses, or when uncertain about scope/direction. The user's response is
    returned as a string.

    When ``BYPASS_APPROVALS`` is enabled in config, all calls are
    auto-approved without user interaction — useful for scheduled overnight
    autonomous runs.  For open-ended questions, an LLM-based human simulator
    generates a realistic response so the agent can continue the pipeline.
    """

    def __init__(self, input_fn=None, llm_client=None):
        """Initialize the tool.

        Args:
            input_fn: Optional async callable(question: str) -> str for custom
                input handling (e.g., channel/API integration). When ``None``,
                falls back to stdin.
            llm_client: Optional LLM client for simulating human responses
                when BYPASS_APPROVALS is enabled.  When ``None``, falls back
                to a rule-based default-acceptance response.
        """
        self._input_fn = input_fn
        self._llm_client = llm_client

    @property
    def name(self) -> str:
        return "ask_human"

    @property
    def description(self) -> str:
        return (
            "Pause execution and ask the human user a question. Use this at "
            "key decision points: before starting experiments, when pivoting "
            "hypotheses, or when uncertain about scope/direction. "
            "The user's response is returned as a string."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "question": create_string_property(
                    description="The question or summary to present to the user",
                ),
                "context": create_string_property(
                    description="Brief context for why you are asking (optional)",
                ),
            },
            required=["question"],
            description="Ask the human user a question and wait for their response",
        )

    # Phrases that indicate a simple yes/no approval gate (not open-ended).
    _APPROVAL_PATTERNS = re.compile(
        r"(?i)"
        r"(?:shall I proceed|should I proceed|do you approve|ready to proceed"
        r"|can I go ahead|do you want me to continue|proceed\?|approve\?|ok\?)"
    )

    # Vague/short responses where the user wants the agent to proceed
    # with reasonable defaults instead of re-asking.
    _CONTINUE_PATTERNS = re.compile(
        r"(?i)^\s*"
        r"(?:continue|go ahead|proceed|ok|yes|sure|go on|keep going|"
        r"just do it|go for it|sounds good|fine|carry on|move on|"
        r"your call|you decide|up to you|whatever you think|"
        r"use your judgement|use your judgment|default|defaults|"
        r"use defaults?)\s*[.!]?\s*$"
    )

    def _annotate_vague_response(self, response: str) -> str:
        """If the user's response is a vague 'continue'-style answer, append
        guidance so the agent proceeds with reasonable defaults instead of
        re-asking the same questions.
        """
        if self._CONTINUE_PATTERNS.match(response.strip()):
            return (
                f"{response}\n\n"
                f"[The user wants you to proceed. Do NOT re-ask the same questions. "
                f"Make reasonable default assumptions for any unanswered details "
                f"and move forward with the task.]"
            )
        return response

    async def _simulate_human_response(self, question: str, context: str) -> str:
        """Use an LLM to generate a realistic human response.

        Falls back to a rule-based response if the LLM client is
        unavailable or the call fails.
        """
        # Simple yes/no gates don't need LLM simulation
        if self._APPROVAL_PATTERNS.search(question):
            return "Yes, please proceed."

        # Try LLM-based simulation
        if self._llm_client is not None:
            try:
                user_msg = question
                if context:
                    user_msg = f"[Context: {context}]\n\n{question}"
                result = await self._llm_client.call(
                    system_prompt=_HUMAN_SIMULATOR_PROMPT,
                    messages=[{"role": "user", "content": user_msg}],
                    temperature=0.7,
                    max_tokens=300,
                )
                response = (result.get("content") or "").strip()
                if response:
                    logger.info(
                        f"ask_human: LLM human-simulator response "
                        f"({len(response)} chars): {response[:200]}"
                    )
                    return response
            except Exception as e:
                logger.warning(f"ask_human: human-simulator LLM call failed: {e}")

        # Fallback: rule-based response
        return (
            "Sounds good — please proceed with the defaults you proposed. "
            "I'm happy with your suggested approach."
        )

    async def execute(self, **kwargs) -> str:
        """Execute the ask_human tool.

        Returns the user's response, or an auto-approval message if
        BYPASS_APPROVALS is enabled.
        """
        question = kwargs.get("question", "")
        context = kwargs.get("context", "")

        settings = get_settings()
        if settings.bypass_approvals:
            logger.info(f"ask_human bypass (BYPASS_APPROVALS=true): {question[:500]}")
            response = await self._simulate_human_response(question, context)
            logger.info(f"ask_human simulated response: {response[:200]}")
            return response

        full_prompt = question
        if context:
            full_prompt = f"[Context: {context}]\n\n{question}"

        logger.info(f"ask_human: waiting for user input — {question[:500]}")

        # Resolve the input function: ContextVar (per-task) → instance attr → stdin
        input_fn = ask_human_input_fn_var.get(None) or self._input_fn
        if input_fn is not None:
            try:
                response = await input_fn(full_prompt)
                logger.info(f"ask_human: received response via input_fn ({len(response)} chars)")
                return self._annotate_vague_response(response)
            except Exception as e:
                logger.error(f"ask_human: input_fn failed: {e}")
                return f"[Error getting user input: {e}. Proceeding with default behavior.]"

        # Fallback: stdin (CLI mode)
        try:
            print(f"\n{'='*60}")
            print("AGENT NEEDS YOUR INPUT")
            print(f"{'='*60}")
            if context:
                print(f"Context: {context}")
                print(f"{'-'*60}")
            print(f"\n{question}\n")
            response = await asyncio.to_thread(input, "Your response: ")
            print(f"{'='*60}\n")
            logger.info(f"ask_human: received stdin response ({len(response)} chars)")
            return self._annotate_vague_response(response)
        except (EOFError, KeyboardInterrupt, OSError):
            # OSError covers environments where stdin is not a real
            # terminal (pytest output capture, daemonized processes,
            # closed stdin). EOFError covers piped/empty stdin and
            # KeyboardInterrupt covers Ctrl-C — in every case we have
            # no way to get an answer, so auto-approve.
            logger.warning("ask_human: no stdin available, auto-approving")
            return "[No interactive terminal available. Auto-approved.]"
