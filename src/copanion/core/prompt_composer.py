"""Prompt and dynamic-context composition facade.

The full dynamic-context implementation is still migrated incrementally, but
agent execution now depends on this composer rather than calling prompt helpers
directly. This makes prompt assembly a replaceable component and gives future
context providers a single home.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


class PromptComposer:
    """Compose prompt fragments for an Agent-like runtime."""

    def __init__(self, agent: Any):
        self.agent = agent

    def build_system_prompt(
        self,
        request: Any = None,
        state: Any = None,
        policy: Any = None,
        *,
        soul_context: str = "",
        constitution_context: str = "",
    ) -> str:
        return self.agent._build_system_prompt(
            soul_context=soul_context,
            constitution_context=constitution_context,
        )

    def build_dynamic_context_hint(self) -> Optional[Dict[str, str]]:
        return self.agent._build_dynamic_context_hint()

    def build_prompt_frames(
        self,
        request: Any = None,
        state: Any = None,
        policy: Any = None,
    ) -> List[Any]:
        """Describe current prompt frames without mutating conversation state.

        The compatibility path still renders messages through
        ``_prepare_llm_messages`` and appends the compact trailing hint in the
        loop. This method exposes the same three-tier shape to future loops:
        cached dynamic frames from history plus the volatile trailing hint.
        """

        from copanion.core.runtime.prompts import PromptFrame, provider_cache_frame

        context = getattr(state, "context", None) if state is not None else None
        if context is None:
            context = getattr(self.agent, "context", None)

        frames: List[Any] = []
        latest_by_key: Dict[str, Any] = {}
        for msg in getattr(context, "conversation_history", []) or []:
            meta = getattr(msg, "metadata", {}) or {}
            if meta.get("source") != "dynamic_context_frame":
                continue
            key = str(meta.get("dynamic_context_frame_key") or "")
            if key in {"plan", "subagent_outputs"}:
                continue
            if key:
                latest_by_key[key] = msg

        for key in sorted(latest_by_key):
            msg = latest_by_key[key]
            meta = getattr(msg, "metadata", {}) or {}
            frames.append(
                provider_cache_frame(
                    name=f"dynamic_context:{key}",
                    content=msg.content,
                    placement="cached_dynamic",
                    refresh_key=str(meta.get("dynamic_context_frame_hash") or ""),
                    refresh_reason="latest_dynamic_context_frame",
                    provider_cache_control={"type": "ephemeral"},
                    metadata={
                        "frame_key": key,
                        "label": meta.get("dynamic_context_frame_label"),
                        "cleared": bool(meta.get("dynamic_context_frame_cleared")),
                        "step": meta.get("dynamic_context_frame_step"),
                    },
                )
            )

        trailing_hint = self.build_dynamic_context_hint()
        if trailing_hint is not None:
            hint_content = trailing_hint.get("content") if isinstance(trailing_hint, dict) else None
            if hint_content is None:
                hint_content = str(trailing_hint)
            hint_role = (
                trailing_hint.get("role", "user")
                if isinstance(trailing_hint, dict)
                else "user"
            )
            frames.append(
                PromptFrame(
                    name="dynamic_context:active_hint",
                    content=hint_content,
                    placement="trailing_hint",
                    cache_scope="none",
                    refresh_reason="per_turn_volatile_hint",
                    metadata={"role": hint_role},
                )
            )
        return frames

    def refresh_context_frames(self, *, step: Optional[int] = None) -> None:
        refresh = getattr(self.agent, "_refresh_dynamic_context_frames", None)
        if callable(refresh):
            refresh(step=step)

    def prepare_llm_messages(self):
        return self.agent._prepare_llm_messages()

    def build_messages(
        self,
        request: Any = None,
        state: Any = None,
        policy: Any = None,
    ):
        return self.prepare_llm_messages()
