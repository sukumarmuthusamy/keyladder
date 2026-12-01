"""Build metadata for ``/version``: the git commit and the protocols this build serves.

The commit comes from ``KEYLADDER_BUILD_SHA`` (``Settings.build_sha``, set by the Docker build from a build
argument); otherwise, when running from a git checkout, it is read from ``.git`` directly (no subprocess);
otherwise it is unknown (``None``). Only a hexadecimal commit id is ever returned.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

#: wire protocols served under /v1 (OpenAI chat completions, Anthropic Messages, OpenAI embeddings)
PROTOCOLS: tuple[str, ...] = ("openai.chat", "anthropic.messages", "openai.embeddings")

_SHA = re.compile(r"[0-9a-f]{40}")


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def git_sha_from_checkout(start: Path) -> str | None:
    """The commit ``HEAD`` points at in the first ``.git`` directory above ``start`` (at most 4 levels)."""
    for parent in [start, *list(start.parents)[:4]]:
        git = parent / ".git"
        if not git.is_dir():
            continue
        head = _read(git / "HEAD")
        if head is None:
            return None
        if head.startswith("ref: "):
            ref = head[5:].strip()
            if ".." in ref or not ref.startswith("refs/"):
                return None
            value = _read(git / ref)
            if value is None:
                packed = _read(git / "packed-refs") or ""
                for line in packed.splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[1] == ref:
                        value = parts[0]
                        break
            head = value or ""
        head = head.lower()
        return head if _SHA.fullmatch(head) else None
    return None


@functools.lru_cache(maxsize=1)
def _checkout_sha() -> str | None:
    return git_sha_from_checkout(Path(__file__).resolve().parent)


def build_sha(configured: str | None) -> str | None:
    return configured or _checkout_sha()
