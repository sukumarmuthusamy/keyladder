"""Private filesystem permissions for Keyladder's data (security review F8).

On POSIX the data directory is created 0700 and the SQLite database (and its ``-wal``/``-shm`` files,
which SQLite creates with the database file's mode) 0600, whatever the umask. An *existing* data directory
that is group/world-accessible is left alone but logged, because it may be shared on purpose (for example
a container volume). On Windows, POSIX modes are not meaningful: the data directory must sit in a per-user
location (it inherits that directory's ACL); see ``docs/security/threat-model.md``.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

log = logging.getLogger("keyladder.security.fs")

POSIX = os.name == "posix"
_GROUP_OTHER = stat.S_IRWXG | stat.S_IRWXO


def is_group_or_world_accessible(path: Path) -> bool:
    return POSIX and bool(path.stat().st_mode & _GROUP_OTHER)


def ensure_private_dir(path: Path, *, warn_if_open: bool = True) -> Path:
    """Create ``path`` (and parents) with mode 0700; warn if an existing directory is open to others."""
    if path.exists():
        if warn_if_open and is_group_or_world_accessible(path):
            log.warning(
                "data directory %s is accessible to other users; run: chmod 700 %s",
                path,
                path,
                extra={"event": "data_dir_perms"},
            )
        return path
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if POSIX:
        os.chmod(path, 0o700)
    return path


def ensure_private_file(path: Path) -> None:
    """Create ``path`` empty with mode 0600 if missing; tighten it (and SQLite sidecars) if it exists."""
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    if not POSIX:
        return
    for candidate in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        if candidate.exists() and candidate.stat().st_mode & _GROUP_OTHER:
            os.chmod(candidate, 0o600)


def fsync_dir(path: Path) -> None:
    """Make a rename/creation inside ``path`` durable (no-op where directories cannot be opened)."""
    if not POSIX:
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
