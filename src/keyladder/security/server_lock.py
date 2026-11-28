"""An advisory lock that a running server holds on its data directory (final review F4).

Every server process takes a **shared** ``flock`` on ``DATA_DIR/server.lock`` for its lifetime (several
workers can share it). ``keyladder rotate-master-key`` asks for an **exclusive** lock without waiting: if
that fails, a server on the same data directory is running and the command refuses (``--force``
overrides). The kernel drops the lock when the process exits, so a crash never leaves a stale lock.

This only sees servers that use the same data directory on the same machine (or a volume shared between
containers on one host). A server elsewhere, for example a second host on the same PostgreSQL database, is
caught by ``security.key_guard`` instead: it refuses traffic and credential writes once the database names a
different key. On platforms without ``fcntl`` (Windows) the check is skipped.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from types import ModuleType

fcntl: ModuleType | None
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

LOCK_FILE = "server.lock"


class ServerLock:
    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)  # closing the descriptor drops the flock
            self._fd = None


def hold_server_lock(data_dir: Path) -> ServerLock | None:
    """Take the shared lock for this server process. ``None`` if unsupported or held exclusively."""
    if fcntl is None:
        return None
    try:
        fd = os.open(data_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return ServerLock(fd)


def server_running(data_dir: Path) -> bool | None:
    """True if a server holds the lock on ``data_dir``; ``None`` if the platform cannot tell."""
    if fcntl is None:
        return None
    path = data_dir / LOCK_FILE
    if not path.is_file():
        return False
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return None
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


__all__ = ["LOCK_FILE", "ServerLock", "hold_server_lock", "server_running"]
