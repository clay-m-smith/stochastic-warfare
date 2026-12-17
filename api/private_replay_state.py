"""Private installation-local files, never the run archive itself."""

from __future__ import annotations

import os
from pathlib import Path
import stat
from typing import Literal


def _directory(database_path: str | Path, suffix: Literal["replay-auth", "replay-audit"]) -> Path | None:
    path = Path(database_path)
    if path == Path(":memory:"):
        return None
    if not path.is_absolute() or not path.name:
        raise ValueError("A resolved run database path is required")
    return path.with_name(f".{path.name}.{suffix}")


def replay_state_directory(database_path: str | Path) -> Path | None:
    """Pure path for issuer credentials alone; memory mode has no directory."""
    return _directory(database_path, "replay-auth")


def replay_audit_directory(database_path: str | Path) -> Path | None:
    """Pure path for host decision history, separate from all credential state."""
    return _directory(database_path, "replay-audit")


def private_store_file(
    directory: Path, filename: Literal["identity.sqlite3", "access.sqlite3"], *, create: bool
) -> Path:
    """Refuse state another local account could replace, not just readable files."""
    if filename not in ("identity.sqlite3", "access.sqlite3"):
        raise ValueError("Invalid replay state file")
    if os.name != "posix":
        raise PermissionError("Private replay state requires POSIX owner and mode checks")
    owner = os.geteuid()
    for parent in reversed(directory.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if not create:
                raise
            parent.mkdir(mode=0o700, exist_ok=True)
            info = parent.lstat()
        # Sticky /tmp permits creation, not replacement of our own child.
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in (0, owner)
            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
        ):
            raise PermissionError("Unsafe replay state parent")
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o077:
        raise PermissionError("Unsafe replay state directory")
    path = directory / filename
    if create:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != owner or info.st_mode & 0o077:
        raise PermissionError("Unsafe replay state file")
    return path
