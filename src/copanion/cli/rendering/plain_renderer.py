"""Plain-text renderer for non-TTY / piped output."""

from __future__ import annotations

import sys
from typing import Any

from copanion.cli.branding import print_cli_banner
from copanion.cli.rendering.download_links import append_local_download_paths
from copanion.cli.rendering.rich_renderer import sanitize_cli_text


class PlainRenderer:
    """Minimal line-protocol renderer — no colours, no panels."""

    def __init__(self, *, expose_local_download_paths: bool = True) -> None:
        self.expose_local_download_paths = expose_local_download_paths

    def clear_screen(self) -> None:
        """No-op for non-TTY / piped output.

        Mirrors ``RichRenderer.clear_screen`` so the chat bootstrap can
        call ``renderer.clear_screen()`` unconditionally.
        """
        return

    def render_banner(
        self, model: str, tool_count: int, memory_on: bool, skill_count: int
    ) -> None:
        mem = "memory on" if memory_on else "memory off"
        if sys.stdout.isatty():
            print_cli_banner(
                model=model,
                tool_count=tool_count,
                memory_on=memory_on,
                skill_count=skill_count,
            )
        print(f"[copanion] {model}, {tool_count} tools, {mem}")

    def render_event(self, event: dict[str, Any]) -> None:
        etype = event.get("type", "")

        if etype == "start":
            runtime = event.get("runtime") or {}
            profile = event.get("profile") or runtime.get("profile")
            loop = event.get("loop") or runtime.get("loop")
            if profile or loop:
                parts = []
                if profile:
                    parts.append(f"profile={profile}")
                if loop:
                    parts.append(f"loop={loop}")
                print(f"[runtime] {', '.join(parts)}")

        elif etype == "tool_start":
            name = event.get("tool_name", "?")
            print(f"[tool] {name} …")

        elif etype == "tool_result":
            name = event.get("tool_name", "?")
            ok = event.get("success", True)
            dur = event.get("duration_s", 0)
            status = "ok" if ok else "FAIL"
            print(f"[tool] {name} → {status} ({dur:.1f}s)")

        elif etype in {"steer_received", "steer_applied"}:
            label = "applied" if etype == "steer_applied" else "queued"
            msg = event.get("message", "")
            print(f"[steer] {label}: {msg}")

        elif etype == "subagent_progress":
            label = " ".join(sanitize_cli_text(
                str(event.get("label") or event.get("child_id") or "subagent")
            ).split())[:80]
            phase = " ".join(
                sanitize_cli_text(str(event.get("phase") or "working")).split()
            )[:120]
            activity = " ".join(
                sanitize_cli_text(str(event.get("activity") or "")).split()
            )[:120]
            status = str(event.get("status") or "running")
            detail = phase
            if activity and activity != phase:
                detail += f" · {activity}"
            print(f"[subagent] {label} · {status} · {detail}")

        elif etype == "human_response":
            content = event.get("content", "")
            if content:
                if self.expose_local_download_paths:
                    content = append_local_download_paths(content)
                print(f"[assistant] {content}")

        elif etype == "final_result":
            content = event.get("content", "")
            if self.expose_local_download_paths:
                content = append_local_download_paths(content)
            print(f"[assistant] {content}")

        elif etype == "error":
            msg = sanitize_cli_text(event.get("message", "Unknown error"))
            print(f"[error] {msg}", file=sys.stderr)

    def render_cancelled(self) -> None:
        print("[cancelled]")

    def render_error(self, error: Exception) -> None:
        print(f"[error] {sanitize_cli_text(error)}", file=sys.stderr)

    def render_slash_result(self, text: str, is_error: bool = False) -> None:
        print(sanitize_cli_text(text))

    def render_question(self, question: str) -> None:
        print(f"\nCopanion needs your answer:\n{sanitize_cli_text(question)}\n")

    def render_history_message(self, role: str, content: str) -> None:
        print(f"\n[{role}] {sanitize_cli_text(content)}")

    def pause_live_status(self) -> None:
        return

    def resume_live_status(self) -> None:
        return

    def format_prompt(self, model: str, tool_count: int, memory_on: bool) -> str:
        return "› "

    def render_turn_summary(
        self,
        steps: int,
        tool_calls: int,
        duration: float,
        tokens_in: int,
        tokens_out: int,
    ) -> None:
        print(f"[stats] {steps} steps, {tool_calls} tools, {duration:.1f}s, {tokens_in}/{tokens_out} tokens")

    def render_goodbye(self, turn_count: int, tool_call_count: int) -> None:
        print(f"[exit] {turn_count} turns, {tool_call_count} tool calls.")
