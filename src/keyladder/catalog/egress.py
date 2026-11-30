"""Egress (SSRF) validation for owner-configured upstream base URLs.

Rules (``validate_base_url``):

* scheme must be ``https``; ``http`` only when ``allow_local`` **and** the host is local (a loopback or
  private IP literal, a local name, or a hostname whose every resolved address is local);
* no userinfo (``user:pass@``), no query string, no fragment, explicit ports must be 1-65535;
* hosts must be DNS names or canonical IP literals; ambiguous numeric hosts (``2130706433``,
  ``0x7f.1``, ``017.0.0.1``) are refused;
* cloud metadata endpoints (169.254.169.254, fd00:ec2::254, 100.100.100.200, metadata.google.internal,
  ...) are refused **always**, even with ``allow_local``;
* link-local, multicast, unspecified and reserved addresses are refused always;
* "local" means loopback, RFC 1918 and IPv6 ULA only (``LOCAL_NETWORKS``); those and
  ``localhost``/``.local``/``.internal`` names are refused unless ``allow_local``; CGNAT (100.64/10)
  additionally needs ``allow_cgnat``; 6to4 addresses are judged by their embedded IPv4, Teredo, broadcast
  and every other non-global special range is refused always;
* hostnames are resolved (injectable ``resolver``) and **every** returned address must pass the same
  checks. Resolution failure is a refusal (fail closed) unless ``resolve=False``.

This is the single validator for owner-configured URLs (the control plane must call it when an
endpoint is saved) and it is re-applied at connect time by ``keyladder.providers.http.EgressGuard``
before every upstream request.

Residual risk: DNS rebinding. A hostname can resolve to a public address at validation time and to a
private one when the adapter connects. Pinning the validated IP for the connection is out of scope for
v0.1; mitigations in place: validation at configuration time *and* at connect time (EgressGuard, with
a short positive cache), adapters never follow redirects, built-in provider hosts are fixed in the
catalog, and custom endpoints can only be created by the owner. Deployments needing stronger
guarantees should restrict egress at the network layer (firewall/egress proxy allowlist).
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

Resolver = Callable[[str, int], Iterable[str]]

METADATA_IPS = frozenset(
    ipaddress.ip_address(a)
    for a in (
        "169.254.169.254",
        "192.0.0.192",  # Oracle Cloud Classic instance metadata
        "169.254.170.2",
        "169.254.170.23",
        "100.100.100.200",
        "fd00:ec2::254",
        "fd00:ec2::23",
    )
)
METADATA_HOSTS = frozenset(
    {"metadata.google.internal", "metadata", "metadata.goog", "instance-data", "instance-data.ec2.internal"}
)
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
_HOST_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_NUMERICISH = re.compile(r"^[0-9a-fx.]+$")
_VAR_VALUE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


class EgressError(ValueError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ValidatedURL:
    url: str
    scheme: str
    host: str
    port: int
    is_local: bool
    resolved: tuple[str, ...]


def default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


#: What "local" means for an endpoint marked local: loopback, RFC 1918 and IPv6 unique-local only.
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7")
)
_TEREDO = ipaddress.ip_network("2001::/32")
_SIXTOFOUR = ipaddress.ip_network("2002::/16")
# NAT64 (RFC 6052 well-known prefix) and SIIT IPv4-translated addresses embed an IPv4 address in the low
# 32 bits; the local-use NAT64 prefix (RFC 8215) has an operator-chosen embedding and is refused.
_NAT64_WKP = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _classify_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """'metadata' | 'forbidden' | 'local' | 'cgnat' | 'public'.

    IPv4-mapped, 6to4, NAT64 (``64:ff9b::/96``) and IPv4-translated (``::ffff:0:0:0/96``) IPv6
    addresses are judged by their embedded IPv4 address: only an embedded *public* address is public
    (review N8). Teredo, local-use NAT64 (``64:ff9b:1::/48``) and IPv4-compatible (``::a.b.c.d``) forms are
    refused. Everything that is neither in ``LOCAL_NETWORKS``, CGNAT nor globally routable (broadcast,
    192.0.0.0/24, documentation and benchmarking ranges, reserved blocks, ...) is forbidden.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _classify_ip(ip.ipv4_mapped)
        if ip in _SIXTOFOUR and ip.sixtofour is not None:
            inner = _classify_ip(ip.sixtofour)
            return "public" if inner == "public" else ("metadata" if inner == "metadata" else "forbidden")
        if ip in _TEREDO:
            return "forbidden"
        if ip in _NAT64_WKP or ip in _IPV4_TRANSLATED:
            inner = _classify_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
            return "public" if inner == "public" else ("metadata" if inner == "metadata" else "forbidden")
        if ip in _NAT64_LOCAL:
            return "forbidden"
        if ip in _IPV4_COMPATIBLE and not ip.is_loopback:
            return "forbidden"  # deprecated IPv4-compatible form (and ::)
    if ip in METADATA_IPS:
        return "metadata"
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return "forbidden"
    if any(ip in net for net in LOCAL_NETWORKS):
        return "local"
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return "cgnat"
    if ip.is_global:
        return "public"
    return "forbidden"


def _check_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, allow_local: bool, what: str, allow_cgnat: bool = False
) -> bool:
    kind = _classify_ip(ip)
    if kind == "cgnat":
        if not allow_local:
            raise EgressError("private_address", f"{what} is a CGNAT address (endpoint not marked local)")
        if not allow_cgnat:
            raise EgressError("cgnat_address", f"{what} is a CGNAT address; enable allow_cgnat to use it")
        return True
    if kind == "metadata":
        raise EgressError("metadata_address", f"{what} is a cloud metadata address")
    if kind == "forbidden":
        raise EgressError("forbidden_address", f"{what} is in a forbidden address range")
    if kind == "local":
        if not allow_local:
            raise EgressError(
                "private_address", f"{what} is a private/loopback address (endpoint not marked local)"
            )
        return True
    return False


def validate_base_url(
    url: str,
    *,
    allow_local: bool,
    resolver: Resolver | None = None,
    resolve: bool = True,
    allow_cgnat: bool = False,
) -> ValidatedURL:
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise EgressError("invalid_url", "base URL must be a non-empty string of at most 2048 characters")
    if any(c.isspace() for c in url) or any(ord(c) < 32 for c in url):
        raise EgressError("invalid_url", "base URL must not contain whitespace or control characters")
    if "\\" in url:
        raise EgressError("invalid_url", "base URL must not contain backslashes")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise EgressError("invalid_url", "base URL could not be parsed (bad port?)") from None
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise EgressError("scheme_not_allowed", "only https (or http for local endpoints) is allowed")
    if scheme == "http" and not allow_local:
        raise EgressError("https_required", "https is required unless the endpoint is marked local")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise EgressError("userinfo_not_allowed", "credentials in the URL are not allowed")
    if parts.query or parts.fragment or url.endswith(("?", "#")):
        raise EgressError("query_not_allowed", "base URL must not contain a query string or fragment")
    host = (parts.hostname or "").lower()
    if not host:
        raise EgressError("invalid_url", "base URL has no host")
    if port is None:
        port = 443 if scheme == "https" else 80
    if not (1 <= port <= 65535):
        raise EgressError("invalid_url", "port out of range")

    is_local = False
    ip_literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        is_local = _check_ip(ip_literal, allow_local, "host", allow_cgnat)
        _check_plain_http(scheme, is_local)
        return ValidatedURL(url, scheme, host, port, is_local, (str(ip_literal),))

    if _NUMERICISH.match(host) and host.rstrip(".").split(".")[-1][:1].isdigit():
        raise EgressError("ambiguous_host", "numeric host forms other than canonical IP literals are refused")
    host_stripped = host.rstrip(".")
    if host_stripped in METADATA_HOSTS:
        raise EgressError("metadata_address", "host is a cloud metadata endpoint")
    labels = host_stripped.split(".")
    if not all(_HOST_LABEL.match(lbl) for lbl in labels):
        raise EgressError("invalid_host", "host is not a valid DNS name")
    if host_stripped == "localhost" or host_stripped.endswith(_LOCAL_SUFFIXES):
        if not allow_local:
            raise EgressError("private_address", "local hostnames require an endpoint marked local")
        is_local = True

    resolved: tuple[str, ...] = ()
    if resolve:
        try:
            addrs = list((resolver or default_resolver)(host_stripped, port))
        except (OSError, UnicodeError):
            raise EgressError("unresolvable", "host could not be resolved") from None
        if not addrs:
            raise EgressError("unresolvable", "host resolved to no addresses")
        for a in addrs:
            try:
                ip = ipaddress.ip_address(a.split("%", 1)[0])
            except ValueError:
                raise EgressError("unresolvable", "resolver returned an invalid address") from None
            if _check_ip(ip, allow_local, "resolved address", allow_cgnat):
                is_local = True
        resolved = tuple(addrs)
        # every address must be local for a "local" endpoint over plain http
        if scheme == "http":
            all_local = all(
                _classify_ip(ipaddress.ip_address(a.split("%", 1)[0])) in ("local", "cgnat") for a in addrs
            )
            is_local = all_local
    _check_plain_http(scheme, is_local)
    return ValidatedURL(url, scheme, host_stripped, port, is_local, resolved)


def _check_plain_http(scheme: str, is_local: bool) -> None:
    """Plain http is only for local endpoints: never send a bearer secret in cleartext to a public host."""
    if scheme == "http" and not is_local:
        raise EgressError("https_required", "plain http is only allowed when every address is local")


def valid_variable_value(value: object) -> bool:
    """The rule :func:`render_base_url` applies to every value (``[A-Za-z0-9_-]{1,64}``)."""
    return isinstance(value, str) and _VAR_VALUE.match(value) is not None


def render_base_url(template: str, variables: Mapping[str, str]) -> str:
    """Substitute ``{name}`` placeholders. Values are restricted to ``[A-Za-z0-9_-]{1,64}`` so they cannot
    change the host or inject path segments."""
    names = set(re.findall(r"\{([a-z_][a-z0-9_]*)\}", template))
    missing = names - set(variables)
    if missing:
        raise EgressError(
            "missing_variable", f"base URL variables not provided: {', '.join(sorted(missing))}"
        )
    out = template
    for name in names:
        value = variables[name]
        if not _VAR_VALUE.match(value):
            raise EgressError("invalid_variable", f"base URL variable '{name}' has invalid characters")
        out = out.replace("{" + name + "}", value)
    if "{" in out or "}" in out:
        raise EgressError("invalid_url", "unresolved placeholder in base URL")
    return out
