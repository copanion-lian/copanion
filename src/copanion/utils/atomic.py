"""Small atomic file-persistence helpers."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
from pathlib import Path


def atomic_write_text(
    path: str | Path,
    content: str,
    *,
    encoding: str = "utf-8",
) -> None:
    """Durably replace a text file without truncating the prior version."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        existing_mode = None
    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        if existing_mode is not None and hasattr(os, "fchmod"):
            os.fchmod(descriptor, existing_mode)
        with os.fdopen(descriptor, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        directory_flag = getattr(os, "O_DIRECTORY", None)
        if directory_flag is None:
            return
        try:
            directory = os.open(target.parent, os.O_RDONLY | directory_flag)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            unsupported = {
                errno.EINVAL,
                getattr(errno, "ENOTSUP", errno.EINVAL),
                getattr(errno, "EOPNOTSUPP", errno.EINVAL),
            }
            if exc.errno not in unsupported:
                raise
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass