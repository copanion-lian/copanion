"""Unified write-permission policy for file and shell tools.

Copanion is a long-lived AI companion. We can't trust an LLM to refuse
prompt-injected "delete /etc/passwd" requests, but we *can* fence the
mutating tools (``write_file``, ``delete_file``, ``execute_command``,
``start_background_command``) with a single policy that's identical for
both surfaces. Before this module existed, ``write_file`` enforced one
rule and ``execute_command`` enforced none — the agent learned to
launder its writes through ``cat <<EOF > /path``.

This module is the **single source of truth** for whether a write is
allowed. Both file tools and shell tools call into it.

Policy levels
-------------

  * ``restricted`` — the strictest. Writes are allowed ONLY under
    ``FILE_BASE_PATH``. Workspace writes outside the data dir are
    refused. Package installers (``pip``, ``conda``, ``npm``, …) are
    still permitted because they install into well-known system
    locations (site-packages, the active env, ``~/.local``, …) — none
    of which the agent path-controls. Use for shared servers and CI.

  * ``whitelist`` (default) — adds the resolved task workspace and any
    paths the agent has been granted via :func:`grant_write_access` to
    the writable set. Captures the realistic case where the user said
    "write the report to ``/proj/X`` and patch the script at
    ``/proj/Y/build.sh``" — Y isn't the workspace but the user
    sanctioned it.

  * ``full`` — no restrictions. The agent can write anywhere the OS
    user can. Opt-in only; for power users running copanion on a
    personal machine.

Honest limits
-------------

This is a **guard rail**, not a sandbox.

We can detect direct shell writes (``>``, ``>>``, ``tee``, ``cp``,
``mv``, ``rm``, ``mkdir``, ``touch``, ``chmod``, ``chown``, ``ln``,
``sed -i``, ``dd of=``, …) and common literal interpreter writes such
as ``python -c "open('/path', 'w')..."``. Dynamic program behavior is
still not a sandbox; commands can hide paths behind variables,
obfuscation, downloads, or subprocesses. Examples we still do NOT
fully inspect:

  * ``eval $(curl …)``
  * ``base64 -d <<<… | sh``
  * Process substitution like ``cmd > >(tee /etc/x)``

For real confinement, run copanion under a restricted Linux user, in a
container, or behind ``BYPASS_APPROVALS=false`` so each command needs
explicit human sign-off. We document this in ``.env.example`` so the
operator isn't misled.

Public API
----------

  * :class:`WritePolicy` — frozen-ish container of policy state.
  * :func:`is_path_writable` — checks a single path against the policy.
  * :func:`evaluate_command` — checks a shell command, returning the
    list of denied write targets (empty list = allowed).
  * :func:`is_package_install_command` — exposed for tests / debug.
  * :func:`extract_write_targets` — exposed for tests / debug.
"""

from __future__ import annotations

import ntpath
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Set, Tuple


# ── Levels ─────────────────────────────────────────────────────────────


LEVEL_RESTRICTED = "restricted"
LEVEL_WHITELIST = "whitelist"
LEVEL_FULL = "full"
ALL_LEVELS = (LEVEL_RESTRICTED, LEVEL_WHITELIST, LEVEL_FULL)
DEFAULT_LEVEL = LEVEL_WHITELIST


def normalize_level(raw: Optional[str]) -> str:
    """Coerce a settings value to a known level. Unknown → default."""
    if not raw:
        return DEFAULT_LEVEL
    val = raw.strip().lower()
    if val in ALL_LEVELS:
        return val
    return DEFAULT_LEVEL


# ── Policy state ───────────────────────────────────────────────────────


@dataclass
class WritePolicy:
    """Snapshot of the writable-roots policy for one task.

    Construct one per :class:`Agent` task (the ``extra_whitelist`` set
    is mutated in-place by :func:`grant_write_access` over the course of
    the task; reset between tasks).
    """

    level: str = DEFAULT_LEVEL
    file_base_path: Optional[str] = None
    workspace: Optional[str] = None
    extra_whitelist: Set[str] = field(default_factory=set)

    def writable_roots(self) -> List[str]:
        """The list of absolute roots the agent may write under, given
        the current level. ``full`` returns ``["/"]`` as a sentinel
        meaning "any path"; callers should special-case it via
        :func:`is_path_writable`.
        """
        if self.level == LEVEL_FULL:
            return ["/"]
        roots: List[str] = []
        if self.file_base_path:
            roots.append(_canonical(self.file_base_path))
        if self.level == LEVEL_WHITELIST:
            if self.workspace:
                roots.append(_canonical(self.workspace))
            for p in self.extra_whitelist:
                if p:
                    roots.append(_canonical(p))
        # Dedup while preserving order.
        seen: Set[str] = set()
        deduped: List[str] = []
        for r in roots:
            if r not in seen:
                seen.add(r)
                deduped.append(r)
        return deduped

    def grant(self, paths: Iterable[str]) -> List[str]:
        """Add absolute paths to ``extra_whitelist``. Returns the list
        of (canonicalised) paths actually added."""
        added: List[str] = []
        for raw in paths:
            if not raw:
                continue
            canon = _canonical(raw)
            if canon not in self.extra_whitelist:
                self.extra_whitelist.add(canon)
                added.append(canon)
        return added


# ── Path predicates ────────────────────────────────────────────────────


def is_path_writable(policy: WritePolicy, path: str) -> Tuple[bool, str]:
    """Return ``(allowed, reason)`` for one path.

    ``reason`` is empty when allowed, and a human-readable explanation
    when denied (suitable for surfacing in a tool error message).
    """
    if not path:
        return False, "empty path"
    if policy.level == LEVEL_FULL:
        return True, ""
    target = _canonical(path)
    session_workspaces_root = (
        _canonical(os.path.join(policy.file_base_path, "sessions"))
        if policy.file_base_path
        else ""
    )
    if session_workspaces_root and policy.workspace:
        is_session_workspace_path = (
            f"{os.sep}workspaces{os.sep}" in target
            and _is_under(target, session_workspaces_root)
        )
        if is_session_workspace_path:
            workspace = _canonical(policy.workspace)
            extra_roots = {_canonical(p) for p in policy.extra_whitelist if p}
            if not _is_under(target, workspace) and not any(
                _is_under(target, extra) for extra in extra_roots
            ):
                return False, (
                    f"write to {target!r} is denied because it escapes the "
                    f"active task workspace {workspace!r}. Session task "
                    "workspaces are isolated; use the active workspace, a "
                    "subagent workspace nested below it, or request an "
                    "explicit grant for the external path."
                )
    for root in policy.writable_roots():
        if _is_under(target, root):
            return True, ""
    roots = policy.writable_roots()
    roots_repr = ", ".join(roots) if roots else "(none)"
    return False, (
        f"write to {target!r} is denied under WRITE_PERMISSION_LEVEL="
        f"{policy.level!r}. Writable roots: {roots_repr}. "
        f"To grant access for THIS run, the user can sanction the path "
        f"via the `grant_write_access` tool (only effective in "
        f"`whitelist` and `full` modes)."
    )


def _canonical(path: str) -> str:
    """Absolute, ``~``-expanded, ``..``-collapsed path. Does NOT resolve
    symlinks (we want lexical containment for the rule, not filesystem
    identity — symlink trickery isn't in scope for the guard rail)."""
    p = os.path.expanduser(path)
    if _looks_like_windows_path(p):
        # Windows-style absolute path (drive letter or UNC). Canonicalise
        # lexically with Windows semantics (collapse ``..``, normalise
        # separators) so containment works for backslash paths regardless
        # of the host OS (``os.path`` on POSIX treats ``\`` as a normal
        # character). ``ntpath`` is importable and correct on every OS.
        return ntpath.normpath(p)
    return os.path.abspath(p)


_WINDOWS_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def _looks_like_windows_path(path: str) -> bool:
    """True for Windows-style absolute paths (``C:\\...`` or UNC ``\\\\...``)."""
    return bool(_WINDOWS_ABS_RE.match(path))


def _is_under(child: str, parent: str) -> bool:
    """Lexical ``child is under parent``. Both must be absolute and
    canonicalised. Handles the trailing-slash edge case so
    ``/foo`` is under ``/foo`` and ``/foobar`` is NOT under ``/foo``.
    """
    if parent == "/":
        return True
    if _looks_like_windows_path(child) and _looks_like_windows_path(parent):
        # Windows semantics: case-insensitive, backslash-separated.
        child_norm = ntpath.normcase(ntpath.normpath(child))
        parent_norm = ntpath.normcase(ntpath.normpath(parent))
        if child_norm == parent_norm:
            return True
        try:
            return ntpath.commonpath([child_norm, parent_norm]) == parent_norm
        except ValueError:
            # Different drives are never nested.
            return False
    child_norm = os.path.normcase(os.path.normpath(child))
    parent_norm = os.path.normcase(os.path.normpath(parent))
    if child_norm == parent_norm:
        return True
    try:
        return os.path.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:
        # Different drives on Windows are never nested.
        return False


# ── Package-installer detection ────────────────────────────────────────

# A command whose FIRST verb chain matches one of these patterns is
# allowed regardless of the workspace policy. Rationale: package
# installers write into well-known dirs (site-packages, the active
# conda env, ``~/.local``, the system package manager DB) that the
# agent does not path-control. Locking these out would break
# legitimate ``pip install`` / ``conda create`` / ``npm install`` work
# and force the agent to fight the framework.
#
# Each entry is a tuple ``(executable, required_subcommands)`` — the
# command's first executable token must match ``executable`` (as a
# basename, after stripping interpreter prefixes like ``python -m``)
# and the next non-flag token must be in ``required_subcommands`` (or
# ``None`` to skip the subcommand check).
_INSTALLER_RULES: Tuple[Tuple[str, Optional[Tuple[str, ...]]], ...] = (
    # Python ecosystem
    ("pip", ("install", "uninstall", "download", "wheel", "config")),
    ("pip3", ("install", "uninstall", "download", "wheel", "config")),
    ("uv", ("pip", "add", "remove", "sync", "lock", "tool", "install", "venv")),
    ("uvx", None),
    ("pipx", ("install", "inject", "upgrade", "reinstall", "ensurepath")),
    ("poetry", ("install", "add", "update", "remove", "lock", "sync")),
    ("conda", ("install", "create", "update", "env", "remove", "config", "init")),
    ("mamba", ("install", "create", "update", "env", "remove")),
    ("micromamba", ("install", "create", "update", "remove")),
    # JavaScript / Node ecosystem
    ("npm", ("install", "i", "add", "ci", "update", "uninstall", "remove", "rm")),
    ("yarn", ("add", "install", "remove", "upgrade")),
    ("pnpm", ("add", "install", "i", "update", "remove", "rm")),
    ("bun", ("add", "install", "remove")),
    ("npx", None),
    # Other languages
    ("cargo", ("install", "uninstall", "add", "remove", "update")),
    ("go", ("install", "get", "mod")),
    ("gem", ("install", "uninstall", "update")),
    ("composer", ("install", "require", "update", "remove")),
    # System package managers (need sudo, but we don't filter on that)
    ("apt", ("install", "update", "upgrade", "remove", "purge")),
    ("apt-get", ("install", "update", "upgrade", "remove", "purge")),
    ("dnf", ("install", "update", "remove", "upgrade")),
    ("yum", ("install", "update", "remove", "upgrade")),
    ("brew", ("install", "uninstall", "upgrade", "update", "tap", "cask")),
    ("snap", ("install", "remove", "refresh")),
    # Tools
    ("playwright", ("install", "install-deps")),
    ("rustup", ("install", "update", "toolchain", "component")),
    ("nvm", ("install", "use", "uninstall")),
)


def is_package_install_command(command: str) -> bool:
    """True iff the FIRST subcommand of ``command`` is a recognised
    package-install verb chain.

    Strips a leading ``cd <path> && `` (very common idiom in
    skill-emitted commands) and a leading ``sudo`` before matching, so
    ``cd /tmp && sudo apt-get install foo`` matches.
    """
    sub = _first_subcommand(command)
    if not sub:
        return False
    tokens = _safe_tokenize(sub)
    if not tokens:
        return False
    # Strip leading ``cd <path> &&`` if it survived _first_subcommand
    # (it shouldn't — _first_subcommand splits on ``&&`` — but be
    # defensive in case of unusual quoting).
    while len(tokens) >= 3 and tokens[0] == "cd" and tokens[2] in ("&&", ";"):
        tokens = tokens[3:]
    # Strip leading ``sudo`` (and its flags up to the real verb).
    if tokens and tokens[0] == "sudo":
        tokens = _strip_sudo(tokens[1:])
    if not tokens:
        return False
    # Handle ``python -m pip install …`` / ``python3 -m pip install``.
    if tokens[0] in ("python", "python3") and len(tokens) >= 3 and tokens[1] == "-m":
        tokens = [tokens[2]] + tokens[3:]
    verb = os.path.basename(tokens[0])
    rest = [t for t in tokens[1:] if not t.startswith("-")]
    for exe, subs in _INSTALLER_RULES:
        if verb != exe:
            continue
        if subs is None:
            return True
        if rest and rest[0] in subs:
            return True
    return False


def _strip_sudo(tokens: List[str]) -> List[str]:
    """Drop ``sudo`` flags (``-u user``, ``-E``, …) up to the real verb."""
    out = list(tokens)
    while out and out[0].startswith("-"):
        # ``-u user`` / ``--user user`` consume an arg.
        if out[0] in ("-u", "--user", "-g", "--group", "-p", "--prompt"):
            out = out[2:] if len(out) >= 2 else []
        else:
            out = out[1:]
    return out


# ── Shell write-target extraction ──────────────────────────────────────


# Commands whose argv contains write targets at known positions.
#
# Each value describes how to extract write targets from the argv
# (first token is the executable, basename-matched). The extractor
# returns the list of *positional* tokens (post-flag) that name files
# the command will create or modify. Multi-target commands like
# ``cp src1 src2 dst`` return only the LAST positional (the destination).
_ARGV_WRITE_RULES = {
    "cp": "destination",      # cp [flags] src ... dst
    "mv": "destination",      # mv [flags] src ... dst
    "install": "destination",  # install src ... dst
    "rsync": "destination",
    "scp": "destination",     # scp [flags] src ... dst (host:path operands
                              # are filtered out by ``_resolve_target``)
    "rm": "all",              # rm [flags] target...
    "rmdir": "all",
    "unlink": "all",
    "mkdir": "all",
    "touch": "all",
    "chmod": "all_after_mode",  # chmod MODE target...
    "chown": "all_after_owner",
    "chgrp": "all_after_group",
    "ln": "destination",
    "truncate": "all",
    "tee": "all",             # tee [flags] file...
    "patch": "destination",
}


# Sed in-place edits (``-i`` / ``-i.bak``) need special handling
# because the file is the LAST positional arg.
_SED_INPLACE_RE = re.compile(r"^-i(\..+)?$|^--in-place(=.*)?$")


def extract_write_targets(command: str) -> List[str]:
    """Return the list of write-target paths the command will create
    or mutate. Empty list when no writes are detected.

    Heuristic — see module docstring for limits. The list may include
    relative paths; the caller (``evaluate_command``) is responsible
    for resolving them against the workspace cwd before checking the
    policy.
    """
    targets: List[str] = []
    for sub in _split_subcommands(command):
        targets.extend(_extract_targets_one_sub(sub))
    return targets


def _extract_targets_one_sub(sub: str) -> List[str]:
    """Targets from one subcommand (no ``&&``/``||``/``;``/``|``)."""
    tokens = _safe_tokenize(sub)
    if not tokens:
        return []

    targets: List[str] = []

    # 1. Redirection scan over the raw token stream.
    #    ``echo x > /foo`` → targets += ['/foo']
    #    ``cmd 2>&1`` → ignored (fd duplication, not a write)
    #    ``cmd > /foo 2>>/bar`` → ['/foo', '/bar']
    targets.extend(_scan_redirections(tokens))

    # 2. Strip leading ``sudo`` / interpreter prefixes / cd hops for
    #    argv-based detection.
    work = _tokens_without_redirections(tokens)
    if work and work[0] == "cd" and len(work) >= 2:
        # ``cd /path`` is a no-op for write detection.
        return targets
    if work and work[0] == "sudo":
        work = _strip_sudo(work[1:])
    if not work:
        return targets

    # 3. ``dd if=foo of=bar`` — the of= operand is the write target.
    if os.path.basename(work[0]) == "dd":
        for tok in work[1:]:
            if tok.startswith("of="):
                targets.append(tok[3:])
        return targets

    # 4. ``sed -i 's/x/y/' file`` — in-place edit; file is the last positional.
    if os.path.basename(work[0]) == "sed":
        inplace = any(_SED_INPLACE_RE.match(t) for t in work[1:])
        if inplace:
            # The file is the last non-flag, non-script token. Sed's
            # script can be ``-e expr`` or just a positional. We take
            # all non-flag positionals after dropping the first one
            # (which is the script).
            positionals = _strip_sed_args(work[1:])
            if len(positionals) >= 2:
                targets.extend(positionals[1:])
            elif len(positionals) == 1:
                # Script is given via -e, and the only positional is
                # the file.
                targets.extend(positionals)
        return targets

    # 5. argv rules table.
    verb = os.path.basename(work[0])
    if verb in {"python", "python3", "python2", "pypy", "pypy3"}:
        targets.extend(_scan_python_literal_writes(sub))

    rule = _ARGV_WRITE_RULES.get(verb)
    if rule is None:
        return targets
    positionals = [t for t in work[1:] if not t.startswith("-")]
    if not positionals:
        return targets
    if rule == "all":
        targets.extend(positionals)
    elif rule == "destination":
        targets.append(positionals[-1])
    elif rule == "all_after_mode":
        # chmod MODE target...; first positional is the mode.
        if len(positionals) >= 2:
            targets.extend(positionals[1:])
    elif rule == "all_after_owner":
        # chown OWNER[:GROUP] target...
        if len(positionals) >= 2:
            targets.extend(positionals[1:])
    elif rule == "all_after_group":
        if len(positionals) >= 2:
            targets.extend(positionals[1:])
    return targets


_PY_LITERAL = r"(['\"])(?P<path>(?:/|~|\.\.?/|[A-Za-z0-9_.-]+/)[^'\"]+)\1"
_PY_WRITE_MODE = r"(['\"])[^'\"]*[wax+][^'\"]*\1"
_PY_OPEN_WRITE_RE = re.compile(
    rf"\bopen\s*\(\s*{_PY_LITERAL}\s*,\s*{_PY_WRITE_MODE}",
    re.DOTALL,
)
_PY_PATH_WRITE_RE = re.compile(
    rf"(?:Path|pathlib\.Path)\s*\(\s*{_PY_LITERAL}\s*\)\s*\.\s*"
    r"(?:write_text|write_bytes|touch|mkdir|unlink|rename|replace)\s*\(",
    re.DOTALL,
)


def _scan_python_literal_writes(command: str) -> List[str]:
    """Extract literal Python file writes that a shell parser cannot see."""
    targets: List[str] = []
    for pattern in (_PY_OPEN_WRITE_RE, _PY_PATH_WRITE_RE):
        for match in pattern.finditer(command):
            path = match.group("path")
            if path:
                targets.append(path)
    return targets


def _strip_sed_args(args: List[str]) -> List[str]:
    """Return positional args from a sed argv (after the executable),
    consuming ``-e <expr>`` and ``-f <file>`` flag-with-arg pairs."""
    out: List[str] = []
    skip_next = False
    for tok in args:
        if skip_next:
            skip_next = False
            continue
        if _SED_INPLACE_RE.match(tok):
            continue
        if tok in ("-e", "--expression", "-f", "--file"):
            skip_next = True
            continue
        if tok.startswith(("-e=", "--expression=", "-f=", "--file=")):
            continue
        if tok.startswith("-"):
            continue
        out.append(tok)
    return out


def _scan_redirections(tokens: List[str]) -> List[str]:
    """Pull redirection targets from a token list.

    Recognises bare ``>``, ``>>``, ``&>``, ``&>>``, ``<>`` (rare;
    read+write), and fd-prefixed forms like ``2>``, ``1>>``. Skips
    ``2>&1``-style fd duplications.
    """
    targets: List[str] = []
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        # Fd-duplication tokens like ``2>&1`` — skip.
        if re.fullmatch(r"\d*[<>]&\d+", tok):
            i += 1
            continue
        # Pure redirection operator.
        if tok in (">", ">>", "&>", "&>>", "<>"):
            if i + 1 < n:
                target = tokens[i + 1]
                if not _is_null_device_target(target):
                    targets.append(target)
                i += 2
                continue
        # Numbered redirect: ``2>``, ``1>>``, ``2>>``, etc. Optionally
        # the target may be glued to the operator: ``2>/dev/null``.
        m = re.fullmatch(r"(\d+)?(>>?|&>>?|<>)(.*)", tok)
        if m:
            op = m.group(2)
            tail = m.group(3)
            if op in (">", ">>", "&>", "&>>", "<>"):
                if tail:
                    if not _is_null_device_target(tail):
                        targets.append(tail)
                elif i + 1 < n:
                    target = tokens[i + 1]
                    if not _is_null_device_target(target):
                        targets.append(target)
                    i += 2
                    continue
        i += 1
    return targets


def _is_null_device_target(raw: str) -> bool:
    value = (raw or "").strip().strip("'\"")
    if not value:
        return False
    lowered = value.lower().replace("/", "\\")
    return lowered.startswith("\\dev\\") or lowered.startswith("\\proc\\") or lowered in {
        "nul",
        r"\\.\nul",
        r"\\?\nul",
    }


def _tokens_without_redirections(tokens: List[str]) -> List[str]:
    """Return argv tokens with shell redirection operators removed.

    This keeps argv-based write rules from mistaking ``2>nul`` or
    ``> out.txt`` for ordinary positional arguments, e.g. ``mkdir a
    2>nul`` should only report ``a`` as the mkdir target.
    """
    cleaned: List[str] = []
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        if re.fullmatch(r"\d*[<>]&\d+", tok):
            i += 1
            continue
        if tok in (">", ">>", "&>", "&>>", "<>"):
            i += 2 if i + 1 < n else 1
            continue
        m = re.fullmatch(r"(\d+)?(>>?|&>>?|<>)(.*)", tok)
        if m and m.group(2) in (">", ">>", "&>", "&>>", "<>"):
            i += 1 if m.group(3) else (2 if i + 1 < n else 1)
            continue
        cleaned.append(tok)
        i += 1
    return cleaned


# ── Command-level evaluation ───────────────────────────────────────────


def evaluate_command(
    policy: WritePolicy,
    command: str,
) -> Tuple[bool, List[str]]:
    """Decide whether a shell command is allowed under the policy.

    Returns ``(allowed, denied_targets)``. When ``allowed`` is
    ``False``, ``denied_targets`` lists the *resolved* paths that
    would be written and aren't permitted, so the caller can build a
    helpful error message.

    Decision flow per subcommand (split on ``&&``, ``||``, ``;``,
    ``|``, ``\\n``):

      1. If the level is ``full`` → allow.
      2. If the subcommand is a recognised package installer → allow it
         (without checking write targets — installers write into
         well-known paths the agent doesn't control).
      3. Otherwise extract write targets and check each against the
         policy. Any denied target denies the whole subcommand.
    """
    if policy.level == LEVEL_FULL:
        return True, []
    from copanion.core.remote_dispatch import is_pure_remote_dispatch_command

    denied: List[str] = []
    cwd = policy.workspace or os.getcwd()
    # Heredoc bodies whose host line is a remote dispatcher
    # (``ssh host bash -s <<'EOF' ... EOF``) execute on the other
    # machine. After the subcommand splitter sees ``\n``, the body
    # lines look like local subcommands and falsely re-trigger the
    # write checker against the remote filesystem. Strip those bodies
    # up front. Heredocs whose host line is a local command
    # (``bash -s <<EOF``) are left intact so their contained writes
    # ARE audited.

    command = _strip_remote_heredoc_bodies(command)
    for sub in _split_subcommands(command):
        if not sub.strip():
            continue
        cd_tokens = _safe_tokenize(sub)
        if len(cd_tokens) >= 2 and cd_tokens[0] == "cd":
            cd_arg_index = 2 if len(cd_tokens) >= 3 and cd_tokens[1].lower() == "/d" else 1
            if cd_arg_index >= len(cd_tokens):
                continue
            cd_target = os.path.expanduser(cd_tokens[cd_arg_index])
            if not os.path.isabs(cd_target):
                cd_target = os.path.join(cwd, cd_target)
            cwd = _canonical(cd_target)
            continue
        # Pure remote-dispatch subcommands (``ssh host 'cmd ...'``,
        # ``mosh``, ``slogin``) ship the body to another machine.
        # Any paths inside the body refer to the *remote* filesystem,
        # which the local whitelist cannot reason about. Skipping
        # the whole subcommand also short-circuits the naive
        # redirection scanner that would otherwise misread
        # ``ssh host 'cat > /remote'`` as a local write target.
        #
        # File-transfer launchers (``scp``, ``rsync``, ``sftp``)
        # are deliberately NOT short-circuited here because they
        # CAN write locally in their pull form
        # (``scp host:src /local/dst``). Their argv goes through
        # the normal extractor below, and ``_resolve_target``
        # filters out ``host:path`` operands so push forms are
        # still allowed.
        if is_pure_remote_dispatch_command(sub):
            continue
        # Python literal writes are scanned per-subcommand so we don't
        # leak into the body of a remote dispatcher or another
        # subcommand boundary.
        for raw_target in _scan_python_literal_writes(sub):
            resolved = _resolve_target(raw_target, cwd, sub)
            if resolved is None:
                continue
            ok, _ = is_path_writable(policy, resolved)
            if not ok:
                denied.append(resolved)
        if is_package_install_command(sub):
            continue
        for raw_target in _extract_targets_one_sub(sub):
            resolved = _resolve_target(raw_target, cwd, sub)
            if resolved is None:
                continue
            ok, _ = is_path_writable(policy, resolved)
            if not ok:
                denied.append(resolved)
    return (not denied), denied


class DefaultWriteGuard:
    """Default ``WriteGuard`` — a thin object adapter over the module functions.

    The security pillar of the spine is concrete logic (the ``evaluate_command``
    free function and friends). Wrapping it in an object lets the framework type
    the seam as :class:`copanion.contracts.spine.WriteGuard`, so an alternate
    security model can be injected without touching the shell tool. The default
    behavior is byte-identical to calling ``evaluate_command`` directly.
    """

    def evaluate_command(
        self, policy: "WritePolicy", command: str
    ) -> Tuple[bool, List[str]]:
        return evaluate_command(policy, command)


# Recognise a bash heredoc opener on the same line as its host
# command. Supports ``<<TAG``, ``<<-TAG`` (tabs stripped), ``<<'TAG'``,
# ``<<"TAG"``. The closing line must match the bare TAG with optional
# surrounding whitespace and nothing else.
_HEREDOC_OPENER_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_remote_heredoc_bodies(command: str) -> str:
    """Remove heredoc bodies whose host line is a remote dispatcher.

    Bash heredoc bodies are stdin payloads, never separate
    subcommands. For ``ssh host bash -s <<EOF ... EOF``, the body
    runs on the remote, so its lines must not be inspected as if
    they were local writes. For ``bash -s <<EOF ... EOF`` (no
    dispatcher), the body runs locally and we leave it intact so
    its writes ARE audited.

    Only the lines BETWEEN the opener and the matching ``TAG`` line
    are removed; both the host line (with the ``<<TAG`` marker) and
    the closing tag line itself are preserved, so the subcommand
    splitter still sees a no-op-shaped command and the existing
    remote-dispatch skip in :func:`evaluate_command` does its job.
    """
    # Skip the work for the common no-heredoc case.
    if "<<" not in command or "\n" not in command:
        return command

    # Local import to avoid a top-level cycle (remote_dispatch is
    # imported from inside evaluate_command for the same reason).
    from copanion.core.remote_dispatch import is_remote_dispatch_command

    out_lines: List[str] = []
    lines = command.split("\n")
    n = len(lines)
    i = 0
    while i < n:
        line = lines[i]
        out_lines.append(line)
        markers = list(_HEREDOC_OPENER_RE.finditer(line))
        if not markers:
            i += 1
            continue
        if not is_remote_dispatch_command(line):
            # Local heredoc — leave the body alone so any writes
            # inside (e.g. ``cat > /etc/x`` inside a local ``bash -s``)
            # are still detected by the per-subcommand scanner.
            i += 1
            continue
        tag = markers[-1].group(2)
        i += 1
        while i < n and lines[i].strip() != tag:
            i += 1
        if i < n:
            # Preserve the closing tag line itself — it's an
            # innocuous bare word that the splitter will see as a
            # no-op subcommand.
            out_lines.append(lines[i])
            i += 1
    return "\n".join(out_lines)


def _embedded_script_cwd(command: str, default_cwd: str) -> str:
    match = re.search(r"(?:^|[;&|]\s*)cd\s+(\S+)\s*&&", command)
    if not match:
        return default_cwd
    target = os.path.expanduser(match.group(1))
    if not os.path.isabs(target):
        target = os.path.join(default_cwd, target)
    return _canonical(target)


def _resolve_target(raw: str, cwd: str, subcommand: str) -> Optional[str]:
    """Resolve a write target to an absolute path.

    Returns ``None`` for targets that aren't real local paths
    (``/dev/null``, ``/dev/stderr``, ``/proc/self/fd/N``, ``-`` for
    stdout, remote ``host:path`` specs from scp/rsync, etc.) — we
    don't block writes to those.
    """
    if not raw:
        return None
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        raw = raw[1:-1]
    if raw == "-":
        return None
    if raw.startswith("/dev/") or raw.startswith("/proc/"):
        return None
    # ``host:path`` operand from scp / rsync. We treat anything
    # that matches ``[non-slash, non-colon]+:`` followed by a path
    # as a remote spec (canonical scp/rsync form). The
    # ``not raw.startswith("/")`` guard avoids touching absolute
    # local paths. URL schemes like ``http://`` are also matched
    # but those aren't local-write targets either, so returning
    # ``None`` for them is correct.
    if (
        not raw.startswith("/")
        and re.match(r"^[^/:]+:", raw)
        and not re.match(r"^[A-Za-z]:", raw)
    ):
        return None
    raw_lower = raw.lower().replace("/", "\\")
    if raw_lower in {"nul", r"\\.\nul", r"\\?\nul"}:
        return None
    # Honour an inline ``cd <path> &&`` prefix when resolving a
    # relative target inside the same subcommand.
    cd_match = re.match(r"^\s*cd\s+(?:/d\s+)?(\S+)\s*&&", subcommand, re.I)
    if cd_match and not os.path.isabs(raw):
        try:
            base = os.path.expanduser(cd_match.group(1))
            if not os.path.isabs(base):
                base = os.path.join(cwd, base)
            return _canonical(os.path.join(base, raw))
        except Exception:
            pass
    if os.path.isabs(raw) or raw.startswith("~"):
        return _canonical(raw)
    return _canonical(os.path.join(cwd, raw))


# ── Subcommand splitting / tokenisation ────────────────────────────────


_SUBCMD_SEPS = ("&&", "||", ";", "|", "\n", "&")


def _split_subcommands(command: str) -> List[str]:
    """Split a shell command on logical separators outside quotes.

    Pure-Python; doesn't depend on a real shell parser. Quote handling
    matches POSIX backslash + single + double quotes; ``$()`` and
    backticks are NOT recursively descended (we treat the entire
    command-substitution content as opaque text).
    """
    out: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(command)
    in_single = False
    in_double = False
    paren_depth = 0
    backtick = False
    while i < n:
        c = command[i]
        # Handle escape inside double quotes / unquoted.
        if c == "\\" and not in_single and i + 1 < n:
            buf.append(c)
            buf.append(command[i + 1])
            i += 2
            continue
        if c == "'" and not in_double:
            in_single = not in_single
            buf.append(c)
            i += 1
            continue
        if c == '"' and not in_single:
            in_double = not in_double
            buf.append(c)
            i += 1
            continue
        if not in_single and not in_double:
            if c == "`":
                backtick = not backtick
            if not backtick:
                if c == "(" and i > 0 and command[i - 1] == "$":
                    paren_depth += 1
                elif c == "(" and paren_depth > 0:
                    paren_depth += 1
                elif c == ")" and paren_depth > 0:
                    paren_depth -= 1
            if not backtick and paren_depth == 0:
                # Try to match a separator at position i.
                matched = None
                for sep in _SUBCMD_SEPS:
                    if command.startswith(sep, i):
                        if sep == "&" and (
                            (i > 0 and command[i - 1] in "<>")
                            or (i + 1 < n and command[i + 1] in ">")
                        ):
                            continue
                        matched = sep
                        break
                if matched is not None:
                    out.append("".join(buf))
                    buf = []
                    i += len(matched)
                    continue
        buf.append(c)
        i += 1
    if buf:
        out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def _first_subcommand(command: str) -> str:
    subs = _split_subcommands(command)
    return subs[0] if subs else ""


def _safe_tokenize(command: str) -> List[str]:
    """``shlex.split`` with POSIX rules; tolerates malformed input by
    falling back to whitespace split.

    Preserves ``>``, ``>>``, ``2>&1``, etc. as discrete tokens — these
    are critical for redirection scanning.
    """
    try:
        # POSIX tokenization treats backslashes as escapes, which corrupts
        # ordinary Windows paths such as C:\work\file.txt. Use non-POSIX
        # tokenization on Windows so path containment checks see the real path.
        return shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        # Unbalanced quote — fall back so the caller can still scan
        # the command surface for obvious writes.
        return command.split()


__all__ = [
    "ALL_LEVELS",
    "DEFAULT_LEVEL",
    "LEVEL_FULL",
    "LEVEL_RESTRICTED",
    "LEVEL_WHITELIST",
    "WritePolicy",
    "evaluate_command",
    "extract_write_targets",
    "is_package_install_command",
    "is_path_writable",
    "normalize_level",
]
