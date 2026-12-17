"""Public helper for reading ``copanion run --output FILE.json`` files.

Designed for orchestrator scripts that fan out many per-item
``copanion run`` subprocesses and need to consume each result
deterministically — without re-implementing the wrapper-vs-inner JSON
unwrap by hand on every call site.

The CLI writes a wrapper of the shape::

    {"task": "...", "result": "<inner JSON string>", "success": bool,
     "tool_calls": int, "agent_state": {...}}  # success path
    {"task": "...", "result": null, "success": false, "error": "..."}  # failure

The evaluation fields the LLM produced (e.g. ``candidate_name``,
``score``, custom rubric outputs) live INSIDE the ``result`` string —
they are NOT top-level keys of the wrapper. The inner string may also
be wrapped in a ``` ```json ... ``` ``` fence or preceded by short prose.

``read_result(path)`` returns a :class:`RunResult` and never raises.
Inspect ``.success`` / ``.error`` to decide what to do, and read fields
from ``.data`` (a dict / list / scalar — whatever the inner payload was).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, List, Optional, Union


__all__ = ["RunResult", "read_result", "read_results"]


@dataclass
class RunResult:
    """Parsed result of one ``copanion run --output`` invocation.

    Attributes:
        success: True iff the subprocess reported success AND its
            ``result`` field parsed cleanly as JSON.
        data: Inner JSON-decoded payload (dict / list / scalar).
            ``None`` on failure.
        error: Human-readable failure reason. ``None`` on success.
        raw_result: The raw ``result`` string from the wrapper. Kept
            for debugging only — prefer ``data``.
        task: The original prompt that was run (echoed by the CLI).
        tool_calls: Number of tool calls the subagent made.
        path: The source file path (for traceability).
    """

    success: bool
    data: Optional[Any]
    error: Optional[str]
    raw_result: Optional[str]
    task: Optional[str]
    tool_calls: int = 0
    path: Optional[Path] = None

    def get(self, key: str, default: Any = None) -> Any:
        """Read a field from ``data`` when ``data`` is a dict.

        Returns ``default`` when ``success`` is False or ``data`` is
        not a dict. This is the *only* convenience accessor — callers
        whose payloads are not dicts should use ``self.data`` directly.
        """
        if isinstance(self.data, dict):
            return self.data.get(key, default)
        return default


# Strip a single fenced code block: ```json ... ```  or  ``` ... ```
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```\s*$", re.S)
# Greedy-tail match for the last balanced JSON value when the inner
# string starts with prose like "Here is the result:\n{...}".
_TRAILING_JSON_RE = re.compile(r"(\{.*\}|\[.*\])\s*$", re.S)


def _extract_inner_json(s: Optional[str]) -> Optional[Any]:
    """Best-effort: pull a JSON value out of an LLM-produced string.

    Order of attempts:
      1. Strip a single ``` ```json … ``` ``` fence, then ``json.loads``.
      2. Direct ``json.loads`` on the input.
      3. Greedy-tail regex for the last balanced ``{...}`` or ``[...]``,
         then ``json.loads``.

    Returns ``None`` when no attempt succeeds. The caller decides how
    to surface the failure.
    """
    if not isinstance(s, str):
        return None
    text = s.strip()
    if not text:
        return None
    m = _FENCE_RE.match(text)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            pass
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = _TRAILING_JSON_RE.search(text)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    return None


def read_result(path: Union[str, Path]) -> RunResult:
    """Load and parse one ``copanion run --output`` file.

    Always returns a :class:`RunResult` — never raises. Use ``.success``
    to branch; read fields via ``.data`` (or ``.get('name')`` for dict
    payloads).

    Example::

        from copanion.results import read_result
        res = read_result("per_item/foo.json")
        if not res.success:
            print(f"FAILED: {res.error}")
        else:
            name = res.get("candidate_name")
    """
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return RunResult(False, None, f"read failed: {e}", None, None, 0, p)

    try:
        wrapper = json.loads(raw)
    except json.JSONDecodeError as e:
        return RunResult(
            False, None, f"wrapper not JSON: {e}", None, None, 0, p,
        )
    if not isinstance(wrapper, dict):
        return RunResult(
            False, None, "wrapper not a JSON object", None, None, 0, p,
        )

    task = wrapper.get("task")
    tool_calls = int(wrapper.get("tool_calls") or 0)

    if not wrapper.get("success"):
        return RunResult(
            success=False,
            data=None,
            error=str(wrapper.get("error") or "subprocess reported failure"),
            raw_result=wrapper.get("result"),
            task=task,
            tool_calls=tool_calls,
            path=p,
        )

    raw_result = wrapper.get("result")
    # When ``result`` is already a JSON value (dict/list/scalar) — e.g.
    # produced by a future version of the CLI — accept it as-is.
    if not isinstance(raw_result, str):
        if raw_result is None:
            return RunResult(
                False, None, "result field is null", None, task, tool_calls, p,
            )
        return RunResult(
            True, raw_result, None, None, task, tool_calls, p,
        )

    data = _extract_inner_json(raw_result)
    if data is None:
        return RunResult(
            success=False,
            data=None,
            error="result field present but not parseable as JSON",
            raw_result=raw_result,
            task=task,
            tool_calls=tool_calls,
            path=p,
        )

    # Robustness: the per-item subagent sometimes re-emits a copy of the
    # outer CLI envelope (``{"success": bool, "result": <payload>,
    # "error": str|null}``) around its actual rubric output. This double-
    # wrap is a recurring LLM trap — see batch-judgment/SKILL.md. Auto-
    # peel a single nested envelope so the merge step receives the real
    # payload instead of every field returning ``None``. Only peel when
    # the shape is unambiguous: a dict whose keys are exactly a subset of
    # ``{success, result, error}`` and at least ``success`` and ``result``
    # are present. This avoids stripping a real rubric payload that
    # happens to expose a ``result`` field of its own.
    if (
        isinstance(data, dict)
        and "success" in data
        and "result" in data
        and set(data.keys()).issubset({"success", "result", "error"})
    ):
        inner_success = bool(data.get("success"))
        inner_result = data.get("result")
        inner_error = data.get("error")
        if not inner_success:
            return RunResult(
                success=False,
                data=None,
                error=str(inner_error or "inner payload reported success=false"),
                raw_result=raw_result,
                task=task,
                tool_calls=tool_calls,
                path=p,
            )
        if isinstance(inner_result, str):
            peeled = _extract_inner_json(inner_result)
            if peeled is not None:
                data = peeled
        elif inner_result is not None:
            data = inner_result

    return RunResult(
        success=True,
        data=data,
        error=None,
        raw_result=raw_result,
        task=task,
        tool_calls=tool_calls,
        path=p,
    )


def read_results(paths: Iterable[Union[str, Path]]) -> List[RunResult]:
    """Convenience: read many ``--output`` files in one call.

    Useful for the typical orchestrator pattern::

        from copanion.results import read_results
        from pathlib import Path
        results = read_results(Path("per_item").glob("*.json"))
        ok = [r for r in results if r.success]
    """
    return [read_result(p) for p in paths]
