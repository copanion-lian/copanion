"""Rich-based TTY renderer with Markdown, plan status, and colored tool spinner."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from typing import Any

from rich.align import Align
from rich.console import Console
from rich.markdown import Heading, Markdown
from rich.panel import Panel
from rich.text import Text

from copanion.cli.rendering.download_links import append_local_download_paths
from copanion.contracts.events import workflow_shape_signature

try:
    from wcwidth import wcswidth
except Exception:  # pragma: no cover - dependency is normally present via prompt_toolkit
    wcswidth = None


class _CLIHeading(Heading):
    """Keep response headings aligned with prose in wide terminals."""

    LEVEL_ALIGN = {f"h{level}": "left" for level in range(1, 7)}


class _CLIMarkdown(Markdown):
    # Copy the registry so other Rich consumers retain their own defaults.
    elements = {**Markdown.elements, "heading_open": _CLIHeading}


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BACKEND_LOG_RE = re.compile(
    r"^\s*(?:TRACE|DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL)\s+"
    r"\|\s+[\w.]+:[\w_<>]+:\d+\s+-\s+(?P<message>.*)$"
)
_TOOL_EXECUTION_WRAPPER_RE = re.compile(
    r"^Tool execution failed:\s*[\w.-]+,\s*error:\s*(?P<message>.*)$"
)
_PROGRESS_STATE_PREFIX_RE = re.compile(
    r"^(?:running|completed?|done|failed|finished|cancelled|canceled)\s+"
    r"(?:\d+\s*/\s*\d+\s+)?",
    re.IGNORECASE,
)


def sanitize_cli_text(value: Any) -> str:
    """Remove backend log wrappers from text rendered to the interactive CLI."""
    text = _ANSI_RE.sub("", str(value or ""))
    cleaned: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        backend_match = _BACKEND_LOG_RE.match(line)
        if backend_match:
            line = backend_match.group("message").strip()
        wrapper_match = _TOOL_EXECUTION_WRAPPER_RE.match(line)
        if wrapper_match:
            line = wrapper_match.group("message").strip()
        if line:
            cleaned.append(line)
    return "\n".join(cleaned)


def _tool_input_preview(tool_name: str, tool_input: dict) -> str:
    """Short human-readable preview of tool input (plain text, no ANSI)."""
    if not tool_input:
        return ""
    if tool_name in ("web_search", "search"):
        return tool_input.get("query", "")
    if tool_name in ("navigate",):
        return tool_input.get("url", "")[:60]
    if tool_name in ("execute_command",):
        command = sanitize_cli_text(tool_input.get("command", ""))
        return command.split("\n")[0][:50]
    if tool_name in ("read_file", "write_file", "delete_file"):
        return tool_input.get("path", "")[:60]
    if tool_name in ("click",):
        return tool_input.get("selector", "")[:40]
    if tool_name in ("get_text",):
        sel = tool_input.get("selector", "")
        return sel[:40] if sel else ""
    if tool_name == "plan_task":
        return _plan_goal_label(tool_input.get("goal", ""))
    if tool_name in ("activate_skill",):
        return tool_input.get("skill_name", "")
    return ""


# ── ANSI codes ───────────────────────────────────────────────────────
_HIDE_CURSOR = "\033[?25l"
_SHOW_CURSOR = "\033[?25h"
_CLEAR_EOL = "\033[K"
_DIM = "\033[2m"
_BOLD = "\033[1m"
_RESET = "\033[0m"
_CYAN = "\033[36m"
_GREEN = "\033[32m"
_RED = "\033[31m"
_YELLOW = "\033[33m"

_SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
_PLAN_GOAL_MAX_CHARS = 80


def _plan_goal_label(goal: Any) -> str:
    """Normalize a plan goal for compact CLI headers."""
    text = " ".join(str(goal or "").split())
    return text[:_PLAN_GOAL_MAX_CHARS]


def _parse_plan_lines(rendered: str) -> list[tuple[str, str, str]] | None:
    """Parse plan steps from ``TaskPlan.render()`` output (un-truncated).

    The render format is:
        ## Current Plan: <goal>  (<progress>)
        ✓ 1. Step description  → result
        ▶ 2. Current step
        ○ 3. Pending step
    """
    steps = []
    for line in rendered.split("\n"):
        m = re.match(r"^([✓○▶–])\s+(\d+)\.\s+(.+?)(?:\s+→.*)?$", line.strip())
        if m:
            steps.append((m.group(1), m.group(2), m.group(3)))
    return steps if steps else None


def _parse_plan_goal(rendered: str) -> str:
    """Extract the goal/theme from ``TaskPlan.render()`` output."""
    for line in rendered.split("\n"):
        gm = re.match(r"^##\s+(?:Current\s+)?Plan:\s*(.+?)(?:\s+\(|$)", line.strip())
        if gm:
            return gm.group(1).strip()
    return ""


def _parse_plan_from_output(output: str):
    """Parse plan steps from plan_task tool output.
    Handles truncated JSON via regex fallback."""
    plan_text = ""
    progress = ""
    try:
        data = json.loads(output)
        plan_text = data.get("plan", "")
        progress = data.get("progress", "")
    except (json.JSONDecodeError, AttributeError):
        m_prog = re.search(r'"progress"\s*:\s*"([^"]*)"', output)
        if m_prog:
            progress = m_prog.group(1)
        m_plan = re.search(r'"plan"\s*:\s*"(.*?)(?:"\s*[,}]|$)', output, re.DOTALL)
        if m_plan:
            plan_text = m_plan.group(1).replace("\\n", "\n").replace('\\"', '"')
            # Decode unicode escapes (e.g. \u2713 → ✓, \u25b6 → ▶)
            plan_text = re.sub(
                r'\\u([0-9a-fA-F]{4})',
                lambda m: chr(int(m.group(1), 16)),
                plan_text,
            )
    if not plan_text:
        return None, "", ""
    goal = ""
    steps = []
    for line in plan_text.split("\n"):
        # Extract goal from header: "## Current Plan: <goal>  (<progress>)"
        gm = re.match(r"^##\s+(?:Current\s+)?Plan:\s*(.+?)(?:\s+\(|$)", line.strip())
        if gm and not goal:
            goal = gm.group(1).strip()
        m = re.match(r"^([✓○▶–])\s+(\d+)\.\s+(.+?)(?:\s+→.*)?$", line.strip())
        if m:
            steps.append((m.group(1), m.group(2), m.group(3)))
    return (steps if steps else None), progress, goal


def _workflow_status_icon(status: str) -> str:
    normalized = str(status or "").strip().lower()
    if normalized == "done":
        return "✓"
    if normalized == "doing":
        return "▶"
    if normalized in {"skipped", "skip", "blocked", "cancelled"}:
        return "–"
    return "○"


def _workflow_progress(steps: list[tuple[str, str, str]]) -> str:
    total = len(steps)
    complete = sum(1 for icon, _, _ in steps if icon in {"✓", "–"})
    return f"{complete}/{total} workflow steps" if total else ""


def _completed_workflow_statuses(statuses: list[str]) -> int:
    return sum(status in {"done", "skipped", "skip"} for status in statuses)


def _workflow_from_status(status: Any):
    """Normalize structured workflow-status payloads for the renderer."""

    if not isinstance(status, dict):
        return None, "", ""
    raw_steps = status.get("steps") or []
    steps: list[tuple[str, str, str]] = []
    for index, step in enumerate(raw_steps, start=1):
        if not isinstance(step, dict):
            continue
        sid = str(step.get("id") or index)
        label = str(
            step.get("label")
            or step.get("description")
            or step.get("skill")
            or step.get("step_id")
            or sid
        )
        steps.append((_workflow_status_icon(str(step.get("status") or "todo")), sid, label))

    progress = ""
    raw_progress = status.get("progress") or {}
    if isinstance(raw_progress, dict):
        progress = str(raw_progress.get("label") or "")
        if not progress:
            completed = raw_progress.get("completed")
            total = raw_progress.get("total")
            if completed is not None and total is not None:
                progress = f"{completed}/{total} workflow steps"
    elif raw_progress:
        progress = str(raw_progress)
    if not progress:
        progress = _workflow_progress(steps)

    workflow = status.get("workflow") or {}
    goal = ""
    if isinstance(workflow, dict):
        goal = str(workflow.get("goal") or workflow.get("id") or "")
    return (steps if steps else None), progress, goal


def _parse_workflow_from_context(context: str):
    """Parse the generic active-workflow block emitted by skill executors."""
    if not context or "Workflow steps:" not in context:
        return None, "", ""

    goal = ""
    steps: list[tuple[str, str, str]] = []
    in_steps = False
    for raw_line in str(context).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("orchestrator:"):
            goal = line.split(":", 1)[1].strip()
            continue
        if line == "Workflow steps:":
            in_steps = True
            continue
        if not in_steps:
            continue
        if not line.startswith("- "):
            if steps:
                break
            continue
        match = re.match(
            r"^-\s+(\d+)\.\s+\[([^\]]+)\]\s+([^:]+):\s+(.+?)(?:\s+->.*)?$",
            line,
        )
        if not match:
            continue
        sid, status, skill_name, description = match.groups()
        label = description.strip() or skill_name.strip()
        steps.append((_workflow_status_icon(status), sid, label))

    return (steps if steps else None), _workflow_progress(steps), goal


def _term_width() -> int:
    try:
        return os.get_terminal_size().columns
    except (AttributeError, ValueError, OSError):
        return 80


def _term_height() -> int:
    try:
        return os.get_terminal_size().lines
    except (AttributeError, ValueError, OSError):
        return 24


def _progress_identity(label: str) -> str:
    """Return a stable key when a producer prefixes labels with live state."""
    safe_label = " ".join(sanitize_cli_text(label).split())[:120]
    normalized = _PROGRESS_STATE_PREFIX_RE.sub("", safe_label)
    return normalized or safe_label or "progress"


def _progress_is_complete(event: dict[str, Any]) -> bool:
    status = str(event.get("status") or "").strip().lower()
    if status in {
        "done", "complete", "completed", "failed", "finished",
        "cancelled", "canceled",
    }:
        return True
    try:
        done = float(event.get("done") or 0)
        total = float(event.get("total") or 0)
    except (TypeError, ValueError):
        return False
    return total > 0 and done >= total


def _cell_width(text: str) -> int:
    if wcswidth is None:
        return len(text)
    width = wcswidth(text)
    return width if width >= 0 else len(text)


def _truncate_cells(text: str, max_cells: int) -> str:
    """Truncate visible text to terminal cell width.

    The live status area is erased by moving up line-by-line, so every
    emitted row must fit on one terminal row. ``len()`` is not enough for
    wide glyphs such as icons and CJK characters.
    """
    if max_cells <= 0:
        return ""
    if _cell_width(text) <= max_cells:
        return text
    ellipsis = "…"
    budget = max_cells - _cell_width(ellipsis)
    if budget <= 0:
        return ellipsis[:max_cells]
    cells = 0
    out: list[str] = []
    for ch in text:
        ch_width = _cell_width(ch)
        if ch_width < 0:
            ch_width = 1
        if cells + ch_width > budget:
            break
        out.append(ch)
        cells += ch_width
    return "".join(out) + ellipsis


class _Spinner:
    """Single-line colored spinner using \\r.

    Colors are applied INSIDE _write, not in the label string, so
    truncation to terminal width operates on visible chars only.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._tool_name = ""   # plain text
        self._preview = ""     # plain text
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active = False

    def start(self, tool_name: str, preview: str = "") -> None:
        self.stop(erase=True)
        with self._lock:
            self._tool_name = tool_name
            self._preview = preview
        self._stop.clear()
        self._active = True
        self._write(_SPINNER_FRAMES[0])
        sys.stdout.write(_HIDE_CURSOR)
        sys.stdout.flush()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self, erase: bool = True, ok: bool = True) -> None:
        if self._thread:
            self._stop.set()
            self._thread.join(timeout=1)
            self._thread = None
        if self._active:
            if erase:
                sys.stdout.write(f"\r{_CLEAR_EOL}")
                sys.stdout.flush()
                self._active = False
            else:
                # Static done line — green ✓ for success, yellow ✗ for failure
                with self._lock:
                    name = self._tool_name
                    preview = self._preview
                if ok:
                    line = self._format_line(f"{_GREEN}✓{_RESET}", name, preview)
                else:
                    line = self._format_line(f"{_YELLOW}✗{_RESET}", name, preview)
                sys.stdout.write(f"\r{line}{_CLEAR_EOL}")
                sys.stdout.flush()
        sys.stdout.write(_SHOW_CURSOR)
        sys.stdout.flush()

    def _loop(self) -> None:
        idx = 1
        while not self._stop.is_set():
            self._stop.wait(0.08)  # 80ms — faster animation for snappy feel
            if not self._stop.is_set():
                self._write(_SPINNER_FRAMES[idx % len(_SPINNER_FRAMES)])
                idx += 1

    def _write(self, frame: str) -> None:
        with self._lock:
            name = self._tool_name
            preview = self._preview
        line = self._format_line(f"{_CYAN}{frame}{_RESET}", name, preview)
        sys.stdout.write(f"\r{line}{_CLEAR_EOL}")
        sys.stdout.flush()

    @staticmethod
    def _format_line(icon: str, name: str, preview: str) -> str:
        """Build a colored line, truncating VISIBLE text to terminal width."""
        w = _term_width()
        # Reserve: "  ⠹ " (4 visible) + name + " · " (3) + preview
        avail = max(1, w - 5)  # "  X " prefix
        if _cell_width(name) > avail:
            name = _truncate_cells(name, avail)
            preview = ""
        elif preview:
            remaining = avail - _cell_width(name) - 3  # " · "
            if remaining > 5:
                preview = _truncate_cells(preview, remaining)
            else:
                preview = ""

        result = f"  {icon} {_BOLD}{name}{_RESET}"
        if preview:
            result += f" {_DIM}· {preview}{_RESET}"
        return result


class RichRenderer:
    """TTY renderer with colored spinner and plan display.

    Visual layout (bottom of terminal):
        ... permanent output (tool ✓ lines, panels, final answer) ...
        ┌─ ephemeral zone (erased & reprinted on every update) ──┐
        │  📋 Plan goal  (2/5 done)                               │
        │      ✓ 1. Done step                                     │
        │      ▶ 2. Current step                                  │
        │      ○ 3. Pending step                                  │
        │  ⠹ thinking · …                  ← spinner line        │
        └─────────────────────────────────────────────────────────┘

    ``_ephemeral_lines`` tracks the total line count of this zone
    so ``_erase_ephemeral()`` can remove ALL of it atomically.
    """

    def __init__(self, verbose: bool = False):
        self.console = Console(highlight=False)
        self.verbose = verbose
        self._current_turn_tools = 0
        self._current_turn_steps = 0
        self._spinner = _Spinner()
        self._completed_count = 0
        self._completed_names: list[str] = []
        self._plan_goal: str = ""
        self._active_workflow_shape: str = ""
        self._ephemeral_lines: int = 0  # plan lines + spinner line
        self._last_plan_steps: list[tuple[str, str, str]] | None = None
        self._stored_plan_progress: str = ""
        self._spinner_active: bool = False  # whether a spinner line is in the ephemeral zone
        # Compact nested-agent milestones keyed by child_id. Child prompts,
        # reasoning, tool arguments, and outputs never enter this structure.
        self._subagent_progress: dict[str, dict] = {}
        self._completed_workflow_progress: dict[str, dict] = {}
        self._subagent_progress_truncated = False
        # Live map_progress bars from execute_command / start_background_command's
        # progress.json heartbeat. Keyed by label so multi-bar runs (rare)
        # render distinct rows. The WebUI consumes the same event stream;
        # this gives CLI parity for batch-judgment and other long jobs.
        self._progress_bars: dict[str, dict] = {}
        # prompt_toolkit owns terminal redraw while an input prompt is open.
        # Pausing prevents our raw ANSI spinner/status writes from being
        # captured and displayed as literal escape sequences.
        self._status_paused: bool = False
        self._prompt_status_enabled = False
        self._prompt_status_lines: list[str] = []
        self._prompt_spinner = ("", "")
        # In-flight tool tracking. The orchestrator can fan out
        # concurrency-safe tool calls in parallel (up to
        # ``agent_max_tool_concurrency``); each emits its own
        # start and terminal event. The previous spinner
        # only showed the most-recent name — earlier parallel calls
        # were overwritten before the user saw them. We now track all
        # in-flight tool names so the spinner label can show the full
        # parallel batch. IDs pair starts with terminal events; the
        # legacy counter keeps older event producers compatible.
        self._in_flight: dict[str, str] = {}
        self._legacy_tool_sequence = 0

    def clear_screen(self) -> None:
        """Wipe the host terminal's current screen and scrollback so the
        chat REPL occupies a fresh page.

        Uses ANSI escapes rather than Rich's ``Console.clear`` because we
        also want to clear the scrollback buffer (``\\033[3J``) so the
        user's prior shell history isn't visible by scrolling up.
        """
        if sys.stdout.isatty():
            sys.stdout.write("\033[2J\033[3J\033[H")
            sys.stdout.flush()

    def render_banner(
        self, model: str, tool_count: int, memory_on: bool, skill_count: int
    ) -> None:
        from copanion.cli.branding import logo_lines, stream_supports_unicode

        mem = "✓ memory" if memory_on else "✗ memory"
        meta = f"{model} · {mem} · {tool_count} tools"
        if skill_count:
            meta += f" · {skill_count} skills"

        mark = logo_lines(unicode=stream_supports_unicode(sys.stdout))
        banner = Text()
        for idx, line in enumerate(mark):
            banner.append(line, style="bold green")
            if idx == 0:
                banner.append("  Copanion", style="bold")
            elif idx == 1:
                banner.append(f"  {meta}", style="dim")
            elif idx == 3:
                banner.append("  Hint: Alt+Enter inserts a line break", style="dim italic")
            if idx < len(mark) - 1:
                banner.append("\n")
        panel = Panel(banner, border_style="cyan", expand=False)
        self.console.print(Align.center(panel))
        self.console.print()

    def _spinner_label(self, just_started: str, just_started_preview: str) -> tuple[str, str]:
        """Compose the spinner label + preview from current in-flight tools.

        - 0 in flight: caller should not be invoking this (spinner is
          either idle or in "thinking" mode).
        - 1 in flight: ``("<tool_name>", "<input preview>")`` — same
          as the legacy single-tool spinner.
        - 2+ in flight: ``("[N parallel] name1, name2, …", "")`` — show
          all distinct tool names with multiplicity (e.g.
          ``[3 parallel] academic_search ×3`` or
          ``[3 parallel] academic_search ×2, web_search``). The
          per-call input preview is dropped because there isn't room
          to fit several at once on one line.

        ``just_started`` / ``just_started_preview`` are the tool that
        triggered this redraw; on the single-tool path we prefer them
        directly (so the label appears synchronously even if the
        in-flight bookkeeping hasn't caught up). On the multi-tool
        path the in-flight list is the source of truth.
        """
        names = list(self._in_flight.values())
        n = len(names)
        if n == 0:
            # Defensive — caller already checked.
            return ("thinking", "…")
        if n == 1:
            # Prefer the just_started values when present (they include
            # the freshly computed input preview).
            name = just_started or names[0]
            return (name, just_started_preview)

        # 2+ in flight: build a "[N parallel] name1 ×k1, name2 ×k2 …"
        from collections import Counter
        counts = Counter(names)
        # Sort by count desc, then by first occurrence (stable order
        # of insertion is approximated by the .most_common() tiebreak).
        parts = []
        for name, k in counts.most_common():
            parts.append(f"{name} ×{k}" if k > 1 else name)
        # Truncate so very wide batches don't overflow the line.
        joined = ", ".join(parts)
        joined = _truncate_cells(joined, 80)
        return (f"[{n} parallel] {joined}", "")

    def _finish_in_flight(self, call_id: str, name: str) -> None:
        """Remove one completed call, including mixed legacy event streams."""
        if call_id and self._in_flight.pop(call_id, None) is not None:
            return
        legacy_id = next(
            (
                key
                for key, in_flight_name in self._in_flight.items()
                if in_flight_name == name
                and (not call_id or key.startswith("legacy-"))
            ),
            None,
        )
        if legacy_id is not None:
            self._in_flight.pop(legacy_id, None)

    def enable_prompt_status(self) -> None:
        """Let prompt-toolkit own the live area above the input separator."""
        self._erase_ephemeral()
        self._prompt_status_enabled = True

    def prompt_status(self) -> str:
        lines = list(self._prompt_status_lines)
        label, preview = self._prompt_spinner
        if label:
            frame = _SPINNER_FRAMES[int(time.monotonic() * 10) % len(_SPINNER_FRAMES)]
            text = _truncate_cells(f"  {frame} {label} · {preview}", _term_width() - 1)
            lines.append(f"{_CYAN}{text}{_RESET}\n")
        return "".join(lines)

    def _erase_ephemeral(self) -> None:
        """Erase the entire ephemeral zone (plan + spinner) from the terminal.

        The spinner occupies the CURRENT line (via ``\\r``) and does not
        advance the cursor with ``\\n``.  Plan lines DO use ``\\n``, so
        they sit ABOVE the spinner.  Erase order:
          1. Stop the spinner (clears its current-line content).
          2. Move cursor up once for each plan line and clear it.
        ``_ephemeral_lines`` counts ONLY plan lines, not the spinner.
        """
        if self._prompt_status_enabled:
            self._prompt_status_lines = []
            self._prompt_spinner = ("", "")
            return
        # 1. Stop spinner — clears current line via \r + CLEAR_EOL
        self._spinner.stop(erase=True)
        self._spinner_active = False
        # 2. Erase plan lines above
        if self._ephemeral_lines > 0:
            for _ in range(self._ephemeral_lines):
                sys.stdout.write("\033[A\033[2K")
            sys.stdout.write("\r")
            sys.stdout.flush()
            self._ephemeral_lines = 0

    def _redraw_ephemeral(self, spinner_label: str = "", spinner_preview: str = "") -> None:
        """Redraw the ephemeral zone: plan (if any) + spinner.

        Call this after printing any permanent content to restore the
        live status area at the bottom of the terminal.

        Each line is truncated to terminal width to prevent wrapping,
        which would desync ``_ephemeral_lines`` from actual visual lines.

        The total height is hard-capped to ``term_height - 3`` so the
        zone can never overflow off the top of the screen. When that
        happens the terminal scrolls our earlier lines out of reach
        of ``\\033[A\\033[2K`` and the next erase leaves a "ghost" copy
        of the old plan permanently above the new one — exactly the
        duplicate-plan symptom users see on tall plans / short terms.
        """
        if self._status_paused:
            self._spinner.stop(erase=True)
            self._spinner_active = False
            self._ephemeral_lines = 0
            return

        lines_printed = 0
        prompt_lines: list[str] = []
        w = _term_width()
        # Reserve: 1 for spinner line + 1 prompt + 1 safety. The plan +
        # progress bars must fit in what's left.
        max_lines = max(0, _term_height() - 3)

        def _emit(line: str) -> bool:
            """Write one line if budget allows; return True if written."""
            nonlocal lines_printed
            if lines_printed >= max_lines:
                return False
            if self._prompt_status_enabled:
                prompt_lines.append(line.replace(_CLEAR_EOL, ""))
            else:
                sys.stdout.write(line)
            lines_printed += 1
            return True

        # 1. Print plan if we have one
        if self._last_plan_steps is not None:
            steps, display_progress = self._project_slowest_subagent_workflow(
                self._last_plan_steps,
                self._stored_plan_progress,
            )
            header_prefix = "  📋 "
            header_suffix = f"  ({display_progress})" if display_progress else ""
            goal_width = max(
                1,
                w - 1 - _cell_width(header_prefix) - _cell_width(header_suffix),
            )
            goal = _truncate_cells(self._plan_goal or "Plan", goal_width)
            header = f"{header_prefix}{goal}{header_suffix}"
            header = _truncate_cells(header, w - 1)
            _emit(f"\033[1m{header}\033[0m{_CLEAR_EOL}\n")

            # Reserve room for progress bars (each bar is 1-2 lines).
            # The spinner itself is on the current line — not counted
            # in lines_printed — so the spinner is always safe.
            visible_subagents = list(self._subagent_progress.values())[-5:]
            reserve_for_subagents = len(visible_subagents)
            if len(self._subagent_progress) > len(visible_subagents):
                reserve_for_subagents += 1
            if self._subagent_progress_truncated:
                reserve_for_subagents += 1
            visible_bars = list(self._progress_bars.items())[-5:]
            reserve_for_bars = sum(
                2 if str(rec.get("note") or "").strip() else 1
                for _, rec in visible_bars
            )
            if len(self._progress_bars) > len(visible_bars):
                reserve_for_bars += 1
            plan_budget = max(
                0,
                max_lines
                - lines_printed
                - reserve_for_bars
                - reserve_for_subagents,
            )

            # When the plan is taller than the available rows, collapse:
            # always show the in-progress (▶) step plus its immediate
            # neighbours and summarise the rest with "… N more".
            if plan_budget == 0:
                pass
            elif len(steps) > plan_budget:
                current_idx = next(
                    (i for i, (icon, _, _) in enumerate(steps) if icon == "▶"),
                    None,
                )
                if current_idx is None:
                    # No active step — keep the most recent rows and use a
                    # summary only when there is room for both.
                    visible_count = plan_budget - 1 if plan_budget > 1 else 1
                    visible = steps[-visible_count:]
                    hidden_prefix = len(steps) - len(visible)
                    if hidden_prefix > 0 and plan_budget > 1:
                        _emit(f"{_DIM}    … {hidden_prefix} earlier step(s){_RESET}{_CLEAR_EOL}\n")
                    for triple in visible:
                        self._emit_plan_step(triple, w, _emit)
                else:
                    # Center on the current step. Tiny budgets show only real
                    # rows; larger budgets reserve summary rows for hidden
                    # content on either side.
                    if plan_budget < 3:
                        start = min(current_idx, len(steps) - plan_budget)
                        end = start + plan_budget
                    else:
                        prefix_slot = int(current_idx > 0)
                        suffix_slot = int(current_idx < len(steps) - 1)
                        visible_count = max(
                            1,
                            plan_budget - prefix_slot - suffix_slot,
                        )
                        half = visible_count // 2
                        start = max(0, current_idx - half)
                        end = min(len(steps), start + visible_count)
                        start = max(0, end - visible_count)
                    show_summaries = plan_budget >= 3
                    if show_summaries and start > 0:
                        _emit(f"{_DIM}    … {start} earlier step(s){_RESET}{_CLEAR_EOL}\n")
                    for triple in steps[start:end]:
                        self._emit_plan_step(triple, w, _emit)
                    if show_summaries and end < len(steps):
                        _emit(f"{_DIM}    … {len(steps) - end} more step(s){_RESET}{_CLEAR_EOL}\n")
            else:
                for triple in steps:
                    self._emit_plan_step(triple, w, _emit)
            sys.stdout.flush()

        # 1a. Show bounded nested-agent state directly below the parent plan.
        if self._subagent_progress:
            records = list(self._subagent_progress.values())
            hidden = max(0, len(records) - 5)
            if hidden:
                _emit(
                    f"{_DIM}    ↳ … {hidden} other subagent(s){_RESET}"
                    f"{_CLEAR_EOL}\n"
                )
            if self._subagent_progress_truncated:
                _emit(
                    f"{_DIM}    ↳ additional subagents omitted{_RESET}"
                    f"{_CLEAR_EOL}\n"
                )
            for rec in records[-5:]:
                status = str(rec.get("status") or "running")
                icon = (
                    "✓" if status == "completed"
                    else ("!" if status == "failed" else ("–" if status == "stopped" else "↳"))
                )
                label = str(rec.get("label") or rec.get("child_id") or "subagent")
                phase = str(rec.get("phase") or "working")
                activity = str(rec.get("activity") or "")
                detail = phase
                if activity and activity != phase:
                    detail += f" · {activity}"
                completed = rec.get("completed")
                total = rec.get("total")
                if isinstance(completed, int) and isinstance(total, int) and total > 0:
                    detail += f" · {completed}/{total}"
                raw = _truncate_cells(f"    {icon} {label}: {detail}", w - 1)
                color = (
                    _GREEN if status == "completed"
                    else (_RED if status == "failed" else (_YELLOW if status == "stopped" else _CYAN))
                )
                _emit(f"{color}{raw}{_RESET}{_CLEAR_EOL}\n")
            sys.stdout.flush()

        # 1b. Print live progress bars (from execute_command /
        # start_background_command's progress.json heartbeat). One
        # line per active bar, between the plan and the spinner.
        # The same map_progress events that drive the WebUI bar drive
        # this — giving CLI users feedback for batch-judgment and
        # other long jobs.
        if self._progress_bars:
            visible_bars = list(self._progress_bars.items())[-5:]
            hidden_bars = len(self._progress_bars) - len(visible_bars)
            if hidden_bars:
                _emit(
                    f"{_DIM}  📊 … {hidden_bars} other active progress item(s)"
                    f"{_RESET}{_CLEAR_EOL}\n"
                )
            for _, rec in visible_bars:
                label = str(rec.get("label") or "progress")
                done = int(rec.get("done", 0) or 0)
                total = int(rec.get("total", 0) or 0)
                eta_s = rec.get("eta_s")
                note = str(rec.get("note") or "").strip()
                if total > 0:
                    pct = min(100, int(100 * done / total))
                    bar_width = min(30, max(10, w - 40))
                    filled = int(bar_width * done / total)
                    bar = "█" * filled + "░" * (bar_width - filled)
                    suffix = f" {done}/{total} ({pct}%)"
                else:
                    bar = "·" * 20
                    suffix = f" {done}"
                if isinstance(eta_s, (int, float)) and eta_s > 0:
                    suffix += f"  eta ~{int(eta_s)}s"
                raw = f"  📊 {label}: {bar}{suffix}"
                if note:
                    # Show the latest log line / status string on a
                    # second indented line so it can be longer than
                    # the bar row without pushing the bar off-screen.
                    note_raw = f"      ↳ {sanitize_cli_text(note)}"
                    raw = _truncate_cells(raw, w - 1)
                    _emit(f"{_CYAN}{raw}{_RESET}{_CLEAR_EOL}\n")
                    note_raw = _truncate_cells(note_raw, w - 1)
                    _emit(f"{_DIM}{note_raw}{_RESET}{_CLEAR_EOL}\n")
                    continue
                raw = _truncate_cells(raw, w - 1)
                _emit(f"{_CYAN}{raw}{_RESET}{_CLEAR_EOL}\n")
            sys.stdout.flush()

        if self._prompt_status_enabled:
            self._prompt_status_lines = prompt_lines
            self._prompt_spinner = (spinner_label, spinner_preview)
            return

        # 2. Start spinner (writes on current line via \r — does NOT
        #    advance with \n, so it is NOT counted in lines_printed).
        if spinner_label:
            self._spinner.start(spinner_label, spinner_preview)
            self._spinner_active = True
        else:
            self._spinner_active = False

        self._ephemeral_lines = lines_printed

    @staticmethod
    def _emit_plan_step(triple, w: int, emit) -> bool:
        """Format one plan step row and push it through ``emit``.

        Factored out of ``_redraw_ephemeral`` so the collapse logic
        (when the plan is taller than the available rows) can reuse
        the same icon/colour mapping for whichever subset it picks.
        Returns whatever ``emit`` returns (True if budget allowed it).
        """
        icon, sid, desc = triple
        desc_short = _truncate_cells(desc, max(1, w - 12))
        if icon == "✓":
            raw = f"    ✓ {sid}. {desc_short}"
        elif icon == "▶":
            raw = f"    ▶ {sid}. {desc_short}"
        elif icon == "–":
            raw = f"    – {sid}. {desc_short}"
        else:
            raw = f"    ○ {sid}. {desc_short}"
        raw = _truncate_cells(raw, w - 1)
        if icon == "✓":
            return emit(f"{_GREEN}{raw}{_RESET}{_CLEAR_EOL}\n")
        elif icon == "▶":
            return emit(f"{_YELLOW}\033[1m{raw}{_RESET}{_CLEAR_EOL}\n")
        else:
            return emit(f"{_DIM}{raw}{_RESET}{_CLEAR_EOL}\n")

    def _update_plan(self, steps, progress: str) -> None:
        """Update the stored plan and redraw the ephemeral zone."""
        self._active_workflow_shape = ""
        self._last_plan_steps = steps
        self._stored_plan_progress = progress

    def _update_workflow_status(
        self,
        steps,
        progress: str,
        goal: str,
        shape: str = "",
    ) -> None:
        """Use an active workflow as the live status when it is informative."""
        if not steps:
            return
        self._active_workflow_shape = shape
        if goal:
            self._plan_goal = _plan_goal_label(f"{goal} workflow")
        self._last_plan_steps = steps
        self._stored_plan_progress = progress

    def _project_slowest_subagent_workflow(self, steps, progress: str):
        """Project or annotate the plan with the slowest child workflow."""
        if not steps:
            return steps, progress

        if any(
            record.get("status") == "running"
            and record.get("depth") == 1
            and record.get("workflow_capable") is True
            and not record.get("workflow_shape")
            for record in self._subagent_progress.values()
        ):
            return steps, progress

        candidates: list[tuple[int, str, list[str]]] = []
        for record in self._subagent_progress.values():
            if record.get("status") != "running":
                continue
            if record.get("depth") != 1:
                continue
            if not record.get("workflow_shape"):
                continue
            if (
                self._active_workflow_shape
                and record.get("workflow_shape") != self._active_workflow_shape
            ):
                continue
            statuses = record.get("workflow_statuses")
            if not isinstance(statuses, list) or not statuses:
                continue
            if self._active_workflow_shape and len(statuses) != len(steps):
                continue
            completed = _completed_workflow_statuses(statuses)
            candidates.append((completed, str(record.get("child_id") or ""), statuses))
        if not candidates:
            parent_completed = sum(icon in {"✓", "–"} for icon, _, _ in steps)
            terminal_candidates: list[tuple[int, str, list[str]]] = []
            for child_id, record in self._completed_workflow_progress.items():
                if (
                    self._active_workflow_shape
                    and record.get("workflow_shape") != self._active_workflow_shape
                ):
                    continue
                statuses = record.get("workflow_statuses")
                if (
                    not isinstance(statuses, list)
                    or not statuses
                    or (
                        self._active_workflow_shape
                        and len(statuses) != len(steps)
                    )
                ):
                    continue
                completed = _completed_workflow_statuses(statuses)
                terminal_candidates.append((completed, child_id, statuses))
            if terminal_candidates:
                slowest_terminal = min(
                    terminal_candidates,
                    key=lambda item: (item[0] / len(item[2]), item[1]),
                )
                if (
                    not self._active_workflow_shape
                    or slowest_terminal[0] > parent_completed
                ):
                    candidates.append(slowest_terminal)
        if not candidates:
            return steps, progress

        completed, _, statuses = min(
            candidates,
            key=lambda item: (item[0] / len(item[2]), item[1]),
        )
        if not self._active_workflow_shape:
            nested_progress = (
                f"slowest subagent {completed}/{len(statuses)}"
            )
            return steps, f"{nested_progress} · {progress}" if progress else nested_progress

        projected = [
            (_workflow_status_icon(status), step_id, description)
            for status, (_, step_id, description) in zip(statuses, steps)
        ]
        return (
            projected,
            f"{completed}/{len(steps)} workflow steps · slowest subagent",
        )

    def _print_plan_permanent(self, steps, progress: str) -> None:
        """Print the plan as permanent (non-erasable) output.

        Used at the end of a turn so the user can review which steps
        were completed, skipped, or still pending.
        """
        w = _term_width()
        header = f"  📋 {self._plan_goal or 'Plan'}"
        if progress:
            header += f"  ({progress})"
        self.console.print(Text(header, style="bold"))
        for icon, sid, desc in steps:
            desc_short = desc[:w - 12]
            if icon == "✓":
                self.console.print(Text(f"    ✓ {sid}. {desc_short}", style="green"))
            elif icon == "▶":
                self.console.print(Text(f"    ▶ {sid}. {desc_short}", style="yellow bold"))
            elif icon == "–":
                self.console.print(Text(f"    – {sid}. {desc_short}", style="dim"))
            else:
                self.console.print(Text(f"    ○ {sid}. {desc_short}", style="dim"))

    def _render_deep_think_memo(self, event: dict[str, Any]) -> None:
        """Render the memo produced by a `deep_think` deliberation pass.

        ``deep_think`` runs a separate reasoning pass; its result is a planning
        memo (not an environment action), so it is shown muted/distinct rather
        than as a normal ✓ tool row.
        """
        memo = event.get("output_preview", "") or event.get("output", "") or ""
        memo = sanitize_cli_text(memo).strip().replace("\n", " ")
        self._erase_ephemeral()
        if memo:
            max_len = 240
            if len(memo) > max_len:
                memo = memo[:max_len].rstrip() + "…"
            self.console.print(Text(f"  🧠 deep think → {memo}", style="dim"))
        # Restore the ephemeral spinner/working state.
        if self._in_flight:
            label, label_preview = self._spinner_label("", "")
            self._redraw_ephemeral(label, label_preview)
        else:
            self._redraw_ephemeral("thinking", "…")

    def render_event(self, event: dict[str, Any]) -> None:
        etype = event.get("type", "")

        if etype == "start":
            # Show an immediate spinner so the user gets feedback during
            # the silent pre-loop phase (workspace resolve, memory
            # retrieval, system-prompt build, planner LLM call). Without
            # this, the terminal looks frozen until the first tool_start
            # event arrives — potentially 10-30s on a fresh task.
            self._erase_ephemeral()
            self._reset_turn_state()
            self._redraw_ephemeral("preparing", "…")

        elif etype == "step_start":
            self._current_turn_steps = event.get("step", 0)
            # Show "thinking" spinner during the main LLM call. Without
            # this, non-verbose mode stays silent until the first
            # tool_start, which can be a full LLM round-trip away.
            # Only redraw if no tool is currently in flight (otherwise
            # we'd clobber the tool-name label).
            if not self._in_flight:
                step_num = event.get("step", 0)
                if event.get("workflow_step"):
                    label = f"workflow step {step_num} · working"
                else:
                    label = f"agent cycle {step_num} · thinking" if step_num else "thinking"
                self._erase_ephemeral()
                self._redraw_ephemeral(label, "…")

        elif etype == "thinking":
            if self.verbose:
                text = event.get("content", "")
                if text:
                    preview = text[:200] + "…" if len(text) > 200 else text
                    self._erase_ephemeral()
                    self.console.print(Text(f"  💭 {preview}", style="dim italic"))
                    self._redraw_ephemeral("thinking", "…")

        elif etype in {"steer_received", "steer_applied"}:
            text = event.get("message", "")
            preview = text[:120] + "…" if len(text) > 120 else text
            label = "steer applied" if etype == "steer_applied" else "steer queued"
            self._erase_ephemeral()
            self.console.print(Text(f"  ↪ {label}: {preview}", style="cyan"))
            self._redraw_ephemeral("adapting", "…")

        elif etype == "human_response":
            content = str(event.get("content") or "").strip()
            if content:
                content = append_local_download_paths(content)
                self._erase_ephemeral()
                self.console.print()
                self.console.print(_CLIMarkdown(content))
                self.console.print()
                if self._in_flight:
                    label, label_preview = self._spinner_label("", "")
                    self._redraw_ephemeral(label, label_preview)
                else:
                    self._redraw_ephemeral("working", "…")

        elif etype == "tool_start":
            name = event.get("tool_name", "?")
            tool_input = event.get("tool_input", {})
            # `deep_think` runs a separate deliberation LLM call; show a
            # distinct "deep thinking" spinner while it runs. The memo appears
            # on tool_result.
            if name == "deep_think":
                self._erase_ephemeral()
                self._redraw_ephemeral("deep thinking", "…")
                return
            preview = _tool_input_preview(name, tool_input)

            if name == "plan_task" and tool_input.get("goal"):
                self._plan_goal = _plan_goal_label(tool_input["goal"])

            # Add to in-flight set BEFORE redrawing so the parallel-aware
            # label includes this tool. When N tools fan out in one
            # step, we get N consecutive tool_start events at the same
            # millisecond — without this tracking, the previous label
            # got overwritten and only the last name showed.
            call_id = str(event.get("tool_call_id") or "")
            if not call_id:
                self._legacy_tool_sequence += 1
                call_id = f"legacy-{self._legacy_tool_sequence}"
            self._in_flight[call_id] = name

            # Erase ephemeral, start spinner inside redraw
            self._erase_ephemeral()
            label, label_preview = self._spinner_label(name, preview)
            self._redraw_ephemeral(label, label_preview)

        elif etype in {"tool_result", "tool_error"}:
            name = event.get("tool_name", "?")
            # `deep_think` produced a planning memo (not an action): render it
            # distinctly and don't count it as a completed action.
            if name == "deep_think":
                if etype == "tool_result":
                    self._render_deep_think_memo(event)
                else:
                    self._erase_ephemeral()
                    if self._in_flight:
                        label, label_preview = self._spinner_label("", "")
                        self._redraw_ephemeral(label, label_preview)
                    else:
                        self._redraw_ephemeral("thinking", "…")
                return
            ok = event.get("success", True)
            self._current_turn_tools += 1
            self._completed_count += 1
            if name not in self._completed_names:
                self._completed_names.append(name)
            # Drop the exact call when an ID is available. Older event
            # producers omit IDs, so retain a best-effort name fallback.
            # The fallback also covers mixed-version streams where only one
            # side of the lifecycle pair includes an ID.
            call_id = str(event.get("tool_call_id") or "")
            self._finish_in_flight(call_id, name)

            # Parse plan data if this is a plan_task result
            plan_steps = None
            plan_progress = ""
            workflow_steps = None
            workflow_progress = ""
            workflow_goal = ""
            workflow_status = event.get("_workflow_status")
            if workflow_status and ok:
                workflow_steps, workflow_progress, workflow_goal = (
                    _workflow_from_status(workflow_status)
                )
                workflow_shape = workflow_shape_signature(workflow_status)
            else:
                workflow_shape = ""
            workflow_render = event.get("_workflow_render", "")
            if workflow_steps is None and workflow_render and ok:
                workflow_steps, workflow_progress, workflow_goal = (
                    _parse_workflow_from_context(workflow_render)
                )
            if name == "plan_task" and ok:
                live_render = event.get("_plan_render", "")
                live_progress = event.get("_plan_progress", "")
                live_goal = event.get("_plan_goal", "")
                if live_goal:
                    self._plan_goal = _plan_goal_label(live_goal)
                if live_render:
                    plan_steps = _parse_plan_lines(live_render)
                    plan_progress = live_progress
                    if not self._plan_goal:
                        self._plan_goal = _plan_goal_label(_parse_plan_goal(live_render))
                if not plan_steps:
                    output = event.get("output", "") or event.get("output_preview", "") or ""
                    plan_steps, plan_progress, plan_goal = _parse_plan_from_output(output)
                    if plan_goal and not self._plan_goal:
                        self._plan_goal = _plan_goal_label(plan_goal)
                if plan_steps:
                    self._update_plan(plan_steps, plan_progress)
                    rows_match_workflow = (
                        workflow_steps is not None
                        and len(plan_steps) == len(workflow_steps)
                        and all(
                            plan_step[1:] == workflow_step[1:]
                            for plan_step, workflow_step in zip(
                                plan_steps, workflow_steps
                            )
                        )
                    )
                    if workflow_shape and rows_match_workflow:
                        self._active_workflow_shape = workflow_shape
            if workflow_steps and name != "plan_task":
                self._update_workflow_status(
                    workflow_steps,
                    workflow_progress,
                    workflow_goal,
                    workflow_shape,
                )

            # Erase the entire ephemeral zone
            self._erase_ephemeral()

            # Print permanent content ONLY for verbose panels.
            # Compact ✓/✗ tool lines are NOT permanent — they would
            # accumulate in the scroll.  Instead, the completed tool
            # count is shown in the final summary line.
            if self.verbose and name != "plan_task":
                output_preview = event.get("output_preview", "") or event.get("output", "")
                body = sanitize_cli_text(output_preview)[:500] if output_preview else ""
                border = "green" if ok else "red"
                dur = event.get("duration_s", 0)
                dur_str = f"{dur:.1f}s" if isinstance(dur, (int, float)) and dur else ""
                icon_char = "✓" if ok else "✗"
                panel = Panel(body or "(no output)", title=f"🔧 {name}  {icon_char} {dur_str}",
                              border_style=border, expand=False)
                self.console.print(panel)
            # plan_task and compact tool results produce no permanent line

            # If other tools are STILL in flight in this parallel batch,
            # keep the spinner showing them rather than switching to
            # "thinking". Only when the whole batch has drained do we
            # transition to the post-tool "thinking" label.
            if self._in_flight:
                label, label_preview = self._spinner_label("", "")
                self._redraw_ephemeral(label, label_preview)
            else:
                _thinking_ctx = f"after {name}" if name != "plan_task" else "…"
                self._redraw_ephemeral("thinking", _thinking_ctx)

        elif etype == "workflow_status":
            workflow_steps, workflow_progress, workflow_goal = _workflow_from_status(event)
            if workflow_steps:
                self._update_workflow_status(
                    workflow_steps,
                    workflow_progress,
                    workflow_goal,
                    workflow_shape_signature(event),
                )
                self._erase_ephemeral()
                if self._in_flight:
                    label, label_preview = self._spinner_label("", "")
                    self._redraw_ephemeral(label, label_preview)
                else:
                    self._redraw_ephemeral("working", workflow_progress or "…")

        elif etype == "final_result":
            self._erase_ephemeral()
            # Print the final plan as permanent output so users can
            # see what steps were completed / skipped in this turn.
            if self._last_plan_steps is not None:
                self._print_plan_permanent(self._last_plan_steps,
                                           self._stored_plan_progress)
            if self._completed_count > 0:
                names = ", ".join(self._completed_names)
                self.console.print(
                    Text(f"  {self._completed_count} actions ({names})", style="dim"))
            self._reset_turn_state()
            content = event.get("content", "")
            content = append_local_download_paths(content)
            self.console.print()
            self.console.print(_CLIMarkdown(content))
            self.console.print()

        elif etype == "error":
            self._erase_ephemeral()
            msg = sanitize_cli_text(event.get("message", "Unknown error"))
            self.console.print(Text(f"  ❌ Error: {msg}", style="bold red"))
            self._reset_turn_state()

        elif etype == "forcing_continuation":
            pass

        elif etype == "max_steps_reached":
            self._erase_ephemeral()
            steps = event.get("steps", "?")
            self.console.print(Text(f"  ⚠ Max steps ({steps}) reached", style="bold yellow"))

        elif etype == "map_progress":
            # Live progress bar from execute_command / start_background_command's
            # progress.json heartbeat. Same event shape as the WebUI's
            # progress bar consumes; just rendered into the CLI ephemeral
            # zone instead. Re-draw the zone so the bar appears (or
            # updates in place) above the current spinner.
            label = str(event.get("label", "progress"))
            progress_key = str(event.get("progress_id") or _progress_identity(label))
            self._progress_bars.pop(progress_key, None)
            if not _progress_is_complete(event):
                self._progress_bars[progress_key] = {
                    "label": _progress_identity(label),
                    "done": event.get("done", 0),
                    "total": event.get("total", 0),
                    "eta_s": event.get("eta_s"),
                    "note": event.get("note") or "",
                }
            # Replay the current spinner state — re-erase, re-draw.
            # The spinner label needs to match what's in flight; pass
            # the empty string + empty preview because _spinner_label
            # reads from self._in_flight when called this way.
            self._erase_ephemeral()
            if self._in_flight:
                lbl, prv = self._spinner_label("", "")
                self._redraw_ephemeral(lbl, prv)
            else:
                self._redraw_ephemeral("thinking", "…")

        elif etype == "subagent_progress":
            child_id = str(event.get("child_id") or event.get("label") or "subagent")
            is_new_child = (
                child_id not in self._subagent_progress
                and child_id not in self._completed_workflow_progress
            )
            has_running_workflow_sibling = any(
                record.get("status") == "running"
                and record.get("depth") == 1
                and record.get("workflow_capable") is True
                for key, record in self._subagent_progress.items()
                if key != child_id
            )
            self._subagent_progress.pop(child_id, None)
            status = str(event.get("status") or "running")
            if status == "running":
                if (
                    is_new_child
                    and event.get("depth") == 1
                    and event.get("workflow_capable") is True
                    and not has_running_workflow_sibling
                ):
                    self._completed_workflow_progress.clear()
                self._completed_workflow_progress.pop(child_id, None)
            elif status == "completed":
                workflow_statuses = event.get("workflow_statuses")
                workflow_shape = str(event.get("workflow_shape") or "")
                if (
                    event.get("depth") == 1
                    and workflow_shape
                    and isinstance(workflow_statuses, list)
                    and workflow_statuses
                ):
                    self._completed_workflow_progress[child_id] = {
                        "workflow_shape": workflow_shape,
                        "workflow_statuses": list(workflow_statuses),
                        "completed": _completed_workflow_statuses(
                            workflow_statuses
                        ),
                    }
                    while len(self._completed_workflow_progress) > 32:
                        self._completed_workflow_progress.pop(
                            next(iter(self._completed_workflow_progress)),
                            None,
                        )
            if status != "completed":
                self._subagent_progress[child_id] = {
                    "child_id": child_id,
                    "label": " ".join(
                        sanitize_cli_text(str(event.get("label") or child_id)).split()
                    )[:80],
                    "phase": " ".join(
                        sanitize_cli_text(str(event.get("phase") or "working")).split()
                    )[:120],
                    "activity": " ".join(
                        sanitize_cli_text(str(event.get("activity") or "")).split()
                    )[:120],
                    "status": status,
                    "depth": event.get("depth"),
                    "workflow_capable": event.get("workflow_capable"),
                    "completed": event.get("completed"),
                    "total": event.get("total"),
                    "workflow_shape": str(event.get("workflow_shape") or ""),
                    "workflow_statuses": event.get("workflow_statuses"),
                }
            terminal_ids = [
                key for key, value in self._subagent_progress.items()
                if value.get("status") != "running"
            ]
            while len(terminal_ids) > 8:
                self._subagent_progress.pop(terminal_ids.pop(0), None)
            while len(self._subagent_progress) > 32:
                evict_id = next(iter(self._subagent_progress), None)
                if evict_id is None:
                    break
                self._subagent_progress.pop(evict_id)
                self._subagent_progress_truncated = True
            self._erase_ephemeral()
            if self._in_flight:
                lbl, prv = self._spinner_label("", "")
                self._redraw_ephemeral(lbl, prv)
            else:
                self._redraw_ephemeral("thinking", "…")

    def _reset_turn_state(self) -> None:
        self._prompt_status_lines = []
        self._prompt_spinner = ("", "")
        self._completed_count = 0
        self._completed_names.clear()
        self._plan_goal = ""
        self._active_workflow_shape = ""
        self._ephemeral_lines = 0
        self._last_plan_steps = None
        self._stored_plan_progress = ""
        self._spinner_active = False
        self._status_paused = False
        self._current_turn_tools = 0
        self._current_turn_steps = 0
        self._in_flight.clear()
        self._legacy_tool_sequence = 0
        # Clear progress bars at end of turn — a new turn for a
        # different job shouldn't keep the prior job's stale bar.
        self._progress_bars.clear()
        self._subagent_progress.clear()
        self._completed_workflow_progress.clear()
        self._subagent_progress_truncated = False

    def render_cancelled(self) -> None:
        self._erase_ephemeral()
        if self._completed_count > 0:
            self.console.print(
                Text(f"  {self._completed_count} actions before cancel", style="dim"))
        self._reset_turn_state()
        self.console.print(Text("  ⚠ Cancelled", style="yellow"))

    def render_error(self, error: Exception) -> None:
        self._erase_ephemeral()
        self._reset_turn_state()
        self.console.print(Text(f"\n  ❌ {sanitize_cli_text(error)}", style="bold red"))

    def render_slash_result(self, text: str, is_error: bool = False) -> None:
        self._erase_ephemeral()
        style = "bold red" if is_error else "green"
        self.console.print(Text(sanitize_cli_text(text), style=style))

    def render_question(self, question: str) -> None:
        """A question the running turn waits on; the next line typed answers it."""
        self._erase_ephemeral()
        self.console.print(Text("\nCopanion needs your answer", style="bold cyan"))
        self.console.print(_CLIMarkdown(sanitize_cli_text(question)))
        self.console.print()
        self._redraw_ephemeral("waiting for your answer", "type it below and press Enter")

    def render_history_message(self, role: str, content: str) -> None:
        self._erase_ephemeral()
        self.console.print(Text(f"\n{'You' if role == 'user' else 'Copanion'}",
                                style="bold green" if role == "user" else "bold cyan"))
        text = sanitize_cli_text(content)
        self.console.print(Text(text) if role == "user" else _CLIMarkdown(text))

    def pause_live_status(self) -> None:
        self._status_paused = True
        self._erase_ephemeral()

    def resume_live_status(self) -> None:
        if not self._status_paused:
            return
        self._status_paused = False
        if self._in_flight:
            label, preview = self._spinner_label("", "")
            self._redraw_ephemeral(label, preview)
        elif self._last_plan_steps is not None or self._progress_bars:
            self._redraw_ephemeral("thinking", "…")

    def format_prompt(self, model: str, tool_count: int, memory_on: bool) -> str:
        """Return the prompt-toolkit HTML string shown before each user
        input.

        The per-turn model/memory/tool header is intentionally omitted —
        that information appears once in the startup banner and is
        noisy when repeated on every turn. Instead we draw a neutral
        grey horizontal rule that visually separates turns without
        adding saturation that would tire the eye across long sessions.
        """
        # Reserve 2 columns for the leading space + trailing newline
        # so the rule never wraps into a second visual line.
        width = max(20, _term_width() - 2)
        rule = "─" * width
        return f"<grey>{rule}</grey>\n<grey><b>› </b></grey>"

    def render_turn_summary(
        self, steps: int, tool_calls: int, duration: float,
        tokens_in: int, tokens_out: int,
    ) -> None:
        parts = []
        if steps:
            parts.append(f"{steps} steps")
        if tool_calls:
            parts.append(f"{tool_calls} tools")
        if duration:
            parts.append(f"{duration:.1f}s")
        if tokens_in or tokens_out:
            parts.append(f"{tokens_in:,} in / {tokens_out:,} out tokens")
        if parts:
            self.console.print(Text("— " + " · ".join(parts), style="dim"))

    def render_goodbye(self, turn_count: int, tool_call_count: int) -> None:
        self.console.print(
            Text(f"\nGoodbye. {turn_count} turns, {tool_call_count} tool calls. "
                 "Your agent will remember this conversation.", style="dim"))
