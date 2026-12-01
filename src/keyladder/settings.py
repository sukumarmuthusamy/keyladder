"""Bootstrap configuration.

Precedence (highest first):

1. process environment variables (``KEYLADDER_*``)
2. the ``.env`` file in the working directory (or the file named by ``KEYLADDER_ENV_FILE``)
3. the defaults defined below

Only *bootstrap* settings live here (where to listen, where the database is, how to find the master
key, security switches that must be decided before the database is reachable). Operational settings
that the owner changes at runtime (paid usage, kill switch, retention, ...) live in the ``app_settings``
table and are edited through the admin API.
"""

from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def env_file_path() -> str:
    """The `.env` file consulted for settings (overridable for tests and packaging)."""
    return os.environ.get("KEYLADDER_ENV_FILE", ".env")


def is_loopback_host(host: str) -> bool:
    """True when ``host`` (a bind address or hostname) only accepts local connections."""
    candidate = host.strip().lower()
    if candidate in LOOPBACK_NAMES:
        return True
    candidate = candidate.removeprefix("[").removesuffix("]")
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


class Settings(BaseSettings):
    """Bootstrap settings, read once at process start."""

    model_config = SettingsConfigDict(
        env_prefix="KEYLADDER_",
        env_file=env_file_path(),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    host: str = "127.0.0.1"
    port: int = Field(default=8787, ge=1, le=65535)
    data_dir: Path = Path("./data")
    database_url: str | None = Field(
        default=None,
        description="SQLAlchemy async URL. Defaults to sqlite+aiosqlite in DATA_DIR/keyladder.db.",
    )
    master_key: SecretStr | None = Field(
        default=None, description="base64url-encoded 32-byte master key (takes precedence over the file)."
    )
    master_key_file: Path | None = Field(
        default=None, description="Path of the master key file. Defaults to DATA_DIR/master.key."
    )
    allow_remote: bool = Field(
        default=False, description="Allow binding to non-loopback addresses (also forces Secure cookies)."
    )
    allowed_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1", "[::1]"],
        description="Host header allowlist (DNS-rebinding protection). Comma-separated in env.",
    )
    trusted_proxies: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="IPs of TLS-terminating reverse proxies whose X-Forwarded-Proto/For are trusted.",
    )
    local_peers: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Private CIDRs (at most /24) treated like loopback for http sign-in, e.g. the Docker "
        "gateway. Only safe when the port is published on host loopback only.",
    )
    container_local: bool = Field(
        default=False,
        description="Treat the container's default gateway (/32) as a local peer (Docker, port published on "
        "host loopback only).",
    )
    insecure_http: bool = Field(
        default=False,
        description="With ALLOW_REMOTE: accept remote sign-in over plain http (NOT recommended).",
    )
    trusted_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Extra origins accepted by the admin Origin check (e.g. a TLS reverse proxy origin).",
    )
    session_idle_minutes: int = Field(default=60, ge=1, le=60 * 24 * 30)
    session_absolute_hours: int = Field(default=12, ge=1, le=24 * 90)
    max_body_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    log_level: LogLevel = "INFO"
    auto_migrate: bool = True
    credential_import: bool = Field(
        default=True,
        description="Import KEYLADDER_CREDENTIAL__* variables (environment and .env) at startup.",
    )
    credential_import_update: bool = Field(
        default=False,
        description="Let KEYLADDER_CREDENTIAL__* variables overwrite an existing credential's secret.",
    )
    setup_token_ttl_minutes: int = Field(default=24 * 60, ge=5)
    demo: bool = Field(
        default=False,
        description="Demo mode: mock providers with fake credentials, no API key needed (same as "
        "`keyladder serve --demo`). Never use it with real credentials.",
    )
    build_sha: str | None = Field(
        default=None,
        description="Git commit the build was made from (set by the Docker build); shown by /version.",
    )
    upstream_proxy: str | None = Field(
        default=None,
        description="Explicit HTTP(S) proxy for calls to providers, e.g. http://proxy.example:3128. System "
        "proxy variables (HTTPS_PROXY) are deliberately ignored; local providers (loopback) bypass it.",
    )
    upstream_ca_bundle: Path | None = Field(
        default=None,
        description="Extra CA bundle (PEM) to trust for provider calls, e.g. a TLS-inspecting proxy's CA.",
    )

    @field_validator("build_sha", mode="before")
    @classmethod
    def _sha(cls, value: object) -> object:
        # Only a hex commit id is ever echoed by the unauthenticated /version endpoint; anything else
        # (e.g. a `git describe` string) is ignored rather than failing the start.
        if isinstance(value, str):
            value = value.strip().lower()
            return value if re.fullmatch(r"[0-9a-f]{7,40}", value) else None
        return value

    @field_validator("upstream_proxy", "upstream_ca_bundle", mode="before")
    @classmethod
    def _empty_upstream_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("upstream_proxy")
    @classmethod
    def _proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from urllib.parse import urlsplit

        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("upstream_proxy must be an http:// or https:// URL")
        return value

    @field_validator("master_key", "master_key_file", "database_url", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        # `KEYLADDER_MASTER_KEY=` (as in .env.example) means "not set", not "empty key".
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("allowed_hosts", "trusted_origins", "trusted_proxies", "local_peers", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("allowed_hosts")
    @classmethod
    def _normalize_hosts(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("ALLOWED_HOSTS must not be empty")
        return [host.lower() for host in value]

    @field_validator("trusted_origins")
    @classmethod
    def _normalize_origins(cls, value: list[str]) -> list[str]:
        out = []
        for origin in value:
            origin = origin.rstrip("/").lower()
            if not (origin.startswith("http://") or origin.startswith("https://")):
                raise ValueError(f"trusted origin must start with http:// or https://: {origin!r}")
            out.append(origin)
        return out

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("local_peers")
    @classmethod
    def _validate_local_peers(cls, value: list[str]) -> list[str]:
        from keyladder.security.local_peers import LocalPeersError, parse_networks

        try:
            return [str(n) for n in parse_networks(value)]
        except LocalPeersError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="after")
    def _check_local_peers(self) -> Settings:
        if (self.local_peers or self.container_local) and self.trusted_proxies:
            raise ValueError(
                "KEYLADDER_LOCAL_PEERS / KEYLADDER_CONTAINER_LOCAL cannot be combined with "
                "KEYLADDER_TRUSTED_PROXIES (forwarded client addresses must never count as local)"
            )
        return self

    @model_validator(mode="after")
    def _check_bind(self) -> Settings:
        if not self.allow_remote and not is_loopback_host(self.host):
            raise ValueError(
                f"refusing to bind to non-loopback address {self.host!r}: set KEYLADDER_ALLOW_REMOTE=true "
                "only if you have put TLS and network controls in front of Keyladder"
            )
        return self

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(self.data_dir / 'keyladder.db').resolve()}"

    @property
    def resolved_master_key_file(self) -> Path:
        return self.master_key_file if self.master_key_file is not None else self.data_dir / "master.key"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"


def load_settings(**overrides: object) -> Settings:
    """Load settings from env/.env with explicit keyword overrides (used by the CLI and tests)."""
    return Settings(**overrides)  # type: ignore[arg-type]
