"""Small, deterministic failure classification for tool errors."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

FailureClass = Literal[
    "missing_file",
    "bad_command_invocation",
    "dependency_missing",
    "permission_denied",
    "network_error",
    "gpu_cuda",
    "oom",
    "timeout",
    "runtime_error",
    "incomplete_progress",
    "validation_failed",
    "user_abort",
    "unknown",
]

Confidence = Literal["low", "medium", "high"]


@dataclass
class ClassifiedFailure:
    failure_class: FailureClass
    confidence: Confidence
    evidence: str
    suggested_policy: str


_POLICIES: dict[FailureClass, str] = {
    "missing_file": "List the parent directory or locate the artifact before retrying.",
    "bad_command_invocation": "Inspect the command usage or source before retrying.",
    "dependency_missing": "Install or import-check the dependency in the same interpreter before rerun.",
    "permission_denied": "Check write permissions or request access before retrying.",
    "network_error": "Retry with backoff or use an alternate source if connectivity is unavailable.",
    "gpu_cuda": "Reduce batch/concurrency, isolate the failed trial, and preserve partial outputs.",
    "oom": "Reduce memory pressure, batch size, or concurrency and preserve partial outputs.",
    "timeout": "Register job state and reattach later instead of repeatedly blocking the chat loop.",
    "runtime_error": "Treat the run as failed; inspect the traceback and fix the smallest relevant cause before rerunning.",
    "incomplete_progress": "Treat the job as interrupted/failed; inspect partial artifacts before retrying.",
    "validation_failed": "Treat the validation result as a hard blocker until corrected.",
    "user_abort": "Stop the current action and preserve state for possible resume.",
    "unknown": "Inspect stderr/stdout and choose the smallest safe next diagnostic step.",
}


def _hit(text: str, *patterns: str) -> str | None:
    for pattern in patterns:
        m = re.search(pattern, text, flags=re.IGNORECASE | re.MULTILINE)
        if m:
            return m.group(0)[:240]
    return None


def _result(failure_class: FailureClass, confidence: Confidence, evidence: str) -> ClassifiedFailure:
    return ClassifiedFailure(
        failure_class=failure_class,
        confidence=confidence,
        evidence=evidence.strip()[:500],
        suggested_policy=_POLICIES[failure_class],
    )


def classify_failure(
    *,
    tool_name: str,
    error_text: str = "",
    stdout: str = "",
    stderr: str = "",
    exit_code: int | None = None,
    command: str | None = None,
) -> ClassifiedFailure:
    """Classify a failed tool call using conservative string heuristics."""

    blob = "\n".join(
        str(part or "")
        for part in (tool_name, command, error_text, stderr, stdout)
    )
    output_blob = "\n".join(
        str(part or "") for part in (error_text, stderr, stdout)
    )
    tool_l = (tool_name or "").lower()

    if _hit(blob, r"\b(user|operation) abort(?:ed)?\b", r"\babort_event\b"):
        return _result("user_abort", "high", "explicit abort signal")

    if "validation" in tool_l and _hit(
        output_blob,
        r"\bfailed\b",
        r"\bblocked\b",
        r"\berror\b",
    ):
        return _result("validation_failed", "high", "validation tool reported failure")

    evidence = _hit(
        output_blob,
        r"\bHARD BLOCK:\s*[^\n]*",
        r"\bVALIDATION GATE:\s*[^\n]*",
        r"\bcompletion validation failed\b[^\n]*",
    )
    if evidence:
        return _result("validation_failed", "high", evidence)

    evidence = _hit(blob, r"no such file or directory", r"file not found", r"cannot find (?:the )?(?:file|path)", r"\bENOENT\b")
    if evidence:
        return _result("missing_file", "high", evidence)

    evidence = _hit(blob, r"ModuleNotFoundError: No module named ['\"][^'\"]+['\"]", r"ImportError: No module named [^\n]+")
    if evidence:
        return _result("dependency_missing", "high", evidence)

    evidence = _hit(
        blob,
        r"permission denied",
        r"\bEACCES\b",
        r"operation not permitted",
        r"\bHTTP\s*403\b",
        r"\b403\s*[-: ]\s*Forbidden\b",
        r"\baccess (?:to this page )?(?:is )?forbidden\b",
        r"\baccess denied\b",
        r"\brequest resembles an abusive automated request\b",
        r"\bautomated request(?:s)? (?:blocked|denied|detected)\b",
        r"\bbot detection\b",
    )
    if evidence:
        return _result("permission_denied", "high", evidence)

    evidence = _hit(blob, r"CUDA(?: unknown)? error", r"\bcuda error\b", r"\bCUBLAS\b", r"device-side assert", r"CUDA out of memory")
    if evidence:
        return _result("gpu_cuda", "high", evidence)

    evidence = _hit(blob, r"\bout of memory\b", r"\bOOM\b", r"\bkilled\b")
    if evidence:
        return _result("oom", "medium", evidence)

    evidence = _hit(
        blob,
        r"timed? out",
        r"timeout",
        r"deadline[_ ]exceeded",
        r"budget[_ ]limit",
    )
    if evidence:
        return _result("timeout", "high", evidence)

    evidence = _hit(blob, r"temporary failure in name resolution", r"could not resolve host", r"connection refused", r"network is unreachable", r"ConnectionError", r"DNS")
    if evidence:
        return _result("network_error", "medium", evidence)

    if exit_code == 2 and _hit(blob, r"\busage:", r"unrecognized arguments?", r"the following arguments? (?:is|are) required"):
        return _result("bad_command_invocation", "high", "exit code 2 with command usage text")

    evidence = _hit(
        blob,
        r"Traceback \(most recent call last\):",
        r"\bAssertionError\b[^\n]*",
        r"\bRuntimeError\b[^\n]*",
        r"\bValueError\b[^\n]*",
        r"\bTypeError\b[^\n]*",
    )
    if evidence:
        return _result("runtime_error", "high", evidence)

    return _result("unknown", "low", (error_text or stderr or stdout or "unclassified failure"))
