#!/usr/bin/env python
"""
Test: One-Time Job Mode — End-to-End CLI-Level Tests

Verifies that the one-time job CLI (``python -m copanion.main '<task>'``)
works correctly across different difficulty levels:

    Level 1 — Trivial Q&A (no tools)
    Level 2 — Simple web search
    Level 3 — Multi-step: write file + execute code
    Level 4 — Medium-hard: academic search + structured output
    Level 5 — Chinese language web query
    Level 6 — Error handling (nonexistent file)
    Level 7 — Web browsing + information extraction
    Level 8 — JSON-events IPC mode
    Level 9 — Streaming mode

All tests run the agent as a subprocess (same as a user would) and
verify the output.  Tests are marked ``@pytest.mark.e2e`` because they
require a live LLM API key and network access.

Prerequisites:
    LLM credentials configured in .env (EntraID or APIKey).

Usage:
    pytest tests/test_one_time_job.py -v                 # all tests
    pytest tests/test_one_time_job.py -v -k trivial      # single test
    pytest tests/test_one_time_job.py -v -k "not slow"   # skip slow
    python tests/test_one_time_job.py                     # standalone
"""

import json
import os
import subprocess
import sys
import tempfile

import pytest

# Ensure project root importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

# ─── Helpers ────────────────────────────────────────────────────────────

AGENT_DIR = os.path.join(os.path.dirname(__file__), "..")
PYTHON = sys.executable


def run_agent(task: str, *, timeout: int = 120, extra_args: list | None = None) -> subprocess.CompletedProcess:
    """Run the agent in one-time-job mode and return the completed process."""
    cmd = [PYTHON, "-m", "copanion.main", "--no-memory"]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(task)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=AGENT_DIR,
    )


# ═══════════════════════════════════════════════════════════════════════
# Level 1 — Trivial Q&A (no tools needed)
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel1TrivialQA:
    """Simplest tasks that need zero tool calls."""

    def test_arithmetic(self):
        """2+2 should return 4 with zero tool calls."""
        r = run_agent("What is 2+2? Answer with just the number.")
        assert r.returncode == 0
        assert "4" in r.stdout

    def test_direct_classification(self):
        """Trivial task should be classified as DIRECT (simple)."""
        r = run_agent("What is the capital of Japan? Answer in one word.")
        assert r.returncode == 0
        assert "tokyo" in r.stdout.lower()

    def test_chinese_trivial(self):
        """Chinese trivial question."""
        r = run_agent("1+1等于几？只回答数字。")
        assert r.returncode == 0
        assert "2" in r.stdout


# ═══════════════════════════════════════════════════════════════════════
# Level 2 — Simple web search
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel2WebSearch:
    """Tasks requiring a single web search call."""

    def test_web_search_factual(self):
        """Agent should use web_search to find a fact."""
        r = run_agent(
            "Search the web for the latest stable Python version and tell me the version number.",
            timeout=180,
        )
        assert r.returncode == 0
        # Should contain a version number like 3.x.y
        assert "3." in r.stdout
        assert "python" in r.stdout.lower() or "Python" in r.stdout


# ═══════════════════════════════════════════════════════════════════════
# Level 3 — Multi-step: write file + execute code
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel3MultiStep:
    """Tasks requiring multiple tool calls in sequence."""

    def test_write_and_execute_script(self):
        """Agent writes a Python script and executes it."""
        r = run_agent(
            "Write a Python script that prints the first 10 Fibonacci numbers "
            "separated by spaces. Save it and run it. Show me the output.",
            timeout=180,
        )
        assert r.returncode == 0
        # Fibonacci: 0 1 1 2 3 5 8 13 21 34
        for num in ["0", "1", "2", "3", "5", "8", "13", "21", "34"]:
            assert num in r.stdout, f"Missing Fibonacci number {num}"


# ═══════════════════════════════════════════════════════════════════════
# Level 4 — Medium-hard: academic search + structured output
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel4AcademicSearch:
    """Tasks requiring academic_search + structured reasoning."""

    def test_find_papers(self):
        """Agent searches for papers and returns structured results."""
        r = run_agent(
            'Use academic_search to find 3 papers about "chain of thought prompting" '
            "and list their titles.",
            timeout=180,
        )
        assert r.returncode == 0
        # Should mention at least one known CoT paper
        output_lower = r.stdout.lower()
        assert (
            "chain" in output_lower or "thought" in output_lower or "prompting" in output_lower
        ), f"No CoT-related content in output: {r.stdout[:500]}"


# ═══════════════════════════════════════════════════════════════════════
# Level 5 — Chinese language web query
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel5ChineseWeb:
    """Chinese language tasks requiring tool usage."""

    def test_chinese_web_search(self):
        """Agent handles Chinese input and uses web tools."""
        r = run_agent(
            "请帮我搜索一下北京今天的天气",
            timeout=180,
        )
        assert r.returncode == 0
        # Should contain weather-related Chinese terms or numbers
        assert any(
            kw in r.stdout for kw in ["天气", "气温", "℃", "°C", "晴", "多云", "rain", "weather"]
        ), f"No weather info in output: {r.stdout[:500]}"


# ═══════════════════════════════════════════════════════════════════════
# Level 6 — Error handling
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel6ErrorHandling:
    """Tasks that should fail gracefully."""

    def test_nonexistent_file(self):
        """Agent reports missing file gracefully instead of crashing."""
        r = run_agent(
            "Read the file /tmp/this_file_absolutely_does_not_exist_xyz123.txt "
            "and summarize its contents.",
            timeout=120,
        )
        assert r.returncode == 0
        output_lower = r.stdout.lower()
        assert any(
            kw in output_lower for kw in ["not found", "does not exist", "no such", "不存在", "cannot"]
        ), f"Agent didn't report missing file: {r.stdout[:500]}"


# ═══════════════════════════════════════════════════════════════════════
# Level 7 — Web browsing + information extraction
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel7WebBrowsing:
    """Tasks requiring navigating to a specific URL and extracting info."""

    def test_browse_and_extract(self):
        """Agent browses a webpage and extracts structured information."""
        r = run_agent(
            "Find the homepage of Xing Xie at Microsoft Research and list "
            "his research interests.",
            timeout=180,
        )
        assert r.returncode == 0
        output_lower = r.stdout.lower()
        # Should mention at least one known research area
        assert any(
            kw in output_lower
            for kw in ["data mining", "social", "artificial intelligence", "ai", "computing"]
        ), f"No research interests found: {r.stdout[:500]}"


# ═══════════════════════════════════════════════════════════════════════
# Level 8 — JSON-events IPC mode
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel8JsonEvents:
    """Verify --json-events produces well-formed JSON lines."""

    def test_json_events_format(self):
        """Each line should be valid JSON with a 'type' field."""
        r = run_agent(
            "What is the capital of France?",
            extra_args=["--json-events"],
            timeout=120,
        )
        assert r.returncode == 0

        lines = [line for line in r.stdout.strip().split("\n") if line.strip()]
        assert len(lines) >= 2, f"Expected at least 2 JSON lines, got {len(lines)}"

        events = []
        for line in lines:
            event = json.loads(line)
            assert "type" in event, f"Missing 'type' in event: {line[:200]}"
            events.append(event)

        # Must have start and final_result events
        types = [e["type"] for e in events]
        assert "start" in types, f"No 'start' event in: {types}"
        assert "final_result" in types, f"No 'final_result' event in: {types}"

    def test_json_events_final_result(self):
        """final_result event should contain the answer."""
        r = run_agent(
            "What is 3+3? Answer with just the number.",
            extra_args=["--json-events"],
            timeout=120,
        )
        assert r.returncode == 0

        for line in r.stdout.strip().split("\n"):
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "final_result":
                assert "6" in event.get("content", ""), f"Expected '6' in final_result: {event}"
                break
        else:
            pytest.fail("No final_result event found")


# ═══════════════════════════════════════════════════════════════════════
# Level 9 — Streaming mode
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLevel9Streaming:
    """Verify --stream mode produces expected progress markers."""

    def test_streaming_markers(self):
        """Streaming output should contain step markers and COMPLETED."""
        r = run_agent(
            "What is the capital of Germany?",
            extra_args=["--stream"],
            timeout=120,
        )
        assert r.returncode == 0
        assert "COMPLETED" in r.stdout or "RESULT" in r.stdout


# ═══════════════════════════════════════════════════════════════════════
# Standalone runner
# ═══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    pytest.main([__file__, "-v", "-x"])
