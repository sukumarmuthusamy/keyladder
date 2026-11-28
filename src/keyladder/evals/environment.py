"""Environment description for reports: no user names, host names or absolute home paths."""

from __future__ import annotations

import os
import platform
import sqlite3
import subprocess  # nosec B404 - read-only git query with a fixed argument list
from functools import lru_cache
from pathlib import Path
from typing import Any

from keyladder import __version__


@lru_cache(maxsize=1)
def git_sha() -> str | None:
    """Short sha of the source checkout (read-only ``git rev-parse``), or ``None`` outside a checkout."""
    root = Path(__file__).resolve().parents[3]
    if not (root / ".git").exists():
        return None
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and sha.isalnum() else None


def git_dirty() -> bool | None:
    root = Path(__file__).resolve().parents[3]
    if not (root / ".git").exists():
        return None
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(out.stdout.strip()) if out.returncode == 0 else None


def environment() -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "os_family": platform.system() or "unknown",
        "machine": platform.machine() or "unknown",
        "cpu_count": os.cpu_count(),
        "sqlite": sqlite3.sqlite_version,
        "keyladder_version": __version__,
        "git_sha": git_sha(),
        "git_dirty": git_dirty(),
    }
