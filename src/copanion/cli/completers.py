"""Tab completers for slash commands and @path file references."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Iterable

from prompt_toolkit.completion import Completer, Completion, merge_completers
from prompt_toolkit.document import Document

if TYPE_CHECKING:
    from copanion.cli.commands import SlashCommandRegistry


class SlashCompleter(Completer):
    """Complete ``/`` commands from the registry, and the arguments some take."""

    def __init__(
        self,
        registry: "SlashCommandRegistry",
        context: Callable[[], dict[str, Any]] | None = None,
    ):
        self._registry = registry
        self._context = context

    async def get_completions_async(
        self, document: Document, complete_event
    ) -> AsyncIterator[Completion]:
        line = document.text_before_cursor.lstrip()
        if self._context is None or not self._registry.completes_argument(line):
            for completion in self.get_completions(document, complete_event):
                yield completion
            return
        # Awaited, not run in ``get_completions``: the choices may come from
        # the model endpoint, and typing must go on meanwhile.
        typed = line.partition(" ")[2].lstrip()
        choices = await self._registry.argument_choices(line, self._context())
        matches = [choice for choice in choices if typed.lower() in choice[0].lower()]
        matches.sort(key=lambda choice: not choice[0].lower().startswith(typed.lower()))
        for value, note in matches:
            yield Completion(value, start_position=-len(typed), display_meta=note)

    def get_completions(self, document: Document, complete_event) -> Iterable[Completion]:
        text = document.text_before_cursor.lstrip()
        if not text.startswith("/"):
            return
        word = text[1:]  # strip leading /
        for name in self._registry.command_names():
            if name.startswith(word):
                yield Completion(
                    "/" + name,
                    start_position=-len(text),
                    display_meta=self._registry.get_description(name),
                )


class AtPathCompleter(Completer):
    """Complete ``@path`` file/directory references."""

    def get_completions(self, document: Document, complete_event) -> Iterable[Completion]:
        text = document.text_before_cursor
        # Find the last @path token being typed
        at_idx = text.rfind("@")
        if at_idx < 0:
            return
        # Must be preceded by whitespace or start of line
        if at_idx > 0 and not text[at_idx - 1].isspace():
            return

        partial = text[at_idx + 1:]  # path fragment after @
        if not partial:
            return

        expanded = os.path.expanduser(partial)
        parent = Path(expanded).parent
        prefix = Path(expanded).name

        if not parent.is_dir():
            return

        try:
            for entry in sorted(parent.iterdir()):
                if entry.name.startswith("."):
                    continue  # skip hidden files
                if entry.name.lower().startswith(prefix.lower()):
                    suffix = "/" if entry.is_dir() else ""
                    full = str(entry) + suffix
                    display = entry.name + suffix
                    yield Completion(
                        "@" + full,
                        start_position=-(len(partial) + 1),  # +1 for the @
                        display=display,
                    )
        except PermissionError:
            return


def build_completer(
    registry: "SlashCommandRegistry",
    context: Callable[[], dict[str, Any]] | None = None,
) -> Completer:
    """Build a merged completer for slash commands and @path references."""
    return merge_completers([SlashCompleter(registry, context), AtPathCompleter()])
