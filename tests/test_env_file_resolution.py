"""Regression tests for cwd-independent ``.env`` discovery.

Background: pydantic-settings's default ``env_file=".env"`` is resolved
against the cwd at ``Settings()`` instantiation. When ``copanion run
"..."`` was invoked from any directory other than the repo, no settings
loaded and the user got the misleading error
``"OPENAI_API_KEY is required for APIKey authentication"`` even though
their ``.env`` declared ``API_TYPE=EntraID``. ``_resolve_env_file`` walks
a fixed search path (env-var override > cwd > XDG > ~/.copanion >
package walk-up) so the CLI works from any cwd; ``get_settings`` warns
once when nothing was found.
"""

from __future__ import annotations

import os
import textwrap
from pathlib import Path

import pytest


def _reset_module_caches():
    """Force every test to start from a clean cache + warning flag."""
    from copanion.utils import config as _cfg
    _cfg._resolve_env_file.cache_clear()
    _cfg._warned_no_env_file = False


def _isolate_search_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point all the resolver's lookup directories at empty subdirs of
    ``tmp_path`` so a stray ``.env`` on the test machine can't influence
    results.
    """
    # Override $HOME so ~/.config/copanion/ and ~/.copanion/ live under
    # tmp_path and are guaranteed empty.
    monkeypatch.setenv("HOME", str(tmp_path))
    # Drop any explicit override that may be set in CI.
    monkeypatch.delenv("COPANION_ENV_FILE", raising=False)
    # Run from an isolated cwd that has no .env.
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    _reset_module_caches()


# ─── _resolve_env_file ────────────────────────────────────────────


class TestResolveEnvFile:

    def test_repairs_missing_home_when_user_lookup_is_unavailable(
        self, tmp_path, monkeypatch
    ):
        from copanion.utils import config as _cfg

        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.delenv("USERPROFILE", raising=False)
        monkeypatch.setattr(
            _cfg.Path,
            "home",
            classmethod(
                lambda cls: (_ for _ in ()).throw(
                    RuntimeError("Could not determine home directory.")
                )
            ),
        )
        fallback = tmp_path / "copanion-home-test"

        def fake_mkdtemp(*, prefix):
            assert prefix == "copanion-home-"
            fallback.mkdir(mode=0o700)
            return str(fallback)

        monkeypatch.setattr(_cfg.tempfile, "mkdtemp", fake_mkdtemp)

        home = _cfg.ensure_home_directory()

        assert home == str(fallback)
        assert os.environ["HOME"] == home
        assert Path(home).is_dir()
        assert Path(home).stat().st_mode & 0o777 == 0o700

    def test_userprofile_is_promoted_to_home(self, tmp_path, monkeypatch):
        from copanion.utils import config as _cfg

        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setattr(_cfg.sys, "platform", "win32")

        assert _cfg.ensure_home_directory() == str(tmp_path)
        assert os.environ["HOME"] == str(tmp_path)

    def test_windows_home_is_promoted_to_userprofile(self, tmp_path, monkeypatch):
        from copanion.utils import config as _cfg

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("USERPROFILE", raising=False)
        monkeypatch.setattr(_cfg.sys, "platform", "win32")

        assert _cfg.ensure_home_directory() == str(tmp_path)
        assert os.environ["USERPROFILE"] == str(tmp_path)

    def test_unix_does_not_treat_userprofile_as_home(self, tmp_path, monkeypatch):
        from copanion.utils import config as _cfg

        unix_home = tmp_path / "unix-home"
        windows_home = tmp_path / "windows-home"
        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.setenv("USERPROFILE", str(windows_home))
        monkeypatch.setattr(_cfg.sys, "platform", "linux")
        monkeypatch.setattr(_cfg.Path, "home", classmethod(lambda cls: unix_home))

        assert _cfg.ensure_home_directory() == str(unix_home)
        assert os.environ["HOME"] == str(unix_home)

    @pytest.mark.parametrize("name", ["HOME", "USERPROFILE"])
    def test_empty_home_variable_is_treated_as_missing(
        self, name, tmp_path, monkeypatch
    ):
        from copanion.utils import config as _cfg

        fallback = tmp_path / "resolved-home"
        monkeypatch.setenv(name, "")
        monkeypatch.delenv("USERPROFILE" if name == "HOME" else "HOME", raising=False)
        monkeypatch.setattr(_cfg.sys, "platform", "linux")
        monkeypatch.setattr(_cfg.Path, "home", classmethod(lambda cls: fallback))

        assert _cfg.ensure_home_directory() == str(fallback)
        assert os.environ["HOME"] == str(fallback)

    def test_returns_none_when_no_candidate_exists(self, tmp_path, monkeypatch):
        """Direct unit-test of the empty-search-path case. We patch the
        config module's ``Path`` attribute so the package walk-up sees
        only the empty ``tmp_path`` ancestor chain — under editable
        install the real walk-up would otherwise discover the repo's
        own ``.env``."""
        _isolate_search_path(tmp_path, monkeypatch)
        from copanion.utils import config as _cfg

        original_path = _cfg.Path
        fake_module_dir = tmp_path / "fake_pkg" / "utils"
        fake_module_dir.mkdir(parents=True)

        class _PinnedPath(original_path):  # type: ignore[misc, valid-type]
            """Subclass that returns the fake module dir when called
            with the real config module's ``__file__`` — leaves every
            other Path() construction unchanged."""
            def __new__(cls, *args, **kwargs):
                if args and isinstance(args[0], str) and args[0].endswith(
                    "copanion/utils/config.py"
                ):
                    return original_path(str(fake_module_dir / "config.py"))
                return original_path.__new__(original_path, *args, **kwargs)

        monkeypatch.setattr(_cfg, "Path", _PinnedPath)
        _cfg._resolve_env_file.cache_clear()
        assert _cfg._resolve_env_file() is None

    def test_picks_cwd_env_first(self, tmp_path, monkeypatch):
        _isolate_search_path(tmp_path, monkeypatch)
        cwd_env = Path.cwd() / ".env"
        cwd_env.write_text("API_TYPE=APIKey\n", encoding="utf-8")
        from copanion.utils.config import _resolve_env_file
        _resolve_env_file.cache_clear()
        assert _resolve_env_file() == os.path.abspath(str(cwd_env))

    def test_explicit_override_wins(self, tmp_path, monkeypatch):
        _isolate_search_path(tmp_path, monkeypatch)
        cwd_env = Path.cwd() / ".env"
        cwd_env.write_text("FROM=cwd\n", encoding="utf-8")
        override = tmp_path / "explicit.env"
        override.write_text("FROM=explicit\n", encoding="utf-8")
        monkeypatch.setenv("COPANION_ENV_FILE", str(override))
        from copanion.utils.config import _resolve_env_file
        _resolve_env_file.cache_clear()
        assert _resolve_env_file() == os.path.abspath(str(override))

    def test_xdg_user_config_used_when_no_cwd_env(self, tmp_path, monkeypatch):
        _isolate_search_path(tmp_path, monkeypatch)
        xdg = tmp_path / ".config" / "copanion"
        xdg.mkdir(parents=True)
        xdg_env = xdg / ".env"
        xdg_env.write_text("FROM=xdg\n", encoding="utf-8")
        from copanion.utils.config import _resolve_env_file
        _resolve_env_file.cache_clear()
        assert _resolve_env_file() == str(xdg_env)

    def test_legacy_user_config_used_when_no_cwd_or_xdg(self, tmp_path, monkeypatch):
        _isolate_search_path(tmp_path, monkeypatch)
        legacy = tmp_path / ".copanion"
        legacy.mkdir()
        legacy_env = legacy / ".env"
        legacy_env.write_text("FROM=legacy\n", encoding="utf-8")
        from copanion.utils.config import _resolve_env_file
        _resolve_env_file.cache_clear()
        assert _resolve_env_file() == str(legacy_env)

    def test_explicit_override_ignored_when_path_doesnt_exist(self, tmp_path, monkeypatch):
        """The override is a *file* check, not a string-truthiness check
        — pointing at a non-existent path falls through to the rest of
        the search instead of silently using nothing."""
        _isolate_search_path(tmp_path, monkeypatch)
        cwd_env = Path.cwd() / ".env"
        cwd_env.write_text("FROM=cwd\n", encoding="utf-8")
        monkeypatch.setenv("COPANION_ENV_FILE", str(tmp_path / "nope.env"))
        from copanion.utils.config import _resolve_env_file
        _resolve_env_file.cache_clear()
        assert _resolve_env_file() == os.path.abspath(str(cwd_env))


# ─── get_settings warn-once ──────────────────────────────────────


class TestGetSettingsWarning:
    """``get_settings`` warns at most once per process and only when
    settings are clearly uninitialized. We capture the warning by
    adding a sink to loguru directly — pytest's ``caplog`` ignores
    loguru output by default."""

    @staticmethod
    def _attach_loguru_sink(messages: list) -> int:
        from loguru import logger as _loguru
        return _loguru.add(
            lambda msg: messages.append(msg.record["message"]),
            level="WARNING",
            format="{message}",
        )

    @staticmethod
    def _detach_loguru_sink(handler_id: int) -> None:
        from loguru import logger as _loguru
        _loguru.remove(handler_id)

    def test_warns_once_when_no_env_and_defaults_uninitialized(
        self, tmp_path, monkeypatch
    ):
        _isolate_search_path(tmp_path, monkeypatch)
        monkeypatch.delenv("API_TYPE", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        from copanion.utils import config as _cfg
        monkeypatch.setattr(_cfg, "_resolve_env_file", lambda: None)
        _cfg._warned_no_env_file = False

        msgs: list = []
        sink = self._attach_loguru_sink(msgs)
        try:
            _cfg.get_settings()
            _cfg.get_settings()  # second call — must NOT warn again
        finally:
            self._detach_loguru_sink(sink)

        warnings = [m for m in msgs if "No .env file found" in m]
        assert len(warnings) == 1, (
            f"expected exactly one warning; got {len(warnings)}: {warnings}"
        )
        assert _cfg._warned_no_env_file is True

    def test_no_warning_when_user_exports_api_key_via_shell(
        self, tmp_path, monkeypatch
    ):
        """Users who export OPENAI_API_KEY in their shell don't need a
        .env at all — they should not be warned."""
        _isolate_search_path(tmp_path, monkeypatch)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-shell-exported")
        from copanion.utils import config as _cfg
        monkeypatch.setattr(_cfg, "_resolve_env_file", lambda: None)
        _cfg._warned_no_env_file = False

        msgs: list = []
        sink = self._attach_loguru_sink(msgs)
        try:
            _cfg.get_settings()
        finally:
            self._detach_loguru_sink(sink)

        warnings = [m for m in msgs if "No .env file found" in m]
        assert warnings == []
        assert _cfg._warned_no_env_file is False


class TestSettingsReprRedaction:
    """``logger.debug(f"Settings: {settings}")`` must not write live
    credentials into the on-disk log."""

    SECRET_FIELDS = {
        "openai_api_key": "sk-or-v1-SUPERSECRET1234567890",
        "text2image_api_key": "t2i-SUPERSECRET",
        "image2text_api_key": "i2t-SUPERSECRET",
        "serper_api_key": "serper-SUPERSECRET",
        "s2_api_key": "s2-SUPERSECRET",
        "hf_token": "hf_SUPERSECRET1234567890",
        "feishu_app_secret": "feishu-SUPERSECRET",
        "feishu_verification_token": "verify-SUPERSECRET",
        "feishu_encrypt_key": "encrypt-SUPERSECRET",
        "teams_app_secret": "teams-SUPERSECRET",
    }

    def _settings(self, **extra):
        from copanion.utils.config import Settings
        return Settings(**{**self.SECRET_FIELDS, **extra})

    @pytest.mark.parametrize("render", [str, repr, lambda s: f"Settings: {s}"])
    def test_secrets_never_appear_in_rendered_settings(self, render):
        rendered = render(self._settings())
        leaked = [name for name, value in self.SECRET_FIELDS.items() if value in rendered]
        assert leaked == [], f"credentials leaked into rendered settings: {leaked}"
        assert "***redacted***" in rendered

    def test_non_secret_and_numeric_fields_are_preserved(self):
        # Numeric fields whose names contain a marker substring (``_token``)
        # must keep their values — masking is limited to string values.
        s = self._settings(
            openai_model="gpt-5.6-sol",
            llm_max_context_tokens=400000,
            llm_max_output_tokens=128000,
            deep_think_token_budget=1500,
        )
        rendered = str(s)
        assert "gpt-5.6-sol" in rendered
        assert "llm_max_context_tokens=400000" in rendered
        assert "llm_max_output_tokens=128000" in rendered
        assert "deep_think_token_budget=1500" in rendered

    def test_real_values_remain_accessible(self):
        """Redaction is display-only: callers still read the true secret."""
        s = self._settings()
        for name, value in self.SECRET_FIELDS.items():
            assert getattr(s, name) == value
        assert s.model_dump()["openai_api_key"] == self.SECRET_FIELDS["openai_api_key"]

    def test_empty_secret_is_not_labelled_redacted(self):
        from copanion.utils.config import Settings
        rendered = str(Settings(openai_api_key=""))
        assert "openai_api_key=''" in rendered
