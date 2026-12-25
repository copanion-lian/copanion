"""Backbone model runtime for Agent-compatible loops."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger

from copanion.core.exceptions import (
    ContentFilterError,
    ContextLengthExceededError,
    VisionNotSupportedError,
)
from copanion.llm.base import CachePolicy
from copanion.llm.model_selection import current_reasoning_effort_override
from copanion.llm.thinking import ThinkingPolicy
from copanion.utils.config import get_settings


class ToolCallBatch(list):
    """List-compatible tool calls with provider round-trip metadata."""

    def __init__(
        self,
        calls,
        *,
        reasoning_details=None,
        reasoning_content: str = "",
        model: str = "",
    ):
        super().__init__(calls)
        self.reasoning_details = reasoning_details
        self.reasoning_content = reasoning_content
        # The model that produced the reasoning payload; it is only replayed
        # to that same model.
        self.model = model


class AgentBackboneModelRuntime:
    """Own the current Agent model-call policy outside ``Agent`` itself.

    The refactor goal is that loop strategies ask for "a model call with
    tools" without reimplementing provider details. This runtime preserves the
    production behavior that used to sit in ``Agent._call_llm``: proactive
    image degradation, provider cache fingerprints, thinking policy, context
    emergency compaction, vision fallback, timeout retry, and cost accounting.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def build_cache_policy(self) -> Optional[CachePolicy]:
        try:
            settings = get_settings()
            if not getattr(settings, "agent_cache_policy_enabled", True):
                return None
        except Exception:
            pass
        return CachePolicy(enabled=True)

    def build_thinking_policy(self) -> Optional[ThinkingPolicy]:
        try:
            settings = get_settings()
        except Exception:
            return None
        # A per-run effort (web UI selection) wins over the configured default.
        policy = ThinkingPolicy.from_config(
            settings,
            effort=current_reasoning_effort_override(),
        )
        return policy if policy.mode != "disabled" else None

    async def call_with_tools(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        rebuild_provider_input: Optional[
            Callable[[], Tuple[str, List[Dict[str, Any]]]]
        ] = None,
    ) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
        """Call the backbone with tools and production retry/policy behavior.

        This method intentionally remains Agent-compatible because it is the
        central place that knows how Copanion prepares tool schemas, retries
        after context/content/vision failures, observes cache fingerprints, and
        accounts usage cost. Other loop strategies should use the
        ``ModelService`` wrapper instead of bypassing this policy.
        """

        agent = self.agent
        tools_list = agent.get_tools() if agent.tools else None
        provider_input_rebuilt = False

        def rebuild() -> None:
            nonlocal system_prompt, messages, tools_list, provider_input_rebuilt
            if rebuild_provider_input is not None:
                system_prompt, messages = rebuild_provider_input()
            else:
                messages = agent.context.get_conversation_history()
            tools_list = agent.get_tools() if agent.tools else None
            provider_input_rebuilt = True
            agent.context.checkpoint()

        if agent._should_degrade_images_proactively():
            try:
                if await agent._degrade_images_to_text():
                    logger.info(
                        "Proactively converted images to text "
                        f"(vision mode={agent._resolve_vision_input_mode()})"
                    )
                    rebuild()
            except Exception:
                logger.debug(
                    "proactive image->text degradation failed; sending as-is",
                    exc_info=True,
                )

        cache_policy = self.build_cache_policy()
        thinking_policy = self.build_thinking_policy()
        fingerprint: Optional[str] = None
        fingerprint_segments: Optional[Dict[str, Any]] = None

        def refresh_cache_fingerprint() -> None:
            nonlocal fingerprint, fingerprint_segments
            if not (cache_policy and cache_policy.enabled):
                return
            try:
                from copanion.llm.cache_fingerprint import (
                    CacheFingerprintTracker,
                    compute_cacheable_fingerprint_with_segments,
                )

                if agent._cache_tracker is None:
                    agent._cache_tracker = CacheFingerprintTracker()
                fingerprint, fingerprint_segments = (
                    compute_cacheable_fingerprint_with_segments(
                        system_prompt,
                        tools_list,
                        messages[:-1] if messages else [],
                    )
                )
            except Exception:
                logger.exception("cache_fingerprint: failed to compute")

        refresh_cache_fingerprint()
        provider_input_rebuilt = False
        # Compaction and image degradation can mutate messages in place. Save
        # the effective conversation before waiting on the provider.
        agent.context.checkpoint()

        try:
            response = await agent.llm_client.call(
                system_prompt=system_prompt,
                messages=messages,
                tools=tools_list,
                temperature=agent.temperature,
                cache_policy=cache_policy,
                thinking_policy=thinking_policy,
            )
        except ContextLengthExceededError:
            logger.warning(
                "Context length exceeded  - running emergency autocompact and retrying"
            )
            await agent._emergency_compact_and_retry_setup()
            rebuild()
            response = await agent.llm_client.call(
                system_prompt=system_prompt,
                messages=messages,
                tools=agent.get_tools() if agent.tools else None,
                temperature=agent.temperature,
                cache_policy=cache_policy,
                thinking_policy=thinking_policy,
            )
        except ContentFilterError:
            logger.warning(
                "Content filter rejected prompt  - running emergency "
                "autocompact and retrying"
            )
            await agent._emergency_compact_and_retry_setup()
            rebuild()
            try:
                response = await agent.llm_client.call(
                    system_prompt=system_prompt,
                    messages=messages,
                    tools=agent.get_tools() if agent.tools else None,
                    temperature=agent.temperature,
                    cache_policy=cache_policy,
                    thinking_policy=thinking_policy,
                )
            except ContentFilterError:
                logger.error(
                    "Content filter rejected prompt again after compaction "
                    " - cannot recover; ending task"
                )
                raise
        except VisionNotSupportedError:
            if agent._resolve_vision_input_mode() == "native":
                logger.error(
                    "Model rejected native image input and LLM_VISION_INPUT="
                    "native disallows auto-degradation; surfacing the error"
                )
                raise
            agent._model_vision_unsupported = True
            logger.warning(
                "Model does not support image input  - converting images to "
                "text via image2text and retrying"
            )
            degraded = await agent._degrade_images_to_text()
            if not degraded:
                raise
            rebuild()
            response = await agent.llm_client.call(
                system_prompt=system_prompt,
                messages=messages,
                tools=agent.get_tools() if agent.tools else None,
                temperature=agent.temperature,
                cache_policy=cache_policy,
                thinking_policy=thinking_policy,
            )
        except Exception as exc:
            import openai

            is_timeout = isinstance(
                exc,
                (openai.APITimeoutError, openai.APIConnectionError),
            )
            if not is_timeout:
                try:
                    import httpx

                    is_timeout = isinstance(
                        exc,
                        (httpx.TimeoutException, httpx.ConnectError),
                    )
                except ImportError:
                    pass
            if not is_timeout:
                raise
            logger.warning(
                f"LLM call timed out ({type(exc).__name__})  - running "
                "emergency autocompact and retrying"
            )
            await agent._emergency_compact_and_retry_setup()
            rebuild()
            response = await agent.llm_client.call(
                system_prompt=system_prompt,
                messages=messages,
                tools=agent.get_tools() if agent.tools else None,
                temperature=agent.temperature,
                cache_policy=cache_policy,
                thinking_policy=thinking_policy,
            )

        if provider_input_rebuilt:
            refresh_cache_fingerprint()
        local_token_estimate = self._estimate_local_context_tokens(
            system_prompt=system_prompt,
            tools=tools_list,
        )
        self._observe_context_usage(
            response=response,
            local_token_estimate=local_token_estimate,
        )
        self._report_context_usage(
            response=response,
            system_prompt=system_prompt,
            messages=messages,
            tools=tools_list,
        )
        self._observe_cache_fingerprint(
            response=response,
            fingerprint=fingerprint,
            fingerprint_segments=fingerprint_segments,
            local_token_estimate=local_token_estimate,
        )
        agent._account_llm_cost(response)
        tool_calls = response.get("tool_calls")
        if tool_calls is not None:
            tool_calls = ToolCallBatch(
                tool_calls,
                reasoning_details=response.get("reasoning_details"),
                reasoning_content=str(response.get("reasoning_replay") or ""),
                model=str(response.get("_model") or ""),
            )
        return response.get("content", ""), tool_calls

    def _estimate_local_context_tokens(
        self,
        *,
        system_prompt: str,
        tools: Optional[List[Dict[str, Any]]],
    ) -> Optional[int]:
        try:
            from copanion.core.compaction.runner import _estimate_local_prompt_tokens

            return _estimate_local_prompt_tokens(
                self.agent,
                system_prompt=system_prompt,
                tools=tools,
            )
        except Exception:
            logger.exception("context_usage: failed to estimate provider input")
            return None

    @staticmethod
    def _input_tokens(response: Dict[str, Any]) -> int:
        """Input tokens the provider reported for a call, 0 when it did not."""
        usage = response.get("usage") or {}
        for field in ("input_tokens", "prompt_tokens"):
            value = usage.get(field)
            if isinstance(value, bool):
                continue
            try:
                candidate = int(value or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if candidate > 0:
                return candidate
        return 0

    def _report_context_usage(
        self,
        *,
        response: Dict[str, Any],
        system_prompt: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
    ) -> None:
        """Keep what fills the context window and tell the interface about it."""
        try:
            input_tokens = self._input_tokens(response)
            if input_tokens <= 0:
                return
            from copanion.core.context_usage import measure_context

            usage = measure_context(
                self.agent,
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                input_tokens=input_tokens,
            )
            self.agent.context.usage = usage
            execution = getattr(self.agent, "_exec_ctx", None)
            emit = getattr(execution, "on_tool_event", None)
            # A subagent has a context of its own, not the one on screen.
            if emit is not None and getattr(execution, "subagent_depth", 0) == 0:
                emit({"type": "context_usage", **usage})
        except Exception:
            logger.exception("context_usage: failed to report the parts")

    def _observe_context_usage(
        self,
        *,
        response: Dict[str, Any],
        local_token_estimate: Optional[int],
    ) -> None:
        """Anchor context accounting to backbone input usage from the provider."""
        if local_token_estimate is None:
            return
        try:
            input_tokens = self._input_tokens(response)
            if input_tokens <= 0:
                return

            self.agent.context.record_server_token_usage(
                input_tokens=input_tokens,
                local_tokens=local_token_estimate,
            )
        except Exception:
            logger.exception("context_usage: failed to record provider observation")

    def _observe_cache_fingerprint(
        self,
        *,
        response: Dict[str, Any],
        fingerprint: Optional[str],
        fingerprint_segments: Optional[Dict[str, Any]],
        local_token_estimate: Optional[int],
    ) -> None:
        agent = self.agent
        if fingerprint is None or agent._cache_tracker is None:
            return

        usage = response.get("usage") or {}
        internal_est: Optional[int] = None
        max_ctx: Optional[int] = None
        try:
            from copanion.utils.config import get_settings as _get_settings

            internal_est = (
                agent.context.active_context_tokens(local_token_estimate)
                if local_token_estimate is not None
                else None
            )
            client_max = int(
                getattr(getattr(agent, "llm_client", None), "max_context_tokens", 0) or 0
            )
            settings_max = int(
                getattr(_get_settings(), "llm_max_context_tokens", 0) or 0
            )
            max_ctx = (client_max or settings_max) or None
        except Exception:
            internal_est = None
            max_ctx = None

        try:
            agent._cache_tracker.observe(
                fingerprint,
                cached_input_tokens=int(usage.get("cached_input_tokens", 0) or 0),
                input_tokens=int(
                    usage.get("input_tokens") or usage.get("prompt_tokens") or 0
                ),
                output_tokens=int(
                    usage.get("output_tokens") or usage.get("completion_tokens") or 0
                ),
                internal_token_estimate=internal_est,
                max_context_tokens=max_ctx,
                segments=fingerprint_segments,
            )
        except Exception:
            logger.exception("cache_fingerprint: observe failed")
