"""Read-only session discovery and an interactive resume picker."""

from __future__ import annotations

import json
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from copanion.cli.chat import _chat_arg_parser, start_chat
from copanion.core.session_runtime import sanitize_session_id


@dataclass(frozen=True)
class ResumeSession:
    session_id: str
    title: str
    updated_at: float
    has_snapshot: bool

    @property
    def updated_label(self) -> str:
        return datetime.fromtimestamp(self.updated_at).strftime("%Y-%m-%d %H:%M")


def _read_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _display_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(
        c if not unicodedata.category(c).startswith("C") else " " for c in value
    ).split())[:160]


def discover_sessions(base: str | Path) -> list[ResumeSession]:
    """List sessions without creating directories or updating activity timestamps."""
    sessions = Path(base).expanduser() / "sessions"
    if not sessions.is_dir():
        return []
    result = []
    for root in sessions.iterdir():
        if (not root.is_dir() or root.is_symlink()
                or sanitize_session_id(root.name) != root.name):
            continue
        status = _read_object(root / "status.json")
        snapshot = {}
        snapshot_path = None
        for name in ("context.json", "context.previous.json"):
            candidate = _read_object(root / name)
            context = candidate.get("context")
            if (candidate.get("schema_version") == 1
                    and candidate.get("session_id") == root.name
                    and isinstance(context, dict)
                    and isinstance(context.get("conversation_history"), list)
                    and isinstance(context.get("interaction_history"), list)):
                snapshot = candidate
                snapshot_path = root / name
                break
        context = snapshot.get("context", {})
        title = ""
        for message in context.get("interaction_history", []):
            if isinstance(message, dict) and message.get("role") == "user":
                title = _display_text(message.get("content"))
                if title:
                    break
        workspaces = status.get("task_workspaces", {})
        if not title and isinstance(workspaces, dict):
            for workspace in workspaces.values():
                if isinstance(workspace, dict):
                    title = _display_text(workspace.get("title"))
                    if title:
                        break
        # Exclude unused session skeletons from the picker.
        if not snapshot and not workspaces:
            continue
        updated = 0.0
        for value in (snapshot.get("saved_at"), status.get("last_run_datetime")):
            try:
                stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                updated = max(updated, stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp())
            except (ValueError, OverflowError, OSError):
                pass
        if not updated:
            try:
                updated = (snapshot_path or root / "status.json").stat().st_mtime
            except OSError:
                continue
        result.append(ResumeSession(root.name, title or root.name, updated, bool(snapshot)))
    return sorted(result, key=lambda row: (row.updated_at, row.session_id), reverse=True)


def create_session_picker(sessions: list[ResumeSession], *, input=None, output=None):
    """Build a searchable picker; accepting a row only returns its session ID."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style
    from prompt_toolkit.utils import get_cwidth
    from prompt_toolkit.widgets import TextArea

    search = TextArea(height=1, prompt="Search: ", multiline=False)
    selected = 0
    bindings = KeyBindings()

    def filtered():
        words = search.text.casefold().split()
        return [s for s in sessions if all(
            word in f"{s.session_id} {s.title}".casefold() for word in words
        )]

    def reset_selection(_):
        nonlocal selected
        selected = 0

    search.buffer.on_text_changed += reset_selection

    @bindings.add("up")
    def up(event):
        nonlocal selected
        selected = max(0, selected - 1)

    @bindings.add("down")
    def down(event):
        nonlocal selected
        selected = min(max(0, len(filtered()) - 1), selected + 1)

    @bindings.add("enter")
    def accept(event):
        rows = filtered()
        if rows:
            event.app.exit(result=rows[selected].session_id)

    @bindings.add("escape")
    @bindings.add("c-c")
    @bindings.add("c-d")
    def cancel(event):
        event.app.exit(result=None)

    def render_rows():
        rows = filtered()
        if not rows:
            return [("class:dim", "No matching sessions.")]
        # Scroll the visible slice with selection; leave space for the search/footer.
        height = max(1, app.output.get_size().rows - 7)
        start = max(0, selected - height + 1)
        tokens = []
        for index, row in enumerate(rows[start:start + height], start):
            style = "class:selected" if index == selected else ""
            available = max(1, app.output.get_size().columns - 22)
            title = row.title
            if get_cwidth(title) > available:
                while title and get_cwidth(title) > available - 1:
                    title = title[:-1]
                title += "…"
            tokens.append((style, f"{'›' if index == selected else ' '} {row.updated_label}  "
                                 f"{title}\n"))
        return tokens

    def selected_details():
        rows = filtered()
        if not rows:
            return ""
        row = rows[selected]
        mode = "saved context" if row.has_snapshot else "legacy: task logs only"
        return f"Session: {row.session_id}\n{mode}"

    app = Application(
        layout=Layout(HSplit([
            Window(FormattedTextControl("Resume a Copanion session"), height=1),
            search,
            Window(FormattedTextControl(render_rows), wrap_lines=False),
            Window(FormattedTextControl(selected_details), height=2),
            Window(FormattedTextControl(
                "↑/↓ select · type to search · Enter resume · Esc cancel\n"
                "Restores context; waits for your next instruction."
            ), height=2),
        ]), focused_element=search),
        key_bindings=bindings,
        style=Style.from_dict({"selected": "ansigreen bold", "dim": "ansibrightblack"}),
        full_screen=True,
        input=input,
        output=output,
    )
    return app


def start_resume(argv: list[str] | None = None) -> None:
    parser = _chat_arg_parser("copanion resume", resume=True)
    parser.description = "Restore a session's context and wait for your next instruction."
    parser.add_argument("session_id", nargs="?", help="Existing session ID; omit to open the picker")
    parser.add_argument("--last", action="store_true", help="Resume the most recently updated session")
    args = parser.parse_args(argv or [])
    if args.session_id and args.last:
        parser.error("SESSION_ID and --last cannot be combined")
    if args.file_base_path:
        base = str(Path(args.file_base_path).expanduser().resolve())
        args.file_base_path = base
    else:
        from copanion.utils.config import get_settings

        base = get_settings().file_base_path
    if args.session_id:
        root = Path(base) / "sessions" / args.session_id
        if (sanitize_session_id(args.session_id) != args.session_id
                or not root.is_dir() or root.is_symlink()):
            parser.error("Session not found in FILE_BASE_PATH; use copanion resume to select one")
    else:
        sessions = discover_sessions(base)
        if not sessions:
            print("No saved sessions found. Start one with copanion chat.")
            return
        if args.last:
            args.session_id = sessions[0].session_id
        else:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                for session in sessions:
                    print(f"{session.session_id}\t{session.updated_label}\t{session.title}")
                parser.error("Interactive picker requires a terminal; specify SESSION_ID or --last")
            try:
                args.session_id = create_session_picker(sessions).run()
            except (KeyboardInterrupt, EOFError):
                return
            if args.session_id is None:
                return
    args.prompt = []
    args.new_session = False
    del args.last
    start_chat(args=args)
