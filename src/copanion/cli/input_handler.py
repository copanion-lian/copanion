"""Input handling via ``prompt_toolkit``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.application.current import get_app
from prompt_toolkit.history import FileHistory
from prompt_toolkit.formatted_text import ANSI, HTML, to_formatted_text
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.containers import FloatContainer
from prompt_toolkit.layout.controls import UIContent
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu, CompletionsMenuControl
from prompt_toolkit.styles import Style


COMMAND_MENU_STYLE = Style.from_dict({
    "completion-menu": "bg:default #c5cdd7",
    "completion-menu.completion": "bg:default #c5cdd7",
    "completion-menu.meta.completion": "bg:default #929ca8",
    "completion-menu.completion.current": "bg:default ansigreen bold",
    "scrollbar.background": "bg:default",
    "scrollbar.button": "bg:default #929ca8",
    "scrollbar.arrow": "bg:default #929ca8",
})


class LeftAlignedCompletionsMenuControl(CompletionsMenuControl):
    """Keep the standard completion behavior without leading row padding."""

    def create_content(self, width: int, height: int) -> UIContent:
        content = super().create_content(width, height)
        state = get_app().current_buffer.complete_state
        selected = state.complete_index if state else None

        def get_line(index):
            fragments = list(content.get_line(index))
            if fragments and fragments[0][1].startswith(" "):
                style, text, *extra = fragments[0]
                fragments[0] = (style, text[1:], *extra)
            if index == selected:
                fragments = [("class:completion-menu.completion.current", text, *extra)
                             for _, text, *extra in fragments]
            return fragments

        return UIContent(
            get_line=get_line,
            line_count=content.line_count,
            cursor_position=content.cursor_position,
        )


def _preserve_shift_enter_sequences() -> None:
    """Keep terminal Shift+Enter distinct from plain Enter when possible.

    Prompt-toolkit 3.0.52 recognizes the common xterm modified-key sequence
    for Shift+Enter (``ESC [ 27 ; 2 ; 13 ~``), but maps it to ``ControlM``.
    ``ControlM`` is also plain Enter, so the modifier is lost before our key
    bindings can see it.  Remapping known Shift+Enter encodings to
    ``ControlJ`` lets the existing newline binding handle them distinctly.

    Some terminals still send a bare carriage return for Shift+Enter.  No
    terminal application can distinguish that from normal Enter; users still
    have Esc/Alt+Enter and Ctrl+J as reliable fallbacks in those terminals.
    """
    try:
        from prompt_toolkit.input import ansi_escape_sequences
        from prompt_toolkit.input import vt100_parser
    except Exception:
        return

    for seq in (
        "\x1b[27;2;13~",  # xterm modifyOtherKeys: Shift+Enter
        "\x1b[13;2u",     # kitty/CSI-u style: Shift+Enter
    ):
        ansi_escape_sequences.ANSI_SEQUENCES[seq] = Keys.ControlJ

    cache = getattr(vt100_parser, "_IS_PREFIX_OF_LONGER_MATCH_CACHE", None)
    if hasattr(cache, "clear"):
        cache.clear()


def _ensure_history_dir(path: str) -> str:
    """Create parent directories for the history file if needed."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def _is_command_completion_position(line_before_cursor: str) -> bool:
    """Return True when `/` should open slash-command completions."""
    return not line_before_cursor.strip()


def _is_command_completion_prefix(line_before_cursor: str) -> bool:
    """Return True when the current token is a leading slash command."""
    token = line_before_cursor.lstrip()
    return bool(token.startswith("/") and not any(ch.isspace() for ch in token))


class InputHandler:
    """Wraps ``prompt_toolkit.PromptSession`` with history, keybindings, and
    multi-line support."""

    def __init__(
        self,
        history_file: str = "~/.copanion/history",
        multiline: bool = False,
        completer=None,
        completes_argument: Callable[[str], bool] | None = None,
    ):
        _preserve_shift_enter_sequences()
        history_path = _ensure_history_dir(os.path.expanduser(history_file))
        self.status_provider: Callable[[], str] | None = None
        # Text the next prompt starts with, once.
        self.draft = ""
        self._multiline = multiline
        self._completes_argument = completes_argument or (lambda line: False)
        self._kb = self._build_key_bindings()
        self._prompt_session: PromptSession = PromptSession(
            history=FileHistory(history_path),
            auto_suggest=None,
            completer=completer,
            complete_while_typing=True,
            multiline=True,
            key_bindings=self._kb,
            enable_history_search=True,
            prompt_continuation="  ",
            style=COMMAND_MENU_STYLE,
        )
        # Keep the command/description list compact, with more entries reachable
        # using the existing arrow-key navigation.
        for window in self._prompt_session.layout.find_all_windows():
            if isinstance(window.content, CompletionsMenuControl):
                window.height = Dimension(min=1, max=8)
                window.content = LeftAlignedCompletionsMenuControl()
        # Anchor to the input area's left edge instead of the moving cursor.
        for container in self._prompt_session.layout.walk():
            if isinstance(container, FloatContainer):
                for floating in container.floats:
                    if isinstance(floating.content, CompletionsMenu):
                        floating.xcursor = False
                        floating.left = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def read_input(self, prompt_text: str = "› ") -> str:
        """Read a line (or multi-line block) from the user.

        Raises ``EOFError`` on Ctrl-D.
        """
        def message():
            status = self.status_provider() if self.status_provider else ""
            return to_formatted_text(ANSI(status)) + to_formatted_text(HTML(prompt_text))

        draft, self.draft = self.draft, ""
        return await self._prompt_session.prompt_async(
            message, multiline=True, refresh_interval=0.1, default=draft,
        )

    def toggle_multiline(self) -> bool:
        self._multiline = not self._multiline
        return self._multiline

    @property
    def multiline(self) -> bool:
        return self._multiline

    # ------------------------------------------------------------------
    # Key bindings
    # ------------------------------------------------------------------

    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("c-l")
        def _clear_screen(event):
            """Ctrl-L clears the screen."""
            event.app.renderer.clear()

        @kb.add("/")
        def _handle_slash(event):
            """Open command completion immediately for leading slash commands."""
            buf = event.current_buffer
            should_complete = _is_command_completion_position(
                buf.document.current_line_before_cursor
            )
            buf.insert_text("/")
            if should_complete:
                buf.start_completion(select_first=False)

        @kb.add(Keys.Any)
        def _handle_any_text(event):
            """Refresh slash-command completion as the user types a prefix."""
            text = event.data
            if not text:
                return
            buf = event.current_buffer
            buf.insert_text(text)
            line = buf.document.current_line_before_cursor
            if _is_command_completion_prefix(line) or self._completes_argument(line):
                buf.start_completion(select_first=False)

        def _newline(event) -> None:
            event.current_buffer.insert_text("\n")

        def _submit(event) -> None:
            event.current_buffer.validate_and_handle()

        def _enter(event) -> None:
            if self._multiline:
                _newline(event)
            else:
                _submit(event)

        def _alternate_enter(event) -> None:
            if self._multiline:
                _submit(event)
            else:
                _newline(event)

        @kb.add("enter")
        @kb.add("c-m")
        def _handle_enter(event):
            """Enter submits normally; in /multiline mode it inserts a newline."""
            _enter(event)

        @kb.add("c-j")
        def _handle_linefeed(event):
            """Ctrl-J, and terminals that send Shift+Enter as LF, insert a newline."""
            _newline(event)

        @kb.add("escape", "enter")
        @kb.add("escape", "c-m")
        def _handle_alt_enter(event):
            """Alt/Esc+Enter is the fallback newline key, or submit in multiline mode."""
            _alternate_enter(event)

        @kb.add("escape", "[", "1", "3", ";", "2", "u")
        @kb.add("escape", "[", "2", "7", ";", "2", ";", "1", "3", "~")
        def _handle_shift_enter_sequences(event):
            """Common modified-key encodings for Shift+Enter."""
            _newline(event)

        return kb
