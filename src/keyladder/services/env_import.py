"""Import credentials from ``KEYLADDER_CREDENTIAL__<PROVIDER>__<NAME>=<secret>`` variables at startup.

* Provider: lower-cased; if that slug is unknown but the same slug with ``_`` → ``-`` is known, the latter is
  used (env names cannot contain hyphens). Name: lower-cased, ``_`` kept.
* A credential is created only if none exists with that provider + name. If one exists with a different
  secret fingerprint a warning is logged and nothing changes, unless
  ``KEYLADDER_CREDENTIAL_IMPORT_UPDATE=true``, in which case the secret is rotated.
* Values are read from the process environment and the ``.env`` file (environment wins); they are never
  logged.
* Deleting an env-sourced credential sticks (final review F3): the import records which credential each
  variable names (``app_settings._env_import``), deletion through the admin API or ``apply --prune`` moves
  it to a ``deleted`` list, and later starts skip that provider + name with a warning instead of
  re-creating it. Adding a credential with the same provider + name again clears the record.
* ``KEYLADDER_PROVIDER__<SLUG>__<VARIABLE>=<value>`` sets a provider's base-URL variable (e.g.
  ``KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID``, stored as ``settings.account_id``): set when unset; a
  different stored value is kept with a warning unless ``KEYLADDER_CREDENTIAL_IMPORT_UPDATE=true``. Only
  variables the provider's profile declares are accepted, with the ``render_base_url`` value rule. These
  values are not secret.
* ``KEYLADDER_CREDENTIAL_IMPORT=false`` (or ``create_app(import_env_credentials=False)``) turns both imports
  off entirely.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.clock import Clock
from keyladder.db.models import AppSetting, Credential
from keyladder.db.tx import write_tx
from keyladder.security.crypto import MasterKey, secret_fingerprint
from keyladder.services import credentials as creds
from keyladder.services.audit import SYSTEM, record_audit
from keyladder.services.providers import SLUG_RE, known_provider_slugs

log = logging.getLogger("keyladder.env_import")

ENV_PREFIX = "KEYLADDER_CREDENTIAL__"
PROVIDER_PREFIX = "KEYLADDER_PROVIDER__"
RECORD_KEY = "_env_import"
Outcome = Literal["created", "unchanged", "conflict", "updated", "invalid", "deleted"]


@dataclass(frozen=True)
class EnvImportResult:
    variable: str
    provider_slug: str | None
    name: str | None
    outcome: Outcome
    reason: str | None = None


def collect_env_credentials(
    environ: Mapping[str, str], env_file: Path | None, prefix: str = ENV_PREFIX
) -> dict[str, str]:
    found: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if key.upper().startswith(prefix) and value is not None:
                found[key.upper()] = value
    for key, value in environ.items():
        if key.upper().startswith(prefix):
            found[key.upper()] = value
    return found


def _split(variable: str, prefix: str = ENV_PREFIX) -> tuple[str, str] | None:
    rest = variable[len(prefix) :]
    parts = rest.split("__")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts[0].lower(), parts[1].lower()


@dataclass
class _Record:
    imported: dict[str, str]  # "provider/name" -> credential id the variable names
    deleted: set[str]  # "provider/name" deleted by the owner: never re-imported

    def value(self) -> dict[str, object]:
        return {"imported": dict(sorted(self.imported.items())), "deleted": sorted(self.deleted)}


def _key(provider: str, name: str) -> str:
    return f"{provider}/{name}"


async def _read_record(db: AsyncSession) -> _Record:
    row = await db.get(AppSetting, RECORD_KEY)
    value = row.value if row is not None and isinstance(row.value, dict) else {}
    imported = value.get("imported")
    deleted = value.get("deleted")
    return _Record(
        {str(k): str(v) for k, v in imported.items()} if isinstance(imported, dict) else {},
        {str(k) for k in deleted} if isinstance(deleted, list) else set(),
    )


async def _write_record(db: AsyncSession, record: _Record, *, clock: Clock) -> None:
    row = await db.get(AppSetting, RECORD_KEY)
    value = record.value()
    if row is None:
        db.add(AppSetting(key=RECORD_KEY, value=value, updated_at=clock.now()))
    elif row.value != value:
        row.value = value
        row.updated_at = clock.now()
    await db.flush()


async def note_credential_deleted(db: AsyncSession, row: Credential, *, clock: Clock) -> bool:
    """Call in the deleting transaction. If ``row`` came from (or was adopted by) an env variable, record
    the deletion so the next start does not re-import it. Returns True when a record was written."""
    record = await _read_record(db)
    key = _key(row.provider_slug, row.name)
    if record.imported.get(key) != row.id:
        return False
    del record.imported[key]
    record.deleted.add(key)
    await _write_record(db, record, clock=clock)
    return True


async def import_env_credentials(
    maker: async_sessionmaker[AsyncSession],
    master: MasterKey,
    *,
    clock: Clock,
    allow_update: bool,
    environ: Mapping[str, str] | None = None,
    env_file: Path | None = None,
) -> list[EnvImportResult]:
    results = await import_env_provider_settings(
        maker, clock=clock, allow_update=allow_update, environ=environ, env_file=env_file
    )
    variables = collect_env_credentials(os.environ if environ is None else environ, env_file)
    if not variables:
        _log_results(results)
        return results
    async with maker() as db, write_tx(db):
        known = await known_provider_slugs(db)
        record = await _read_record(db)
        before = record.value()
        for variable in sorted(variables):
            split = _split(variable)
            if split is None:
                results.append(
                    EnvImportResult(variable, None, None, "invalid", "expected __<PROVIDER>__<NAME>")
                )
                continue
            provider, name = split
            if known is not None and provider not in known and provider.replace("_", "-") in known:
                provider = provider.replace("_", "-")
            if not SLUG_RE.fullmatch(provider) or (known is not None and provider not in known):
                results.append(EnvImportResult(variable, provider, name, "invalid", "unknown provider"))
                continue
            if not creds.NAME_RE.fullmatch(name):
                results.append(
                    EnvImportResult(variable, provider, name, "invalid", "invalid credential name")
                )
                continue
            try:
                secret = creds.validate_secret(variables[variable])
            except creds.SecretFormatError as exc:
                results.append(EnvImportResult(variable, provider, name, "invalid", str(exc)))
                continue
            existing = (
                await db.execute(
                    select(Credential).where(Credential.provider_slug == provider, Credential.name == name)
                )
            ).scalar_one_or_none()
            key = _key(provider, name)
            if existing is not None:
                record.imported[key] = existing.id  # adopt: a later delete must stick too
                record.deleted.discard(key)
            elif key in record.deleted:
                results.append(
                    EnvImportResult(
                        variable,
                        provider,
                        name,
                        "deleted",
                        "the credential was deleted by the owner; not re-imported (remove the variable, "
                        "or add the credential again to manage it)",
                    )
                )
                continue
            if existing is None:
                row = creds.new_credential(
                    master, provider_slug=provider, name=name, secret=secret, clock=clock
                )
                await creds.add_credential(db, row)
                record.imported[key] = row.id
                await record_audit(
                    db,
                    SYSTEM,
                    "credential.env_import",
                    "credential",
                    row.id,
                    clock=clock,
                    details={"provider_slug": provider, "name": name, "fingerprint": row.secret_fingerprint},
                )
                results.append(EnvImportResult(variable, provider, name, "created"))
            elif existing.secret_fingerprint == secret_fingerprint(master, secret):
                results.append(EnvImportResult(variable, provider, name, "unchanged"))
            elif allow_update:
                creds.replace_secret(master, existing, secret, clock=clock)
                await record_audit(
                    db,
                    SYSTEM,
                    "credential.env_import_update",
                    "credential",
                    existing.id,
                    clock=clock,
                    details={
                        "provider_slug": provider,
                        "name": name,
                        "secret_version": existing.secret_version,
                    },
                )
                results.append(EnvImportResult(variable, provider, name, "updated"))
            else:
                results.append(
                    EnvImportResult(
                        variable, provider, name, "conflict", "stored secret differs; not overwritten"
                    )
                )
        if record.value() != before:
            await _write_record(db, record, clock=clock)
    _log_results(results)
    return results


def _log_results(results: list[EnvImportResult]) -> None:
    for result in results:
        kind = "provider setting" if result.variable.startswith(PROVIDER_PREFIX) else "credential"
        if result.outcome in ("conflict", "invalid", "deleted"):
            log.warning(
                "env %s %s skipped: %s", kind, result.variable, result.reason, extra={"event": "env_import"}
            )
        elif result.outcome in ("created", "updated"):
            log.info("env %s %s %s", kind, result.variable, result.outcome, extra={"event": "env_import"})


async def import_env_provider_settings(
    maker: async_sessionmaker[AsyncSession],
    *,
    clock: Clock,
    allow_update: bool,
    environ: Mapping[str, str] | None = None,
    env_file: Path | None = None,
) -> list[EnvImportResult]:
    """``KEYLADDER_PROVIDER__<SLUG>__<VARIABLE>`` → ``provider_configs.settings.<variable>`` (see module
    docstring). The write goes through ``upsert_provider_config`` (same validation as the admin API; it
    bumps the config version, so every process sees the change on its next request)."""
    from keyladder.catalog.egress import valid_variable_value
    from keyladder.db.models import ProviderConfig
    from keyladder.services.providers import ProviderConfigError, try_load_profiles, upsert_provider_config

    variables = collect_env_credentials(os.environ if environ is None else environ, env_file, PROVIDER_PREFIX)
    results: list[EnvImportResult] = []
    if not variables:
        return results
    profiles = {p.slug: p for p in try_load_profiles()[0]}
    async with maker() as db, write_tx(db):
        for variable in sorted(variables):
            split = _split(variable, PROVIDER_PREFIX)
            if split is None:
                results.append(
                    EnvImportResult(variable, None, None, "invalid", "expected __<SLUG>__<VARIABLE>")
                )
                continue
            slug, name = split
            if slug not in profiles and slug.replace("_", "-") in profiles:
                slug = slug.replace("_", "-")
            profile = profiles.get(slug)
            if profile is None:
                results.append(EnvImportResult(variable, slug, name, "invalid", "unknown provider"))
                continue
            if name not in profile.base_url_variables:
                declared = ", ".join(profile.base_url_variables) or "none"
                results.append(
                    EnvImportResult(
                        variable, slug, name, "invalid", f"not a base URL variable of {slug} ({declared})"
                    )
                )
                continue
            value = variables[variable].strip()
            if not valid_variable_value(value):
                results.append(
                    EnvImportResult(
                        variable, slug, name, "invalid", "value must be 1-64 letters, digits, '_' or '-'"
                    )
                )
                continue
            row = (
                await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == slug))
            ).scalar_one_or_none()
            settings = dict(row.settings or {}) if row is not None else {}
            current = settings.get(name)
            if current == value:
                results.append(EnvImportResult(variable, slug, name, "unchanged"))
                continue
            if current is not None and not allow_update:
                results.append(
                    EnvImportResult(variable, slug, name, "conflict", "stored value differs; not overwritten")
                )
                continue
            settings[name] = value
            try:
                await upsert_provider_config(db, slug, {"settings": settings}, clock=clock)
            except ProviderConfigError as exc:
                results.append(EnvImportResult(variable, slug, name, "invalid", str(exc)))
                continue
            outcome: Outcome = "created" if current is None else "updated"
            await record_audit(
                db,
                SYSTEM,
                "provider.env_import",
                "provider",
                slug,
                clock=clock,
                details={"setting": name, "from": current, "to": value},
            )
            results.append(EnvImportResult(variable, slug, name, outcome))
    return results
