#!/usr/bin/env python3
"""Drive copanion's INTERACTIVE CLI chat mode as a simulated human.

This is the CLI counterpart of ``run_webui_simulation.py``. Instead of a
browser + WebSocket, it spawns the real ``copanion chat`` REPL inside a
pseudo-terminal (PTY) and "types" prompts at it exactly like a person would,
then captures the terminal transcript and any deliverable files and scores
each case against the checks in ``cases.json``.

Why a PTY: the interactive REPL uses ``prompt_toolkit`` which requires a
terminal. ``pexpect`` gives us that. The ``--plain`` renderer emits stable,
parseable line markers:

    [copanion] <model>, <N> tools, memory <on/off>     # banner (ready)
    [tool] <name> -> <status> (<dur>s)                 # per tool call
    [assistant] <final answer text>                    # final answer
    [stats] <S> steps, <T> tools, <X>s, <in>/<out> ... # turn complete
    [exit] <turns> turns, <tools> tool calls.          # goodbye

Single-turn cases normally use ``--exit-after`` with the prompt as an argument
(no PTY prompt detection needed). Cases that need delayed scheduler delivery
use a live REPL even when they only have one prompt, so the process stays alive
long enough for the scheduled callback to print. Multi-turn cases
(``"turns": [...]``) also drive a live REPL: wait for the banner, send each
turn, wait for its ``[stats]`` line, then send ``/exit``.

Usage
-----
    python tests/agent_simulations_cli/run_cli_simulation.py --list-cases
    python tests/agent_simulations_cli/run_cli_simulation.py --suite default_smoke
    python tests/agent_simulations_cli/run_cli_simulation.py --all-cases
    python tests/agent_simulations_cli/run_cli_simulation.py --case-id capital_countries

Observe-only: this script never modifies copanion source. It writes all
artifacts under ``--output-dir`` and a disposable ``FILE_BASE_PATH``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import pexpect
except ImportError:  # pragma: no cover
    sys.stderr.write(
        "ERROR: pexpect is required. Install with: pip install pexpect\n"
    )
    raise


HERE = Path(__file__).resolve().parent
CASES_PATH = HERE / "cases.json"

# Plain-renderer line markers (see module docstring).
RE_BANNER = re.compile(r"\[copanion\][^\r\n]*")
RE_STATS = re.compile(r"\[stats\][^\r\n]*")
RE_ASSISTANT = re.compile(r"\[assistant\][^\r\n]*")
RE_EXIT = re.compile(r"\[exit\][^\r\n]*")
RE_SCHEDULED = re.compile(r"Scheduled task completed")
# The REPL prompt (U+203A "single right-angle quote"). Slash commands return to
# it WITHOUT emitting a [stats] line, so slash turns are detected via the prompt.
RE_PROMPT = re.compile("\u203a")

# ANSI/control-sequence stripper for clean transcript text.
RE_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|[\x00-\x08\x0b\x0c\x0e-\x1f]")


# ──────────────────────────────────────────────────────────────────────
# Case loading and selection
# ──────────────────────────────────────────────────────────────────────

def load_cases() -> Dict[str, Any]:
    with open(CASES_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def resolve_selection(
    data: Dict[str, Any],
    *,
    case_id: Optional[str],
    suite: Optional[str],
    all_cases: bool,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Return (label, ordered list of case dicts) for the requested run."""
    by_id = {c["id"]: c for c in data["cases"]}
    if case_id:
        if case_id not in by_id:
            raise SystemExit(f"Unknown case_id: {case_id}")
        return case_id, [by_id[case_id]]
    if all_cases or suite == "all_cases":
        return "all_cases", list(data["cases"])
    suite_name = suite or data.get("default_suite", "default_smoke")
    suites = data.get("suites", {})
    if suite_name not in suites:
        raise SystemExit(
            f"Unknown suite: {suite_name}. Available: {', '.join(suites)} (+ all_cases)"
        )
    ids = suites[suite_name]
    missing = [i for i in ids if i not in by_id]
    if missing:
        raise SystemExit(f"Suite {suite_name} references unknown cases: {missing}")
    return suite_name, [by_id[i] for i in ids]


# ──────────────────────────────────────────────────────────────────────
# CLI driver (pexpect)
# ──────────────────────────────────────────────────────────────────────

class CLIRunResult:
    def __init__(self) -> None:
        self.raw_transcript: str = ""
        self.transcript: str = ""
        self.assistant_texts: List[str] = []  # one per turn
        self.stats_lines: List[str] = []
        self.tool_result_names: List[str] = []
        self.launched: bool = False
        self.completed: bool = False
        self.timed_out: bool = False
        self.error: Optional[str] = None
        self.exit_status: Optional[int] = None
        self.duration_sec: float = 0.0

    @property
    def final_answer(self) -> str:
        return self.assistant_texts[-1] if self.assistant_texts else ""


def case_requires_live_repl(case: Dict[str, Any]) -> bool:
    """Return True when a case must be driven through the interactive REPL."""

    exp = case.get("expected", {}) or {}
    return (
        "turns" in case
        or bool(case.get("post_final_wait_sec"))
        or bool(exp.get("requires_scheduled_delivery"))
    )


def case_turns(case: Dict[str, Any]) -> List[str]:
    """Return the human turns to type into a live REPL for this case."""

    if "turns" in case:
        return list(case["turns"])
    return [str(case["prompt"])]


def case_mode_label(case: Dict[str, Any]) -> str:
    """Stable report label for the actual execution mode."""

    if "turns" in case:
        return "multi_turn"
    if case_requires_live_repl(case):
        return "interactive_single_turn"
    return "single_turn"


def case_mode_display(case: Dict[str, Any]) -> str:
    return case_mode_label(case).replace("_", "-")


def case_file_base_path(suite_file_base: str, case_id: str, ordinal: int) -> str:
    """Return an isolated FILE_BASE_PATH for one case within a suite run."""

    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", case_id).strip("._-")
    if not slug:
        slug = "case"
    return str(Path(suite_file_base) / f"{ordinal:02d}_{slug}")


def _strip_ansi(text: str) -> str:
    return RE_ANSI.sub("", text or "").replace("\r\n", "\n").replace("\r", "\n")


def _filter_startup_noise(text: str) -> str:
    """Remove interpreter-startup noise that is not part of the CLI session.

    Broken namespace-package ``.pth`` files can make Python print site.py
    tracebacks before the ``copanion`` console script starts. Those blocks are
    environment noise, not agent output. Keep all other tracebacks intact so
    real runtime failures still fail ``absent_terms`` checks.
    """
    pattern = re.compile(
        r"Error processing line 1 of [^\n]*\.pth:\n\n"
        r"  Traceback \(most recent call last\):\n"
        r".*?\n"
        r"Remainder of file ignored\n?",
        flags=re.DOTALL,
    )
    return pattern.sub("", text)


def _submit(child: "pexpect.spawn", text: str) -> None:
    """Type a line into the REPL and SUBMIT it.

    CRITICAL: the chat REPL uses a prompt_toolkit ``PromptSession`` whose key
    bindings map Ctrl-J (``\n``, what ``pexpect.sendline`` sends) to *insert a
    newline*, and only Ctrl-M (``\r``, the "enter" key) to *submit*. So we must
    send a carriage return, NOT a line feed, or the turn never executes.
    """
    child.send(text + "\r")


def _is_cli_local_slash_turn(text: str) -> bool:
    """Return True for slash commands handled by the CLI shell itself.

    Profile-switch commands intentionally flow through the agent loop so the
    simulation can verify profile/loop routing end to end.
    """

    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return False
    if re.match(r"^/(?:switch_role|switch_profile|profile)(?:\s|$)", stripped, re.I):
        return False
    return True


def _render_dynamic_turn(text: str) -> str:
    """Expand runtime placeholders in a simulated human turn."""

    if "{" not in (text or ""):
        return text
    now = datetime.now(timezone.utc)
    values = {
        "utc_now_iso": now.replace(microsecond=0).isoformat(),
        "utc_plus_2m_iso": (now + timedelta(minutes=2)).replace(
            microsecond=0
        ).isoformat(),
    }
    rendered = text
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", value)
    return rendered


def _copanion_executable() -> List[str]:
    """Return the command vector to launch the copanion console script.

    Prefer the console script next to the active interpreter; fall back to
    ``python -m copanion.main`` only as a last resort (NOTE: ``python -m
    copanion.cli.entry`` does NOT work — that module has no __main__ guard).
    """
    exe = Path(sys.executable).parent / "copanion"
    if exe.exists():
        return [str(exe)]
    found = shutil.which("copanion")
    if found:
        return [found]
    # Fallback: the legacy module DOES have a __main__ guard, but it only
    # supports one-shot mode, not the chat REPL. We still prefer it over
    # failing outright for single-turn cases.
    return [sys.executable, "-m", "copanion.main"]


def _base_chat_args(model: Optional[str], no_browser: bool, no_mcp: bool) -> List[str]:
    # --no-stream prints each final answer ONCE (whole), instead of repainting
    # the [assistant] line token-by-token as it streams. That makes the
    # transcript deterministic and the marker parser reliable.
    args = ["chat", "--plain", "--no-stream", "--no-memory", "--no-hydrate"]
    if no_browser:
        args.append("--no-browser")
    if no_mcp:
        args.append("--no-mcp")
    if model:
        args += ["--model", model]
    return args


def run_single_turn_case(
    case: Dict[str, Any],
    *,
    env: Dict[str, str],
    model: Optional[str],
    no_browser: bool,
    no_mcp: bool,
    timeout_sec: int,
) -> CLIRunResult:
    """Run a single-prompt case via ``--exit-after`` (no live prompt needed)."""
    result = CLIRunResult()
    cmd = _copanion_executable()
    argv = cmd[1:] + _base_chat_args(model, no_browser, no_mcp) + [
        "--exit-after",
        case["prompt"],
    ]
    start = time.time()
    child = pexpect.spawn(
        cmd[0], argv, env=env, encoding="utf-8", timeout=timeout_sec,
        dimensions=(50, 200), codec_errors="replace",
    )
    captured: List[str] = []
    try:
        result.launched = True
        # Drain until process exits or times out.
        while True:
            idx = child.expect([RE_STATS, RE_EXIT, pexpect.EOF, pexpect.TIMEOUT],
                               timeout=timeout_sec)
            captured.append(child.before or "")
            captured.append(child.after if isinstance(child.after, str) else "")
            if idx in (2, 3):  # EOF or TIMEOUT
                if idx == 3:
                    result.timed_out = True
                break
            if idx == 1:  # [exit] seen
                # consume remaining
                try:
                    child.expect(pexpect.EOF, timeout=15)
                    captured.append(child.before or "")
                except Exception:
                    pass
                break
        result.completed = not result.timed_out
    except Exception as exc:  # pragma: no cover - defensive
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            child.close(force=True)
        except Exception:
            pass
        result.exit_status = child.exitstatus
        result.duration_sec = time.time() - start

    result.raw_transcript = _strip_ansi("".join(captured))
    result.transcript = _filter_startup_noise(result.raw_transcript)
    _parse_markers(result)
    return result


def run_multi_turn_case(
    case: Dict[str, Any],
    *,
    env: Dict[str, str],
    model: Optional[str],
    no_browser: bool,
    no_mcp: bool,
    timeout_sec: int,
    post_final_wait_sec: int = 0,
) -> CLIRunResult:
    """Drive a live interactive REPL: banner -> turn -> [stats] -> ... -> /exit."""
    result = CLIRunResult()
    turns = case_turns(case)
    cmd = _copanion_executable()
    argv = cmd[1:] + _base_chat_args(model, no_browser, no_mcp)
    start = time.time()
    child = pexpect.spawn(
        cmd[0], argv, env=env, encoding="utf-8", timeout=timeout_sec,
        dimensions=(50, 200), codec_errors="replace",
    )
    captured: List[str] = []
    try:
        result.launched = True
        # 1) wait for the ready banner
        idx = child.expect([RE_BANNER, pexpect.EOF, pexpect.TIMEOUT], timeout=120)
        captured.append(child.before or "")
        captured.append(child.after if isinstance(child.after, str) else "")
        if idx != 0:
            result.error = "CLI did not reach a ready banner"
            result.timed_out = idx == 2
            raise RuntimeError(result.error)

        per_turn_timeout = max(60, timeout_sec // max(1, len(turns)))
        # 2) drive each turn
        for turn_text in turns:
            rendered_turn = _render_dynamic_turn(turn_text)
            _submit(child, rendered_turn)
            if _is_cli_local_slash_turn(rendered_turn):
                # Slash commands print their output and return to the prompt
                # WITHOUT a [stats] line. Wait briefly for the prompt to
                # reappear (or settle) rather than for a turn to complete.
                child.expect([RE_PROMPT, pexpect.EOF, pexpect.TIMEOUT], timeout=30)
                captured.append(child.before or "")
                captured.append(child.after if isinstance(child.after, str) else "")
                continue
            tidx = child.expect([RE_STATS, pexpect.EOF, pexpect.TIMEOUT],
                                timeout=per_turn_timeout)
            captured.append(child.before or "")
            captured.append(child.after if isinstance(child.after, str) else "")
            if tidx == 2:
                result.timed_out = True
                break
            if tidx == 1:  # EOF mid-conversation
                break

        # 3) Optionally keep the REPL alive for delayed scheduler delivery.
        if not result.timed_out and post_final_wait_sec > 0:
            try:
                idx = child.expect(
                    [RE_SCHEDULED, pexpect.EOF, pexpect.TIMEOUT],
                    timeout=post_final_wait_sec,
                )
                captured.append(child.before or "")
                captured.append(child.after if isinstance(child.after, str) else "")
                if idx == 0:
                    # Let the scheduler callback print the result preview after
                    # the completion header, then continue to clean exit.
                    try:
                        child.expect(pexpect.TIMEOUT, timeout=5)
                        captured.append(child.before or "")
                    except Exception:
                        pass
                elif idx == 1:
                    result.timed_out = False
            except Exception as exc:
                result.error = result.error or f"post-final wait failed: {exc}"

        # 4) clean exit
        if not result.timed_out:
            try:
                _submit(child, "/exit")
                child.expect(pexpect.EOF, timeout=20)
                captured.append(child.before or "")
                result.completed = True
            except Exception:
                pass
    except Exception as exc:
        if not result.error:
            result.error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            child.close(force=True)
        except Exception:
            pass
        result.exit_status = child.exitstatus
        result.duration_sec = time.time() - start

    result.raw_transcript = _strip_ansi("".join(captured))
    result.transcript = _filter_startup_noise(result.raw_transcript)
    _parse_markers(result)
    return result


def _parse_markers(result: CLIRunResult) -> None:
    """Extract assistant answers and stats lines from the transcript."""
    text = result.transcript
    # Assistant blocks: from "[assistant]" to the next "[stats]"/"[assistant]"/end.
    for m in re.finditer(r"\[assistant\][ \t]*(.*?)(?=\n\[stats\]|\n\[assistant\]|\n\[exit\]|\Z)",
                          text, flags=re.DOTALL):
        ans = m.group(1).strip()
        if ans:
            result.assistant_texts.append(ans)
    result.stats_lines = RE_STATS.findall(text)
    result.tool_result_names = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("[tool] ") or (
            "→" not in stripped and "->" not in stripped
        ):
            continue
        name = stripped[len("[tool] "):].split(None, 1)[0].strip()
        if name:
            result.tool_result_names.append(name)


# ──────────────────────────────────────────────────────────────────────
# Evaluation
# ──────────────────────────────────────────────────────────────────────

def _count_table_rows(text: str) -> int:
    """Count Markdown table data rows (lines with >=2 pipes, excluding separators)."""
    rows = 0
    for line in text.splitlines():
        s = line.strip()
        if s.count("|") >= 2 and not re.fullmatch(r"\|?[\s:|-]+\|?", s):
            rows += 1
    # subtract a header row if a separator row exists
    if re.search(r"\|[\s:|-]*-{2,}[\s:|-]*\|", text):
        rows = max(0, rows - 1)
    return rows


def _count_numbered_items(text: str) -> int:
    return len(re.findall(r"(?m)^\s*(?:\d+[.)]|[-*])\s+\S", text))


def find_deliverable_files(file_base_path: str, *, image_only: bool,
                           any_ext: Optional[List[str]] = None) -> List[str]:
    """Scan the disposable FILE_BASE_PATH for likely deliverable artifacts."""
    base = Path(file_base_path)
    if not base.exists():
        return []
    img_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    found: List[str] = []
    for p in base.rglob("*"):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        parts = {seg.lower() for seg in p.parts}
        looks_deliverable = "deliverables" in parts or ext in img_exts or ext in {
            ".pdf", ".tex", ".docx", ".md", ".csv"
        }
        if not looks_deliverable:
            continue
        if image_only and ext not in img_exts:
            continue
        if any_ext and ext not in {e.lower() for e in any_ext}:
            continue
        # ignore trivially small images (placeholders)
        try:
            if ext in img_exts and p.stat().st_size < 5000:
                continue
        except OSError:
            pass
        found.append(str(p))
    return sorted(found)


def evaluate_case(case: Dict[str, Any], result: CLIRunResult,
                  file_base_path: str) -> Dict[str, Any]:
    """Score a case. Returns a dict with verdict + reasons + evidence."""
    exp = case.get("expected", {}) or {}
    reasons: List[str] = []
    checks: List[Tuple[str, bool]] = []

    final = result.final_answer
    transcript = result.transcript
    # For term checks: search the union of EVERY assistant turn (not just the
    # last). This matters for multi-turn cases where a follow-up turn refines
    # the prior answer and naturally drops earlier terms (e.g. the city name)
    # from the final turn. We deliberately do NOT search the raw transcript for
    # required/any terms, because it echoes the user's typed prompt and would
    # spuriously satisfy checks. Transcript is only used where explicitly asked
    # for via ``transcript_any_terms``.
    all_answers = "\n".join(result.assistant_texts)
    haystack = all_answers if all_answers else transcript

    # Hard failure conditions first.
    if not result.launched:
        reason = "CLI failed to launch"
        if result.error:
            reason += f": {result.error}"
        return _verdict("FAIL", [reason], result, [])
    if result.error and not result.assistant_texts:
        return _verdict("FAIL", [f"runtime error: {result.error}"], result, [])
    if result.timed_out and not result.assistant_texts:
        return _verdict("FAIL", ["timed out before any assistant answer"], result, [])

    defaults = {}  # filled by caller via case merge; absent_terms handled below
    absent = exp.get("absent_terms") or []
    for term in absent:
        if term and term in transcript:
            checks.append((f"absent_term:{term}", False))
            reasons.append(f"forbidden term present: {term!r}")
        # absence is good; only record failures

    min_chars = exp.get("final_answer_min_chars")
    if min_chars is not None:
        ok = len(final) >= int(min_chars)
        checks.append(("final_answer_min_chars", ok))
        if not ok:
            reasons.append(f"final answer too short ({len(final)} < {min_chars})")

    min_turns = exp.get("min_turns_answered")
    if min_turns is not None:
        ok = len(result.assistant_texts) >= int(min_turns)
        checks.append(("min_turns_answered", ok))
        if not ok:
            reasons.append(
                f"turns answered {len(result.assistant_texts)} < {min_turns}"
            )

    min_tool_calls = exp.get("min_tool_calls")
    if min_tool_calls is not None:
        observed = len(result.tool_result_names)
        ok = observed >= int(min_tool_calls)
        checks.append(("min_tool_calls", ok))
        if not ok:
            reasons.append(f"tool calls {observed} < {min_tool_calls}")

    required_tool_names = exp.get("required_tool_names") or []
    if required_tool_names:
        observed_names = set(result.tool_result_names)
        missing = [name for name in required_tool_names if name not in observed_names]
        ok = not missing
        checks.append(("required_tool_names", ok))
        if not ok:
            reasons.append(
                "missing required tool result(s): "
                + ", ".join(missing)
                + f" (observed: {', '.join(result.tool_result_names) or 'none'})"
            )

    required = exp.get("required_terms") or []
    any_terms = exp.get("any_terms") or []
    # Combined term-hit count, matching the WebUI runner's semantics: a case may
    # set ``min_required_term_hits`` higher than ``len(required_terms)`` and
    # expect the remainder to come from ``any_terms`` (e.g. required=["Beijing"]
    # + any=["forecast","rain",...] with min_hits=2). Count both pools.
    if required or any_terms:
        req_hits = sum(1 for t in required if t in haystack)
        any_hits = sum(1 for t in any_terms if t in haystack)
        total_hits = req_hits + any_hits
        min_hits = exp.get("min_required_term_hits")
        if min_hits is None:
            min_hits = len(required) if required else 1
        ok = total_hits >= int(min_hits)
        checks.append(("term_hits", ok))
        if not ok:
            missing_req = [t for t in required if t not in haystack]
            reasons.append(
                f"term hits {total_hits}/{min_hits} "
                f"(required {req_hits}/{len(required)}"
                + (f", missing: {missing_req[:6]}" if missing_req else "")
                + f"; any {any_hits}/{len(any_terms)})"
            )

    if exp.get("min_table_rows") is not None:
        rows = _count_table_rows(haystack)
        ok = rows >= int(exp["min_table_rows"])
        checks.append(("min_table_rows", ok))
        if not ok:
            reasons.append(f"table rows {rows} < {exp['min_table_rows']}")

    if exp.get("min_numbered_items") is not None:
        items = _count_numbered_items(haystack)
        ok = items >= int(exp["min_numbered_items"])
        checks.append(("min_numbered_items", ok))
        if not ok:
            reasons.append(f"numbered items {items} < {exp['min_numbered_items']}")

    # Transcript-only checks (e.g. /tools, /skills output).
    t_any = exp.get("transcript_any_terms") or []
    if t_any:
        t_hits = sum(1 for t in t_any if t in transcript)
        need = int(exp.get("transcript_min_term_hits", 1))
        ok = t_hits >= need
        checks.append(("transcript_any_terms", ok))
        if not ok:
            reasons.append(f"transcript terms {t_hits} < {need}")

    # Deliverable / image artifacts.
    artifacts: List[str] = []
    if exp.get("requires_image_artifact"):
        artifacts = find_deliverable_files(file_base_path, image_only=True)
        ok = len(artifacts) > 0
        checks.append(("requires_image_artifact", ok))
        if not ok:
            reasons.append("no image artifact (>=5KB) found in FILE_BASE_PATH")
    elif exp.get("requires_deliverable_file"):
        artifacts = find_deliverable_files(
            file_base_path, image_only=False,
            any_ext=exp.get("deliverable_any_ext"),
        )
        ok = len(artifacts) > 0
        checks.append(("requires_deliverable_file", ok))
        if not ok:
            reasons.append(
                f"no deliverable file (ext in {exp.get('deliverable_any_ext')}) found"
            )

    # Scheduled delivery: in CLI, a scheduled result is folded back into the
    # transcript while the REPL stays open. For single-turn --exit-after runs
    # the process exits before delivery, so we treat the *creation* acknowledgement
    # as the check and note that live delivery needs the interactive runner.
    if exp.get("requires_scheduled_delivery"):
        sched_terms = exp.get("scheduled_delivery_any_terms") or []
        delivered = sum(1 for t in sched_terms if t in transcript)
        delivery_markers = len(RE_SCHEDULED.findall(transcript))
        min_deliveries = int(exp.get("scheduled_delivery_min_count", 1))
        # confirmation-of-scheduling is the minimum bar here
        ack = any(k in haystack.lower() for k in
                  ["schedul", "remind", "minute", "later", "稍后", "提醒", "定时"])
        ok = ack
        checks.append(("schedule_acknowledged", ok))
        if not ok:
            reasons.append("no scheduling acknowledgement in answer")
        ok = delivery_markers >= min_deliveries
        checks.append(("scheduled_delivery_seen", ok))
        if not ok:
            reasons.append(
                f"scheduled deliveries seen {delivery_markers} < {min_deliveries}"
            )
        min_sched_term_hits = int(exp.get("scheduled_delivery_min_term_hits", 0) or 0)
        if min_sched_term_hits:
            ok = delivered >= min_sched_term_hits
            checks.append(("scheduled_delivery_terms", ok))
            if not ok:
                reasons.append(
                    f"scheduled-delivery term hits {delivered} < {min_sched_term_hits}"
                )
        if delivered:
            reasons.append(f"[info] {delivered} scheduled-delivery term(s) seen in transcript")

    failed = [name for name, ok in checks if not ok]
    if not checks:
        verdict = "NEEDS_REVIEW"
        reasons.append("no automated checks defined for this case")
    elif failed:
        verdict = "FAIL"
    else:
        verdict = "PASS"
    if result.timed_out and verdict == "PASS":
        verdict = "NEEDS_REVIEW"
        reasons.append("[warn] turn timed out but partial answer satisfied checks")
    return _verdict(verdict, reasons, result, artifacts, checks)


def _verdict(verdict: str, reasons: List[str], result: CLIRunResult,
             artifacts: List[str], checks: Optional[List[Tuple[str, bool]]] = None) -> Dict[str, Any]:
    return {
        "verdict": verdict,
        "reasons": reasons,
        "checks": [{"name": n, "ok": ok} for n, ok in (checks or [])],
        "artifacts": artifacts,
        "duration_sec": round(result.duration_sec, 1),
        "timed_out": result.timed_out,
        "exit_status": result.exit_status,
        "turns_answered": len(result.assistant_texts),
        "tool_calls": len(result.tool_result_names),
        "tool_result_names": result.tool_result_names,
        "final_answer_chars": len(result.final_answer),
    }


# ──────────────────────────────────────────────────────────────────────
# Reporting
# ──────────────────────────────────────────────────────────────────────

def write_case_report(case_dir: Path, case: Dict[str, Any], result: CLIRunResult,
                       evalr: Dict[str, Any]) -> Path:
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "transcript.txt").write_text(result.transcript, encoding="utf-8")
    if result.raw_transcript and result.raw_transcript != result.transcript:
        (case_dir / "raw_transcript.txt").write_text(
            result.raw_transcript, encoding="utf-8"
        )
    (case_dir / "final_answer.txt").write_text(result.final_answer, encoding="utf-8")
    report_json = {
        "case_id": case["id"],
        "category": case.get("category"),
        "mode": case_mode_label(case),
        "verdict": evalr["verdict"],
        **evalr,
    }
    (case_dir / "report.json").write_text(
        json.dumps(report_json, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        f"# CLI Case Report: `{case['id']}`",
        "",
        f"- **Verdict:** {evalr['verdict']}",
        f"- **Mode:** {case_mode_display(case)}",
        f"- **Category:** {case.get('category')}",
        f"- **Duration:** {evalr['duration_sec']}s",
        f"- **Turns answered:** {evalr['turns_answered']}",
        f"- **Tool calls:** {evalr['tool_calls']}",
        f"- **Tool results:** {', '.join(evalr['tool_result_names']) or '(none)'}",
        f"- **Exit status:** {evalr['exit_status']}",
        f"- **Timed out:** {evalr['timed_out']}",
        f"- **Artifact root:** `{evalr.get('artifact_search_root', '(unknown)')}`",
        "",
        "## Prompt(s)",
        "",
    ]
    if "turns" in case:
        for i, t in enumerate(case["turns"], 1):
            lines.append(f"{i}. `{t}`")
    else:
        lines.append("```")
        lines.append(case["prompt"])
        lines.append("```")
    lines += ["", "## Checks", ""]
    if evalr["checks"]:
        for c in evalr["checks"]:
            lines.append(f"- [{'ok' if c['ok'] else 'FAIL'}] {c['name']}")
    else:
        lines.append("- (none defined)")
    lines += ["", "## Notes", ""]
    for r in evalr["reasons"]:
        lines.append(f"- {r}")
    if result.raw_transcript and result.raw_transcript != result.transcript:
        lines.append(
            "- Filtered known Python `.pth` startup warnings from `transcript.txt`; "
            "see `raw_transcript.txt` for the unfiltered PTY capture."
        )
    if evalr["artifacts"]:
        lines += ["", "## Candidate Artifacts", ""]
        for a in evalr["artifacts"]:
            lines.append(f"- `{a}`")
        if case.get("expected", {}).get("visual_review_prompt"):
            lines += ["", "## Visual Review Prompt", "",
                      case["expected"]["visual_review_prompt"]]
    lines += ["", "## Final Answer (captured)", "", "```",
              result.final_answer[:4000] or "(empty)", "```"]
    lines += ["", "## Evidence Files", "", f"- transcript.txt"]
    if result.raw_transcript and result.raw_transcript != result.transcript:
        lines.append("- raw_transcript.txt")
    lines += [f"- final_answer.txt", f"- report.json"]
    report_md = case_dir / "report.md"
    report_md.write_text("\n".join(lines), encoding="utf-8")
    return report_md


def write_suite_report(run_dir: Path, label: str, cmd: str,
                       results: List[Tuple[Dict[str, Any], Dict[str, Any], Path]]) -> Path:
    verdicts = [e["verdict"] for _, e, _ in results]
    overall = "PASS"
    if any(v == "FAIL" for v in verdicts):
        overall = "FAIL"
    elif any(v == "NEEDS_REVIEW" for v in verdicts):
        overall = "NEEDS_REVIEW"
    lines = [
        "# CLI Simulation Suite Report",
        "",
        f"Suite: `{label}`",
        "",
        f"Verdict: **{overall}**",
        "",
        "## What Ran",
        "",
        "```bash",
        cmd,
        "```",
        "",
        "## Cases",
        "",
        "| Case | Mode | Verdict | Report |",
        "|---|---|---|---|",
    ]
    for case, evalr, report_md in results:
        mode = case_mode_display(case)
        lines.append(f"| {case['id']} | {mode} | {evalr['verdict']} | `{report_md}` |")
    non_pass = [(c, e) for c, e, _ in results if e["verdict"] != "PASS"]
    lines += ["", "## Non-Passing Case Notes", ""]
    if not non_pass:
        lines.append("- None")
    else:
        for c, e in non_pass:
            lines.append(f"- **{c['id']}** ({e['verdict']}): " +
                         "; ".join(e["reasons"][:4]))
    lines += ["", "## Agent Instructions", "",
              "Inspect every case report above. For cases with candidate artifacts",
              "(screenshots / generated images / PDFs), open the artifact and verify",
              "its content matches the request before giving a final diagnosis."]
    suite_report = run_dir / "suite_report.md"
    suite_report.write_text("\n".join(lines), encoding="utf-8")
    return suite_report


# ──────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────

def build_env(file_base_path: str) -> Dict[str, str]:
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env["BYPASS_APPROVALS"] = "true"
    env["WRITE_PERMISSION_LEVEL"] = "full"
    env["FILE_BASE_PATH"] = file_base_path
    env["PYTHONUNBUFFERED"] = "1"
    # Keep the chat REPL from clobbering the user's real history file.
    env["CLI_HISTORY_FILE"] = str(Path(file_base_path) / ".cli_history")
    return env


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Drive copanion interactive CLI chat as a simulated human."
    )
    parser.add_argument("--list-cases", action="store_true")
    parser.add_argument("--list-suites", action="store_true")
    parser.add_argument("--case-id", default=None)
    parser.add_argument("--suite", default=None)
    parser.add_argument("--all-cases", action="store_true")
    parser.add_argument("--output-dir", default="/tmp/copanion-cli-agent-sim-runs")
    parser.add_argument("--model", default=None, help="Override LLM model")
    parser.add_argument("--no-browser", action="store_true",
                        help="Launch chat with --no-browser (faster for non-web cases)")
    parser.add_argument("--keep-mcp", action="store_true",
                        help="Do NOT pass --no-mcp (default skips MCP for speed)")
    args = parser.parse_args(argv)

    data = load_cases()

    if args.list_cases:
        for c in data["cases"]:
            slow = " slow" if c.get("slow") else ""
            mode = case_mode_display(c)
            print(f"{c['id']:32s} {c.get('category','')}{slow} [{mode}]")
        return 0
    if args.list_suites:
        for name, ids in data["suites"].items():
            tag = " (default)" if name == data.get("default_suite") else ""
            print(f"{name}{tag}\t{', '.join(ids)}")
        print(f"all_cases (virtual)\t{', '.join(c['id'] for c in data['cases'])}")
        return 0

    label, cases = resolve_selection(
        data, case_id=args.case_id, suite=args.suite, all_cases=args.all_cases
    )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.output_dir) / f"{stamp}_cli_{label}"
    run_dir.mkdir(parents=True, exist_ok=True)
    suite_file_base = f"/tmp/copanion-cli-sim-{uuid.uuid4().hex[:8]}"
    os.makedirs(suite_file_base, exist_ok=True)

    cmd_str = (
        "python tests/agent_simulations_cli/run_cli_simulation.py "
        + (f"--case-id {args.case_id}" if args.case_id
           else "--all-cases" if (args.all_cases or label == "all_cases")
           else f"--suite {label}")
        + f" --output-dir {args.output_dir}"
    )

    defaults = data.get("defaults", {})
    results: List[Tuple[Dict[str, Any], Dict[str, Any], Path]] = []

    for ordinal, case in enumerate(cases, 1):
        # merge default absent_terms into the case's expected checks
        exp = dict(case.get("expected", {}) or {})
        if "absent_terms" not in exp and defaults.get("absent_terms"):
            exp["absent_terms"] = defaults["absent_terms"]
        if "final_answer_min_chars" not in exp and defaults.get("final_answer_min_chars"):
            exp["final_answer_min_chars"] = defaults["final_answer_min_chars"]
        case = {**case, "expected": exp}

        timeout_sec = int(case.get("timeout_sec", defaults.get("timeout_sec", 900)))
        case_file_base = case_file_base_path(suite_file_base, case["id"], ordinal)
        os.makedirs(case_file_base, exist_ok=True)
        case_env = build_env(case_file_base)
        for key, value in (case.get("env") or {}).items():
            case_env[str(key)] = str(value)
        no_mcp = not args.keep_mcp
        # browser cases need the browser; everything else can skip it for speed
        category = case.get("category", "")
        needs_browser = category.startswith("browser") or category in {
            "research_search", "current_research", "paper_reading",
            "deep_research", "auto_research", "citation_verification",
            "weather", "browser_ranking",
        }
        no_browser = args.no_browser and not needs_browser

        mode = case_mode_display(case)
        print(f"\n=== RUN {case['id']} ({mode}, timeout={timeout_sec}s) ===", flush=True)
        try:
            if case_requires_live_repl(case):
                result = run_multi_turn_case(
                    case, env=case_env, model=args.model, no_browser=no_browser,
                    no_mcp=no_mcp, timeout_sec=timeout_sec,
                    post_final_wait_sec=int(case.get("post_final_wait_sec", 0) or 0))
            else:
                result = run_single_turn_case(
                    case, env=case_env, model=args.model, no_browser=no_browser,
                    no_mcp=no_mcp, timeout_sec=timeout_sec)
        except Exception as exc:
            result = CLIRunResult()
            result.error = f"harness error: {type(exc).__name__}: {exc}"

        # Evaluate against the case-scoped FILE_BASE_PATH so screenshots and
        # deliverables from earlier cases cannot satisfy this case by accident.
        evalr = evaluate_case(case, result, case_file_base)
        evalr["artifact_search_root"] = case_file_base
        case_dir = run_dir / case["id"]
        report_md = write_case_report(case_dir, case, result, evalr)
        results.append((case, evalr, report_md))
        print(f"{evalr['verdict']}: {case['id']}")
        print(f"Report: {report_md}")

    suite_report = write_suite_report(run_dir, label, cmd_str, results)
    print(f"\nSuite report: {suite_report}")
    print(f"FILE_BASE_PATH root (case-scoped deliverables): {suite_file_base}")

    verdicts = [e["verdict"] for _, e, _ in results]
    if any(v == "FAIL" for v in verdicts):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
