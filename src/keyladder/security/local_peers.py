"""Local peers: addresses that stand for "the user's own machine" when Keyladder runs in a container.

Inside Docker the server binds ``0.0.0.0`` (so ``KEYLADDER_ALLOW_REMOTE=true``), and a browser on the host
reaches it through a port published on host loopback (``127.0.0.1:8787:8787``). The peer address the
container sees is then the bridge **gateway** (for example ``172.17.0.1``), not loopback. So the
remote-access rules would refuse plain-http setup/login (``tls_required``), and the cookie would be
``Secure`` and dropped on ``http://localhost``.

``KEYLADDER_LOCAL_PEERS`` (explicit CIDRs) and ``KEYLADDER_CONTAINER_LOCAL=true`` (the container's default
gateway, as a /32) name the peers that are treated like loopback for exactly two decisions: the
TLS-required check on setup/login, and the cookie ``Secure`` flag over http. Nothing else changes: Origin
and Host checks, CSRF, throttling and forwarded headers are unaffected.

**Assumption:** the port is published only on host loopback. If it is published on all interfaces, LAN
clients arrive through the same gateway and would be treated as local too.

Safety rails:

* off by default;
* networks must be private (RFC 1918, ULA) or loopback; link-local, multicast, unspecified and public
  ranges are refused;
* networks may be at most :data:`MAX_IPV4_HOSTS` / :data:`MAX_IPV6_HOSTS` wide (IPv4 /24, IPv6 /120), so
  ``0.0.0.0/0`` or a whole ``172.16.0.0/12`` is refused;
* cannot be combined with ``KEYLADDER_TRUSTED_PROXIES``, so ``X-Forwarded-For`` can never place a remote
  client inside a local-peer range;
* ``CONTAINER_LOCAL`` fails closed (startup error) if the default gateway cannot be determined.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import struct
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

MIN_IPV4_PREFIX = 24
MIN_IPV6_PREFIX = 120
MAX_IPV4_HOSTS = 2 ** (32 - MIN_IPV4_PREFIX)
MAX_IPV6_HOSTS = 2 ** (128 - MIN_IPV6_PREFIX)
ROUTE_FILE = Path("/proc/net/route")
# Explicit allowlist (``ipaddress.is_private`` also covers documentation/benchmark/reserved ranges).
_ALLOWED: tuple[IPNetwork, ...] = tuple(
    ipaddress.ip_network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "fc00::/7", "::1/128")
)


class LocalPeersError(ValueError):
    pass


def parse_network(value: str) -> IPNetwork:
    """Parse and validate one local-peer CIDR (a bare address means /32 or /128)."""
    text = value.strip()
    try:
        network = ipaddress.ip_network(text, strict=True)
    except ValueError as exc:
        raise LocalPeersError(
            f"invalid local peer network {text!r} (use a CIDR such as 172.30.87.1/32)"
        ) from exc
    minimum = MIN_IPV4_PREFIX if network.version == 4 else MIN_IPV6_PREFIX
    if network.prefixlen < minimum:
        raise LocalPeersError(
            f"local peer network {text!r} is too broad: at most /{minimum} is allowed "
            "(list the container gateway, e.g. 172.17.0.1/32)"
        )
    if not any(network.subnet_of(allowed) for allowed in _ALLOWED if allowed.version == network.version):  # type: ignore[arg-type]
        raise LocalPeersError(
            f"local peer network {text!r} must be inside a private LAN range (10/8, 172.16/12, 192.168/16, "
            "fc00::/7) or loopback"
        )
    return network


def parse_networks(values: Iterable[str]) -> tuple[IPNetwork, ...]:
    return tuple(parse_network(v) for v in values if v.strip())


RTF_UP = 0x1
RTF_GATEWAY = 0x2
_HEX32 = re.compile(r"^[0-9A-Fa-f]{8}$")


def default_gateway(route_file: Path | None = None) -> ipaddress.IPv4Address:
    """The IPv4 default gateway from ``/proc/net/route`` (Linux containers).

    Only a true default route counts: destination 0 **and** mask 0 (a VPN split route such as
    ``0.0.0.0/1`` does not), with ``RTF_UP`` and ``RTF_GATEWAY`` set. Among several, the lowest metric wins.
    Any malformed line is a :class:`LocalPeersError`, never a bare ``ValueError`` (review N9)."""
    route_file = route_file or ROUTE_FILE
    try:
        lines = route_file.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise LocalPeersError(f"cannot read {route_file} to find the container gateway: {exc}") from exc
    if not lines:
        raise LocalPeersError(f"{route_file} is empty")
    header = lines[0].split()
    try:
        col = {name: header.index(name) for name in ("Destination", "Gateway", "Flags", "Metric", "Mask")}
    except ValueError as exc:
        raise LocalPeersError(f"unexpected header in {route_file}") from exc
    best: tuple[int, ipaddress.IPv4Address] | None = None
    for number, line in enumerate(lines[1:], start=2):
        fields = line.split()
        if not fields:
            continue
        try:
            destination, gateway, flags_hex, mask = (
                fields[col[k]] for k in ("Destination", "Gateway", "Flags", "Mask")
            )
            metric = int(fields[col["Metric"]])
            if not all(_HEX32.fullmatch(v) for v in (destination, gateway, mask)) or not re.fullmatch(
                r"[0-9A-Fa-f]{1,8}", flags_hex
            ):
                raise ValueError("bad hex field")
            flags = int(flags_hex, 16)
        except (IndexError, ValueError) as exc:
            raise LocalPeersError(f"malformed route entry on line {number} of {route_file}") from exc
        if int(destination, 16) != 0 or int(mask, 16) != 0:
            continue
        if flags & (RTF_UP | RTF_GATEWAY) != RTF_UP | RTF_GATEWAY:
            continue
        address = ipaddress.IPv4Address(socket.inet_ntoa(struct.pack("<L", int(gateway, 16))))
        if best is None or metric < best[0]:
            best = (metric, address)
    if best is None:
        raise LocalPeersError(f"no default gateway found in {route_file}")
    return best[1]


@dataclass(frozen=True)
class LocalPeers:
    networks: tuple[IPNetwork, ...] = field(default_factory=tuple)

    @classmethod
    def none(cls) -> LocalPeers:
        return cls(())

    @property
    def enabled(self) -> bool:
        return bool(self.networks)

    def contains(self, peer: str | None) -> bool:
        if not peer or not self.networks:
            return False
        try:
            ip = ipaddress.ip_address(peer.strip("[]"))
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return any(ip.version == net.version and ip in net for net in self.networks)

    def describe(self) -> str:
        return ", ".join(str(n) for n in self.networks)


def resolve_local_peers(
    local_peers: Iterable[str], container_local: bool, *, route_file: Path | None = None
) -> LocalPeers:
    networks = list(parse_networks(local_peers))
    if container_local:
        gateway = default_gateway(route_file)
        networks.append(parse_network(f"{gateway}/32"))
    unique = tuple(dict.fromkeys(networks))
    return LocalPeers(unique)
