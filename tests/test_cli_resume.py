"""Offline command routing, session isolation, and terminal picker checks."""

import json
from unittest.mock import Mock

import pytest

from copanion.cli import resume
from copanion.core.context import Context, MessageRole
from copanion.core.context_store import ContextSnapshotStore


def save_session(base, session_id, title, saved_at="2026-10-12T10:00:00+00:00"):
    context = Context()
    context.add_message(MessageRole.USER, title)
    store = ContextSnapshotStore(base, session_id)
    store.save(context)
    envelope = json.loads(store.path.read_text())
    envelope["saved_at"] = saved_at
    store.path.write_text(json.dumps(envelope))
    return store


def test_discovery_is_read_only_sorted_and_uses_backup(tmp_path):
    older = save_session(tmp_path, "older", "old question", "2026-10-11T10:00:00Z")
    newer = save_session(tmp_path, "newer", "new question")
    newer.backup.write_bytes(newer.path.read_bytes())
    newer.path.write_text("broken")
    empty = tmp_path / "sessions" / "empty"
    empty.mkdir()
    (empty / "status.json").write_text("{}")
    legacy = tmp_path / "sessions" / "legacy"
    legacy.mkdir()
    (legacy / "status.json").write_text(json.dumps({
        "last_run_datetime": "2026-10-10T10:00:00Z",
        "task_workspaces": {"T1": {"title": "older research task"}},
    }))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    rows = resume.discover_sessions(tmp_path)
    assert [(r.session_id, r.title, r.has_snapshot) for r in rows] == [
        ("newer", "new question", True),
        ("older", "old question", True),
        ("legacy", "older research task", False),
    ]
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.json")} == before


def test_foreign_snapshots_and_symlinks_are_not_listed(tmp_path):
    store = save_session(tmp_path, "A", "private")
    other = tmp_path / "sessions" / "B"
    other.mkdir()
    (other / "context.json").write_bytes(store.path.read_bytes())
    (tmp_path / "sessions" / "link").symlink_to(store.root, target_is_directory=True)
    assert [r.session_id for r in resume.discover_sessions(tmp_path)] == ["A"]


@pytest.mark.parametrize("mode", ["direct", "last", "picker"])
def test_resume_delegates_same_session_without_starting_a_task(tmp_path, monkeypatch, mode):
    save_session(tmp_path, "A", "previous question")
    chat = Mock()
    monkeypatch.setattr(resume, "start_chat", chat)
    monkeypatch.setattr(resume.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(resume.sys.stdout, "isatty", lambda: True)
    picker = Mock()
    picker.run.return_value = "A"
    monkeypatch.setattr(resume, "create_session_picker", lambda rows: picker)
    argv = ["--file-base-path", str(tmp_path), "--model", "test-model", "--no-mcp"]
    if mode == "direct":
        argv.insert(0, "A")
    elif mode == "last":
        argv.append("--last")
    resume.start_resume(argv)
    args = chat.call_args.kwargs["args"]
    assert args.session_id == "A"
    assert args.prompt == []
    assert not args.new_session
    assert args.file_base_path == str(tmp_path)
    assert args.model == "test-model"
    assert args.no_mcp
    assert picker.run.call_count == (1 if mode == "picker" else 0)


def test_picker_cancellation_does_not_bootstrap(tmp_path, monkeypatch):
    save_session(tmp_path, "A", "question")
    chat = Mock()
    monkeypatch.setattr(resume, "start_chat", chat)
    monkeypatch.setattr(resume.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(resume.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(resume, "create_session_picker", lambda rows: Mock(run=lambda: None))
    resume.start_resume(["--file-base-path", str(tmp_path)])
    chat.assert_not_called()


@pytest.mark.parametrize("session_id", ["missing", "../outside", ".", "/tmp"])
def test_invalid_id_never_creates_or_launches_session(tmp_path, monkeypatch, session_id):
    chat = Mock()
    monkeypatch.setattr(resume, "start_chat", chat)
    with pytest.raises(SystemExit) as exc:
        resume.start_resume([session_id, "--file-base-path", str(tmp_path)])
    assert exc.value.code == 2
    assert not (tmp_path / "sessions").exists()
    chat.assert_not_called()


def test_nonterminal_lists_sessions_and_requires_explicit_selection(tmp_path, monkeypatch, capsys):
    save_session(tmp_path, "A", "question")
    monkeypatch.setattr(resume.sys.stdin, "isatty", lambda: False)
    chat = Mock()
    monkeypatch.setattr(resume, "start_chat", chat)
    with pytest.raises(SystemExit):
        resume.start_resume(["--file-base-path", str(tmp_path)])
    assert "A" in capsys.readouterr().out
    chat.assert_not_called()


def test_empty_sessions_exit_without_chat(tmp_path, monkeypatch, capsys):
    chat = Mock()
    monkeypatch.setattr(resume, "start_chat", chat)
    resume.start_resume(["--file-base-path", str(tmp_path), "--last"])
    assert "No saved sessions" in capsys.readouterr().out
    chat.assert_not_called()


@pytest.mark.parametrize("keys, expected", [
    ("\x1b[B\r", "B"),
    ("second\r", "B"),
    ("absent\r\x03", None),
    ("\x1b", None),
])
def test_picker_keyboard_navigation_search_and_cancel(keys, expected):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    rows = [
        resume.ResumeSession("A", "first question", 1, True),
        resume.ResumeSession("B", "second question", 2, True),
    ]
    with create_pipe_input() as pipe:
        app = resume.create_session_picker(rows, input=pipe, output=DummyOutput())
        pipe.send_text(keys)
        assert app.run() == expected


def test_entry_routes_resume(monkeypatch):
    from copanion.cli import entry

    handler = Mock()
    monkeypatch.setattr(resume, "start_resume", handler)
    monkeypatch.setattr(entry.sys, "argv", ["copanion", "resume", "A", "--plain"])
    entry.main()
    handler.assert_called_once_with(["A", "--plain"])
