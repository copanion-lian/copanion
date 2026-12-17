"""Tests for ``copanion.core.workspace_resolver``.

Covers each layer of the resolver in isolation plus the end-to-end
selection behavior, the LLM-inference fallback, and the install-dir
guard. The LLM client is faked so tests run offline.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from copanion.core.workspace_resolver import (
    WorkspaceResolution,
    _extract_explicit_workspace,
    _is_install_dir,
    _safe_slug,
    _slug_from_task,
    _task_hash,
    resolve_workspace,
)


# ── Settings stub ────────────────────────────────────────────────────


@dataclass
class _StubSettings:
    file_base_path: str = ""
    workspace_resolution: str = "auto"


# ── Fake LLM client ──────────────────────────────────────────────────


class _FakeLLMClient:
    """Minimal LLM client returning a pre-canned JSON dict."""

    def __init__(self, response: Optional[Dict[str, Any]] = None) -> None:
        self._response = response
        self.calls: List[Dict[str, Any]] = []

    async def call(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )
        if self._response is None:
            return {"content": ""}
        # Return as JSON string in content so the resolver parses it.
        import json

        return {"content": json.dumps(self._response)}


# ── Pure helpers ─────────────────────────────────────────────────────


class TestPureHelpers:
    def test_task_hash_stable(self):
        assert _task_hash("hello") == _task_hash("hello")
        assert _task_hash("hello") != _task_hash("world")

    def test_task_hash_empty(self):
        assert _task_hash("") == "__no_task__"
        assert _task_hash("   ") == "__no_task__"

    def test_safe_slug_strips_unsafe(self):
        assert _safe_slug("Hello World!") == "hello-world"
        # ``.`` is filesystem-safe and preserved (e.g. version slugs).
        assert _safe_slug("v1.2.3") == "v1.2.3"
        # Slashes collapse to a single hyphen separator.
        assert _safe_slug("foo/bar/baz") == "foo-bar-baz"
        assert _safe_slug("") == "task"

    def test_safe_slug_caps_length(self):
        long = "a" * 200
        assert len(_safe_slug(long)) <= 60

    def test_slug_from_task_includes_hash(self):
        slug = _slug_from_task("Set up the venv for the project", "abc123abc123")
        assert "abc123abc123" in slug
        assert slug.startswith("set-up-the-venv-for-the")

    def test_slug_from_empty_task(self):
        slug = _slug_from_task("", "deadbeef0000")
        assert slug == "task-deadbeef0000"


class TestExplicitExtraction:
    def test_workspace_equals(self):
        assert _extract_explicit_workspace("workspace=/tmp/foo do stuff") == "/tmp/foo"

    def test_workspace_colon(self):
        assert _extract_explicit_workspace("workspace: /tmp/bar then plan") == "/tmp/bar"

    def test_cwd_equals(self):
        assert _extract_explicit_workspace("cwd=/abs/path/x and act") == "/abs/path/x"

    def test_working_directory_phrase(self):
        assert (
            _extract_explicit_workspace("Working directory is /opt/proj. Then read foo.")
            == "/opt/proj"
        )

    def test_relative_paths_rejected(self):
        # We require an absolute path — relative slugs are noise.
        assert _extract_explicit_workspace("workspace=foo do stuff") is None

    def test_no_match(self):
        assert _extract_explicit_workspace("Just a plain task with no path mention") is None
        assert _extract_explicit_workspace("") is None


class TestInstallDirGuard:
    def test_detects_copanion_install(self, tmp_path):
        pyproj = tmp_path / "pyproject.toml"
        pyproj.write_text('[project]\nname = "copanion"\nversion = "0.1.0"\n')
        assert _is_install_dir(str(tmp_path)) is True

    def test_walks_ancestors(self, tmp_path):
        pyproj = tmp_path / "pyproject.toml"
        pyproj.write_text('[project]\nname = "copanion"\nversion = "0.1.0"\n')
        sub = tmp_path / "scripts" / "deep"
        sub.mkdir(parents=True)
        assert _is_install_dir(str(sub)) is True

    def test_rejects_unrelated_project(self, tmp_path):
        pyproj = tmp_path / "pyproject.toml"
        pyproj.write_text('[project]\nname = "totally-other-thing"\n')
        assert _is_install_dir(str(tmp_path)) is False

    def test_no_pyproject(self, tmp_path):
        assert _is_install_dir(str(tmp_path)) is False


# ── End-to-end resolver ──────────────────────────────────────────────


@pytest.fixture
def file_base(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir()
    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    return str(base)


def _make_settings(file_base: str = "", mode: str = "auto") -> _StubSettings:
    return _StubSettings(file_base_path=file_base, workspace_resolution=mode)


class TestResolverEndToEnd:
    @pytest.mark.asyncio
    async def test_explicit_path_wins(self, tmp_path, file_base):
        target = tmp_path / "explicit_ws"
        task = f"workspace={target} please do the task"
        res = await resolve_workspace(
            task=task,
            settings=_make_settings(file_base),
            llm_client=_FakeLLMClient(),  # should NOT be called
            launch_cwd="/somewhere/else",
        )
        assert res.source == "explicit"
        assert os.path.realpath(res.path) == os.path.realpath(str(target))
        assert os.path.isdir(res.path)

    @pytest.mark.asyncio
    async def test_memory_recall_exact_hit(self, tmp_path, file_base):
        # Pre-populate registry with our task hash
        from copanion.skills.workspace_registry import WorkspaceRegistry

        prior_ws = tmp_path / "prior_ws"
        prior_ws.mkdir()
        task = "Set up the venv for project alpha"
        registry = WorkspaceRegistry(file_base_path=file_base)
        registry.record(
            task_hash=_task_hash(task),
            path=str(prior_ws),
            slug="prior",
            task_description=task,
        )

        res = await resolve_workspace(
            task=task,
            settings=_make_settings(file_base),
            llm_client=_FakeLLMClient(),
            launch_cwd="/some/launch/cwd",
        )
        assert res.source == "memory_recall_exact"
        assert res.path == str(prior_ws)

    @pytest.mark.asyncio
    async def test_llm_picks_existing_workspace(self, tmp_path, file_base):
        # Registry has an entry with a different task_hash, but the
        # fake LLM tells us to reuse it.
        from copanion.skills.workspace_registry import WorkspaceRegistry

        existing = tmp_path / "existing_ws"
        existing.mkdir()
        registry = WorkspaceRegistry(file_base_path=file_base)
        registry.record(
            task_hash="aaaaaaaaaaaa",
            path=str(existing),
            slug="legacy",
            task_description="Old phrasing of the task",
        )
        llm = _FakeLLMClient(
            response={
                "action": "reuse",
                "path": str(existing),
                "is_continuation": True,
                "rationale": "Same project, different phrasing",
            }
        )

        res = await resolve_workspace(
            task="Continue the project we set up earlier",
            settings=_make_settings(file_base),
            llm_client=llm,
            launch_cwd="/elsewhere",
        )
        assert res.source == "memory_recall_fuzzy"
        assert res.path == str(existing)
        assert llm.calls, "LLM should have been called for inference"

    @pytest.mark.asyncio
    async def test_fuzzy_reuse_rejected_when_classifier_says_not_continuation(self, tmp_path, file_base):
        from copanion.skills.workspace_registry import WorkspaceRegistry

        existing = tmp_path / "existing_ws"
        existing.mkdir()
        registry = WorkspaceRegistry(file_base_path=file_base)
        registry.record(
            task_hash="aaaaaaaaaaaa",
            path=str(existing),
            slug="msra-social-computing-group-analysis",
            task_description="[org-research] Run a deep analysis for MSRA Social Computing Group.",
        )
        llm = _FakeLLMClient(
            response={
                "action": "reuse",
                "path": str(existing),
                "is_continuation": False,
                "rationale": "Both tasks mention MSRA.",
            }
        )

        res = await resolve_workspace(
            task="[deep research] Survey Xing Xie's latest published papers.",
            settings=_make_settings(file_base),
            llm_client=llm,
            launch_cwd="/elsewhere",
        )

        assert res.source == "auto_provisioned"
        assert res.path != str(existing)

    @pytest.mark.asyncio
    async def test_fuzzy_reuse_requires_structured_continuation_intent(self, tmp_path, file_base):
        from copanion.skills.workspace_registry import WorkspaceRegistry

        existing = tmp_path / "existing_ws"
        existing.mkdir()
        WorkspaceRegistry(file_base_path=file_base).record(
            task_hash="bbbbbbbbbbbb",
            path=str(existing),
            slug="prior",
            task_description="Prior project",
        )
        llm = _FakeLLMClient(
            response={
                "action": "reuse",
                "path": str(existing),
                "rationale": "Ambiguous reuse response without structured intent",
            }
        )

        res = await resolve_workspace(
            task="A task that may share words but did not ask to continue",
            settings=_make_settings(file_base),
            llm_client=llm,
            launch_cwd="/elsewhere",
        )

        assert res.source == "auto_provisioned"
        assert res.path != str(existing)

    @pytest.mark.asyncio
    async def test_llm_proposes_new_slug(self, tmp_path, file_base):
        llm = _FakeLLMClient(
            response={
                "action": "new",
                "slug": "venv-setup",
                "rationale": "fresh setup task",
            }
        )
        res = await resolve_workspace(
            task="please set up a venv for the project",
            settings=_make_settings(file_base),
            llm_client=llm,
            launch_cwd="/anywhere",
        )
        assert res.source == "auto_provisioned"
        assert res.path.startswith(os.path.join(file_base, "workspaces"))
        assert "venv-setup" in res.path
        assert res.created is True
        assert os.path.isdir(res.path)

    @pytest.mark.asyncio
    async def test_auto_provision_when_no_llm(self, tmp_path, file_base):
        res = await resolve_workspace(
            task="A brand new task with no prior workspace",
            settings=_make_settings(file_base),
            llm_client=None,
            launch_cwd="/anywhere",
        )
        assert res.source == "auto_provisioned"
        assert res.path.startswith(os.path.join(file_base, "workspaces"))
        assert os.path.isdir(res.path)

    @pytest.mark.asyncio
    async def test_auto_provision_round_trips_to_recall(self, tmp_path, file_base):
        """After auto-provisioning, a re-run with the same task hits Layer 2."""
        task = "Stable repeated task description"
        res1 = await resolve_workspace(
            task=task,
            settings=_make_settings(file_base),
            llm_client=None,
            launch_cwd="/anywhere",
        )
        assert res1.source == "auto_provisioned"
        first_path = res1.path

        # Second run — should now hit memory_recall_exact.
        res2 = await resolve_workspace(
            task=task,
            settings=_make_settings(file_base),
            llm_client=None,
            launch_cwd="/anywhere",
        )
        assert res2.source == "memory_recall_exact"
        assert res2.path == first_path

    @pytest.mark.asyncio
    async def test_install_dir_guard_redirects(self, tmp_path, monkeypatch):
        # Simulate launch from copanion install dir, with no FILE_BASE_PATH.
        install = tmp_path / "copanion_src"
        install.mkdir()
        (install / "pyproject.toml").write_text(
            '[project]\nname = "copanion"\nversion = "0.1.0"\n'
        )
        # Redirect ~ to tmp_path so the fallback dir lands in tmp.
        monkeypatch.setenv("HOME", str(tmp_path))

        res = await resolve_workspace(
            task="Some task without explicit workspace",
            settings=_make_settings(""),  # FILE_BASE_PATH unset
            llm_client=None,
            launch_cwd=str(install),
        )
        assert res.source == "auto_provisioned_fallback"
        assert os.path.realpath(res.path).startswith(
            os.path.realpath(str(tmp_path / ".copanion" / "workspaces"))
        )

    @pytest.mark.asyncio
    async def test_mode_cwd_forces_launch_cwd(self, tmp_path, file_base):
        target = tmp_path / "launch_here"
        target.mkdir()
        res = await resolve_workspace(
            task="Anything",
            settings=_make_settings(file_base, mode="cwd"),
            llm_client=_FakeLLMClient(),
            launch_cwd=str(target),
        )
        assert res.source == "launch_cwd_forced"
        assert os.path.realpath(res.path) == os.path.realpath(str(target))

    @pytest.mark.asyncio
    async def test_mode_file_base_only_skips_recall(self, tmp_path, file_base):
        # Even with a registry hit, file_base_only should auto-provision.
        from copanion.skills.workspace_registry import WorkspaceRegistry

        prior = tmp_path / "prior"
        prior.mkdir()
        task = "Repeated task"
        registry = WorkspaceRegistry(file_base_path=file_base)
        registry.record(
            task_hash=_task_hash(task),
            path=str(prior),
            slug="prior",
            task_description=task,
        )

        res = await resolve_workspace(
            task=task,
            settings=_make_settings(file_base, mode="file_base_only"),
            llm_client=_FakeLLMClient(),
            launch_cwd="/anywhere",
        )
        assert res.source == "auto_provisioned"
        assert res.path != str(prior)
        assert res.created is True

    @pytest.mark.asyncio
    async def test_already_set_short_circuits(self, tmp_path, file_base):
        existing = tmp_path / "already_set_ws"
        existing.mkdir()
        res = await resolve_workspace(
            task="Some task",
            settings=_make_settings(file_base),
            llm_client=_FakeLLMClient(),
            launch_cwd="/elsewhere",
            already_set=str(existing),
        )
        assert res.source == "external_already_set"
        assert res.path == str(existing)

    @pytest.mark.asyncio
    async def test_llm_failure_falls_through_to_auto_provision(self, tmp_path, file_base):
        class _BrokenClient:
            async def call(self, **_kwargs):
                raise RuntimeError("simulated provider outage")

        res = await resolve_workspace(
            task="Some task",
            settings=_make_settings(file_base),
            llm_client=_BrokenClient(),
            launch_cwd="/anywhere",
        )
        assert res.source == "auto_provisioned"
        assert os.path.isdir(res.path)


# ── as_log_line smoke ────────────────────────────────────────────────


def test_as_log_line():
    res = WorkspaceResolution(
        path="/tmp/x",
        source="auto_provisioned",
        rationale="just made it",
        created=True,
        task_hash="abc",
        slug="x",
    )
    line = res.as_log_line()
    assert "/tmp/x" in line
    assert "auto_provisioned" in line
    assert "created" in line
    assert "just made it" in line
