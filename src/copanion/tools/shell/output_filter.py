"""Terminal output de-noising helpers (progress bars / CR redraws)."""

import re


_PROGRESS_BAR_RE = re.compile(
    r"^(?P<prefix>[^\r\n]*?)"
    r"(?:\d+%\s*\|[^\|]*\|\s*)?"
    r"(?:\d+/\d+\s*\[[^\]]*\])"
    r"\s*$"
)
_BLOCK_CHARS_RE = re.compile(r"[█▏▎▍▌▋▊▉▕▖▗▘▙▚▛▜▝▞▟]")

# Model-load specific signature so we can collapse the *whole* shard-load
# block down to one line.
_MODEL_LOAD_PREFIX_RE = re.compile(
    r"^\s*(?:Loading\s+(?:weights|checkpoint\s+shards?)|"
    r"Fetching\s+\d+\s+files?|Downloading\s+(?:shards?|model)|"
    r"model\.safetensors\.index\.json)",
    re.IGNORECASE,
)


def _looks_like_progress_line(line: str) -> bool:
    """Return True when ``line`` is a tqdm-style progress bar."""
    s = line.rstrip()
    if not s:
        return False
    if _BLOCK_CHARS_RE.search(s):
        return True
    if _PROGRESS_BAR_RE.match(s):
        return True
    return False


def _collapse_cr_redraws(text: str) -> str:
    """Replace each ``\\r``-redrawn segment within a line with only its
    last segment. tqdm rendered to a TTY uses bare carriage returns to
    overwrite the same physical line — when we capture stdout we get
    every intermediate redraw concatenated. Keeping only the final
    segment is what a human terminal would have shown.
    """
    # Windows normal line endings are CRLF, not terminal redraws. Normalize
    # them before looking for bare carriage returns, otherwise ordinary
    # stdout like ``hello\r\n`` collapses to an empty line.
    text = text.replace("\r\n", "\n")
    if "\r" not in text:
        return text
    out_lines = []
    for line in text.split("\n"):
        if "\r" in line:
            # Take only the last segment between CRs — that's the final
            # state the terminal would have rendered for this row.
            line = line.split("\r")[-1]
        out_lines.append(line)
    return "\n".join(out_lines)


def _squash_progress_runs(text: str, *, max_runs_to_keep: int = 0) -> str:
    """Collapse contiguous runs of progress-bar-shaped lines into a
    single summary line.

    A "run" is ≥3 consecutive lines that match the progress-bar
    heuristics. Shorter runs are left alone (they may be legitimate
    diagnostic output that happens to look bar-shaped).

    When a run contains a model-load prefix (``Loading weights:``,
    ``Loading checkpoint shards``, ``Fetching N files``, …) we emit a
    tighter summary: ``[model load progress suppressed: N lines, final
    state: <last line>]``. Otherwise the summary is generic.

    ``max_runs_to_keep`` is reserved for future use (e.g. keep the first
    and last run intact when there are several distinct progress
    sections). Default 0 = collapse all runs.
    """
    lines = text.split("\n")
    if len(lines) < 3:
        return text
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if not _looks_like_progress_line(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        # Found a run start — extend while consecutive lines also look
        # progress-shaped (allow at most 1 blank line between for robustness).
        start = i
        last_progress = i
        j = i + 1
        while j < n:
            if _looks_like_progress_line(lines[j]):
                last_progress = j
                j += 1
            elif lines[j].strip() == "" and j + 1 < n and _looks_like_progress_line(lines[j + 1]):
                j += 1  # tolerate one blank line inside the run
            else:
                break
        run_len = last_progress - start + 1
        if run_len < 3:
            # too short to be worth squashing — keep as-is
            out.extend(lines[start:last_progress + 1])
        else:
            final_state = lines[last_progress].rstrip()
            # Look at the first non-blank line for model-load detection.
            head = next((lines[k] for k in range(start, last_progress + 1) if lines[k].strip()), "")
            if _MODEL_LOAD_PREFIX_RE.match(head):
                out.append(
                    f"[model load progress suppressed: {run_len} lines, "
                    f"final state: {final_state[:200]}]"
                )
            else:
                out.append(
                    f"[{run_len} progress-bar lines squashed, "
                    f"final state: {final_state[:200]}]"
                )
        i = last_progress + 1
    return "\n".join(out)


def _squash_progress_noise(text: str) -> str:
    """Top-level entry point: apply CR collapse then progress-run squash.

    No-op when ``text`` is empty. Safe to call on both stdout and stderr.
    The result preserves all non-progress lines verbatim.
    """
    if not text:
        return text
    text = _collapse_cr_redraws(text)
    text = _squash_progress_runs(text)
    return text
