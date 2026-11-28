"""Login throttling with exponential backoff per username and per client IP.

Use :meth:`LoginThrottle.begin` *before* verifying a password: it checks the block and, in the same
synchronous step (no ``await`` in between, so it is atomic on the event loop), counts the attempt as a
failure up front. A successful login then refunds it with :meth:`record_success`. Concurrent bursts
therefore cannot all slip past the check. The exponent is clamped and the counter saturates, so the delay
arithmetic can never overflow.

State is in memory: Keyladder is a single-owner, single-process local service, so a restart resets the
counters (documented in the threat model as a residual risk). The table is bounded (review N1):

* entries that are currently blocked are **never** evicted; only stale or unblocked entries make room;
* if the table is full of blocked entries, attempts that would need a *new* entry are refused
  (fail closed, :data:`FULL_TABLE_WAIT` seconds) instead of evicting anything;
* loopback clients get a small reserve beyond ``max_entries``, so flooding from remote addresses cannot
  lock the owner out of signing in on the machine itself;
* IPv6 clients are keyed by their /64 (one subscriber's whole prefix), IPv4-mapped IPv6 by the IPv4
  address, and every loopback address shares one key. After ``free_attempts`` consecutive failures
a key must wait ``base_delay * 2**(failures - free_attempts)`` seconds (capped at ``max_delay``) before the
next attempt is even evaluated. A successful login clears the username and IP counters.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from keyladder.clock import Clock

MAX_EXPONENT = 30
MAX_FAILURES = 1_000_000
FULL_TABLE_WAIT = 60.0
LOOPBACK_RESERVE = 512


def ip_key(ip: str | None) -> str | None:
    """Throttle key for a client address: IPv6 by /64, IPv4-mapped as IPv4, loopback collapsed."""
    if not ip:
        return None
    try:
        addr = ipaddress.ip_address(ip.strip("[]").split("%", 1)[0])
    except ValueError:
        return f"ip:{ip}"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return "ip:loopback"
    if isinstance(addr, ipaddress.IPv6Address):
        return f"ip6:{ipaddress.IPv6Network((addr, 64), strict=False)}"
    return f"ip:{addr}"


def is_loopback_key(ip: str | None) -> bool:
    return ip_key(ip) == "ip:loopback"


@dataclass
class _Entry:
    failures: int = 0
    blocked_until: datetime | None = None
    last_failure: datetime | None = None


@dataclass
class LoginThrottle:
    clock: Clock
    free_attempts: int = 5
    base_delay: float = 1.0
    max_delay: float = 15 * 60.0
    forget_after: timedelta = timedelta(hours=1)
    max_entries: int = 10_000
    _entries: dict[str, _Entry] = field(default_factory=dict)

    @staticmethod
    def _keys(username: str, ip: str | None) -> list[str]:
        keys = [f"user:{username.strip().lower()}"]
        key = ip_key(ip)
        if key:
            keys.append(key)
        return keys

    def _capacity(self, ip: str | None) -> int:
        return self.max_entries + (LOOPBACK_RESERVE if is_loopback_key(ip) else 0)

    def _has_room(self, username: str, ip: str | None, now: datetime) -> bool:
        missing = [k for k in self._keys(username, ip) if self._entry(k) is None]
        if not missing:
            return True
        capacity = self._capacity(ip)
        if len(self._entries) + len(missing) <= capacity:
            return True
        self._prune(now, needed=len(self._entries) + len(missing) - capacity)
        return len(self._entries) + len(missing) <= capacity

    def _entry(self, key: str) -> _Entry | None:
        entry = self._entries.get(key)
        now = self.clock.now()
        if entry and entry.last_failure and now - entry.last_failure > self.forget_after:
            del self._entries[key]
            return None
        return entry

    def retry_after(self, username: str, ip: str | None) -> float:
        """Seconds the caller must wait before a login attempt is allowed (0 = allowed now)."""
        now = self.clock.now()
        wait = 0.0
        for key in self._keys(username, ip):
            entry = self._entry(key)
            if entry and entry.blocked_until and entry.blocked_until > now:
                wait = max(wait, (entry.blocked_until - now).total_seconds())
        return wait

    def delay_for(self, failures: int) -> float:
        """Backoff after ``failures`` consecutive failures (0 below the free allowance). Never overflows."""
        if failures < self.free_attempts:
            return 0.0
        exponent = min(failures - self.free_attempts, MAX_EXPONENT)
        return float(min(self.max_delay, self.base_delay * (2**exponent)))

    def record_failure(self, username: str, ip: str | None) -> None:
        now = self.clock.now()
        room = self._has_room(username, ip, now)
        for key in self._keys(username, ip):
            entry = self._entry(key)
            if entry is None:
                if not room:
                    continue  # table full of blocked entries: never evict them (begin() refuses instead)
                entry = self._entries.setdefault(key, _Entry())
            entry.failures = min(entry.failures + 1, MAX_FAILURES)
            entry.last_failure = now
            delay = self.delay_for(entry.failures)
            if delay > 0:
                entry.blocked_until = now + timedelta(seconds=delay)

    def begin(self, username: str, ip: str | None) -> float:
        """Atomically check and reserve one attempt. Returns 0 when the attempt may proceed (it is already
        counted as a failure; call :meth:`record_success` to refund it), otherwise the seconds to wait."""
        wait = self.retry_after(username, ip)
        if wait > 0:
            return wait
        if not self._has_room(username, ip, self.clock.now()):
            return FULL_TABLE_WAIT  # fail closed: cannot track this attempt without evicting a block
        self.record_failure(username, ip)
        return 0.0

    def record_success(self, username: str, ip: str | None) -> None:
        for key in self._keys(username, ip):
            self._entries.pop(key, None)

    def _prune(self, now: datetime, needed: int = 0) -> None:
        """Drop stale entries, then (if still needed) the oldest *unblocked* ones. Blocked entries stay."""
        for key in [
            k
            for k, e in self._entries.items()
            if e.last_failure is None or now - e.last_failure > self.forget_after
        ]:
            del self._entries[key]
        if needed <= 0 or len(self._entries) < self.max_entries:
            return
        unblocked = sorted(
            (kv for kv in self._entries.items() if kv[1].blocked_until is None or kv[1].blocked_until <= now),
            key=lambda kv: kv[1].last_failure or now,
        )
        for key, _ in unblocked[: max(needed, len(unblocked) // 2)]:
            del self._entries[key]
