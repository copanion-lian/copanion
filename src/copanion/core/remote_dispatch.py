"""Remote-dispatch command detection.

Several local validators (GPU quota, write-policy whitelist) need to
know whether a shell command actually executes on the local machine
or just *dispatches* work to a remote one. A locally launched
``ssh host 'python train.py'`` does not consume local GPU and does
not touch local disk (beyond stdin/stdout) — yet to the naive scanner
the body string mentions ``cuda``, ``torch``, ``> /path``, etc.
Treating it like an ordinary local command leads to false-positive
blocks against the local quota and local write whitelist.

This module is the single source of truth for that classification.
It is intentionally a *small lexical* helper, not a sandbox:

  - It inspects only the first verb of a single subcommand (callers
    that pipe / chain should pass each piece separately).
  - It strips leading ``KEY=value`` env-assignment prefixes and a
    leading ``sudo`` so common idioms (``HOST=foo ssh ...``,
    ``sudo -E rsync ...``) still match.
  - It is intentionally narrow: only well-known remote shell / copy
    launchers. Multi-mode tools (``docker``, ``podman``, ``kubectl``)
    are deliberately excluded because they have local sub-verbs
    (``docker run``) that DO consume local resources. Extend with a
    sub-verb rule when adding such tools.

Adding a new launcher
---------------------
Append its basename (lowercased) to ``_REMOTE_DISPATCH_VERBS``. Do
not add an entry that could also mean "run locally".
"""

from __future__ import annotations

import os
import re
import shlex
from typing import List


# Programs whose first non-env, non-sudo token unambiguously means
# "execute on another host". Matched by basename, case-insensitive.
#
# The set is intentionally split into two tiers:
#
#   * ``_PURE_REMOTE_VERBS`` — the body of the command runs entirely
#     on another host and CANNOT write to local disk. Safe to
#     short-circuit any local-write or local-GPU checks for the
#     whole subcommand.
#
#   * ``_FILE_TRANSFER_VERBS`` — file-copy / sync tools that route
#     work to another host but CAN, in their pull form, write to
#     local disk (``scp host:src /local/dst``). They do not use the
#     local GPU, so the GPU check can ignore them. The write-policy
#     check must still extract argv targets normally and filter out
#     ``host:path`` operands (handled in ``write_permission``).
#
# Together both sets define :func:`is_remote_dispatch_command`,
# which the GPU-quota check consults. The write check consults
# :func:`is_pure_remote_dispatch_command` instead — see callers.
_PURE_REMOTE_VERBS: frozenset = frozenset({
    "ssh", "slogin", "mosh",
})
_FILE_TRANSFER_VERBS: frozenset = frozenset({
    "scp", "sftp", "rsync",
})
_REMOTE_DISPATCH_VERBS: frozenset = _PURE_REMOTE_VERBS | _FILE_TRANSFER_VERBS


# A leading ``KEY=value`` token (``FOO=bar baz ssh host cmd``) is a
# bash env-assignment prefix; it must be stripped before inspecting
# the real verb. The pattern matches ``IDENT=`` strictly so positional
# args like ``foo=bar baz`` (which is just two args to the next verb)
# aren't accidentally consumed.
_ENV_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _strip_env_prefix(tokens: List[str]) -> List[str]:
    out = list(tokens)
    while out and _ENV_PREFIX_RE.match(out[0]):
        out.pop(0)
    return out


def _strip_sudo(tokens: List[str]) -> List[str]:
    if not tokens or tokens[0] != "sudo":
        return tokens
    out = tokens[1:]
    while out and out[0].startswith("-"):
        # ``-u user`` / ``--user user`` / ``-g group`` consume an arg.
        if out[0] in ("-u", "--user", "-g", "--group", "-p", "--prompt"):
            out = out[2:] if len(out) >= 2 else []
        else:
            out = out[1:]
    return out


def _safe_tokenize(command: str) -> List[str]:
    try:
        return shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        # Unbalanced quote — fall back so the caller can still inspect
        # the surface form.
        return command.split()


def is_remote_dispatch_command(command: str) -> bool:
    """Return ``True`` when the first verb in ``command`` is a known
    remote-execution launcher (``ssh``, ``scp``, ``rsync``, …).

    Strips leading env-assignments and ``sudo`` prefixes before
    inspecting the verb. Returns ``False`` for empty / whitespace
    input.

    Notes
    -----
    - Only inspects the FIRST subcommand worth of tokens. Callers
      that split on ``&&``/``||``/``;``/``|`` should pass each piece
      separately.
    - ``cat foo | ssh host cmd`` (pipe into a dispatcher) looks like
      two subcommands; only the ``ssh host cmd`` piece is classified
      as remote.
    - Conservative: when in doubt, returns ``False`` so the caller's
      local safety checks still run.
    """
    return _first_verb(command) in _REMOTE_DISPATCH_VERBS


def is_pure_remote_dispatch_command(command: str) -> bool:
    """Return ``True`` only when the first verb is a pure remote
    shell (``ssh``, ``slogin``, ``mosh``) whose entire body executes
    on another host with no chance of touching local disk.

    Used by the write-policy check to decide whether a subcommand
    can be safely skipped wholesale. File-transfer launchers
    (``scp``, ``rsync``, ``sftp``) are deliberately NOT pure: they
    can write locally in their pull form (``scp host:src /local``),
    so the caller must still inspect their argv. The GPU-quota
    check uses :func:`is_remote_dispatch_command` instead because
    file copies never use a local GPU regardless of direction.
    """
    return _first_verb(command) in _PURE_REMOTE_VERBS


def _first_verb(command: str) -> str:
    """Return the basename, lowercased, of the first real verb in
    ``command`` after stripping env-prefix and sudo. Empty string
    when the command is blank or unparseable.
    """
    if not command or not command.strip():
        return ""
    tokens = _safe_tokenize(command.strip())
    tokens = _strip_env_prefix(tokens)
    tokens = _strip_sudo(tokens)
    if not tokens:
        return ""
    return os.path.basename(tokens[0]).lower()


__all__ = [
    "is_remote_dispatch_command",
    "is_pure_remote_dispatch_command",
]
