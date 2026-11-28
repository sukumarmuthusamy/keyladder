"""Envelope encryption, passwords, virtual key format, redaction, throttle."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from io import StringIO

import pytest
from argon2 import PasswordHasher

from keyladder.clock import FakeClock
from keyladder.security import passwords
from keyladder.security.crypto import (
    MasterKey,
    MasterKeyError,
    SecretDecryptError,
    decrypt_secret,
    encrypt_secret,
    make_canary,
    rewrap_secret,
    secret_fingerprint,
    secret_hint,
    verify_canary,
)
from keyladder.security.redaction import REDACTED, RedactingFilter, redact_for_storage, redact_secrets
from keyladder.security.throttle import LoginThrottle
from keyladder.security.virtual_keys import TOKEN_LENGTH, generate_token, masked, parse_public_id

SECRET = "sk-proj-THISISASECRET1234567890abcdef"


def enc(master: MasterKey, cid: str = "C1", slug: str = "openai", version: int = 1):  # type: ignore[no-untyped-def]
    return encrypt_secret(master, SECRET, credential_id=cid, provider_slug=slug, version=version)


class TestEnvelope:
    def test_round_trip(self) -> None:
        master = MasterKey.generate()
        sealed = enc(master)
        assert SECRET.encode() not in sealed.ciphertext
        assert sealed.kek_id == master.kek_id
        assert decrypt_secret(master, sealed, credential_id="C1", provider_slug="openai", version=1) == SECRET

    def test_fresh_dek_and_nonce_each_time(self) -> None:
        master = MasterKey.generate()
        a, b = enc(master), enc(master)
        assert a.ciphertext != b.ciphertext and a.nonce != b.nonce and a.wrapped_dek != b.wrapped_dek

    @pytest.mark.parametrize("binding", [{"credential_id": "C2"}, {"provider_slug": "groq"}, {"version": 2}])
    def test_aad_binds_row(self, binding: dict[str, object]) -> None:
        master = MasterKey.generate()
        sealed = enc(master)
        args = {"credential_id": "C1", "provider_slug": "openai", "version": 1, **binding}
        with pytest.raises(SecretDecryptError):
            decrypt_secret(master, sealed, **args)  # type: ignore[arg-type]

    def test_tampered_ciphertext(self) -> None:
        master = MasterKey.generate()
        sealed = enc(master)
        flipped = bytes([sealed.ciphertext[0] ^ 1]) + sealed.ciphertext[1:]
        with pytest.raises(SecretDecryptError):
            decrypt_secret(
                master,
                replace(sealed, ciphertext=flipped),
                credential_id="C1",
                provider_slug="openai",
                version=1,
            )

    def test_wrong_master_key(self) -> None:
        sealed = enc(MasterKey.generate())
        with pytest.raises(SecretDecryptError, match="master key id"):
            decrypt_secret(
                MasterKey.generate(), sealed, credential_id="C1", provider_slug="openai", version=1
            )
        forged = replace(sealed, kek_id=MasterKey.generate().kek_id)
        other = MasterKey.generate()
        forged = replace(sealed, kek_id=other.kek_id)
        with pytest.raises(SecretDecryptError, match="unwrapped"):
            decrypt_secret(other, forged, credential_id="C1", provider_slug="openai", version=1)

    def test_rewrap(self) -> None:
        old, new = MasterKey.generate(), MasterKey.generate()
        sealed = enc(old)
        moved = rewrap_secret(old, new, sealed, credential_id="C1", version=1)
        assert moved.ciphertext == sealed.ciphertext and moved.kek_id == new.kek_id
        assert decrypt_secret(new, moved, credential_id="C1", provider_slug="openai", version=1) == SECRET
        with pytest.raises(SecretDecryptError):
            decrypt_secret(old, moved, credential_id="C1", provider_slug="openai", version=1)

    def test_canary(self) -> None:
        master = MasterKey.generate()
        ct, nonce = make_canary(master)
        assert verify_canary(master, ct, nonce)
        assert not verify_canary(MasterKey.generate(), ct, nonce)

    def test_master_key_encoding_and_repr(self) -> None:
        master = MasterKey.generate()
        assert MasterKey.from_b64(master.to_b64()) == master
        assert master.to_b64() not in repr(master)
        with pytest.raises(MasterKeyError):
            MasterKey.from_b64("too-short")
        with pytest.raises(MasterKeyError):
            MasterKey.from_b64("!!!not base64!!!")

    def test_fingerprint_and_hint(self) -> None:
        master = MasterKey.generate()
        fp = secret_fingerprint(master, SECRET)
        assert len(fp) == 12 and fp == secret_fingerprint(master, SECRET)
        assert fp != secret_fingerprint(MasterKey.generate(), SECRET)
        assert SECRET[:12] not in fp
        assert secret_hint(SECRET) == SECRET[-4:]
        assert secret_hint("short-secret") == ""


class TestPasswords:
    def test_policy(self) -> None:
        from keyladder.errors import GatewayError

        for bad in ("short", "aaaaaaaaaaaaaaaa", "owner-password"):
            with pytest.raises(GatewayError):
                passwords.validate_password_policy(bad, username="owner-password")
        passwords.validate_password_policy("a decent passphrase", username="owner")

    def test_hash_verify(self) -> None:
        stored = passwords.hash_password("a decent passphrase")
        assert stored.startswith("$argon2id$")
        assert passwords.verify_password(stored, "a decent passphrase").ok
        assert not passwords.verify_password(stored, "wrong passphrase!").ok
        assert not passwords.verify_password("garbage", "x").ok

    def test_rehash_when_parameters_change(self) -> None:
        weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash("a decent passphrase")
        passwords.set_hasher(PasswordHasher(time_cost=2, memory_cost=16, parallelism=1))
        result = passwords.verify_password(weak, "a decent passphrase")
        assert result.ok and result.new_hash is not None and result.new_hash != weak

    def test_production_defaults_are_argon2id_rfc9106(self) -> None:
        default = PasswordHasher()
        assert default.type.name == "ID" and default.memory_cost >= 65536 and default.time_cost >= 3


class TestVirtualKeyFormat:
    def test_format(self) -> None:
        g = generate_token()
        assert len(g.token) == TOKEN_LENGTH == 57
        assert g.token.startswith("kl-") and parse_public_id(g.token) == g.public_id
        assert masked(g.public_id) == f"kl-{g.public_id}-********"
        assert g.token not in masked(g.public_id)

    @pytest.mark.parametrize("bad", ["", "kl-short-x", "sk-" + "a" * 54, "kl-ABCDEFGHIJ-" + "a" * 43])
    def test_malformed(self, bad: str) -> None:
        assert parse_public_id(bad) is None


class TestRedaction:
    @pytest.mark.parametrize(
        "secret",
        [
            "sk-proj-abcdefghijklmnop1234",
            "sk-ant-api03-abcdefghijklmnop",
            "sk-or-v1-0123456789abcdef0123",
            "AIzaSyA1234567890abcdefghijklmnop",
            "gsk_abcdefghijklmnopqrstuv",
            "nvapi-abcdefghijklmnopqrstuv",
            generate_token().token,
        ],
    )
    def test_known_patterns(self, secret: str) -> None:
        text = f'upstream said: invalid key "{secret}" (code 401)'
        out = redact_secrets(text)
        assert secret not in out and REDACTED in out

    def test_bearer_and_assignments(self) -> None:
        out = redact_secrets("Authorization: Bearer abcdefghijklmnop and api_key=hunter2hunter2")
        assert "abcdefghijklmnop" not in out and "hunter2hunter2" not in out

    def test_exact_secret_and_truncation(self) -> None:
        out = redact_for_storage(
            "custom-secret-value appears " + "x" * 600, extra_secrets=["custom-secret-value"]
        )
        assert out is not None and "custom-secret-value" not in out and len(out) <= 500

    def test_log_filter_allowlists_fields_and_scrubs(self) -> None:
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter())
        handler.setFormatter(logging.Formatter("%(message)s %(request_id)s"))
        logger = logging.getLogger("test.redaction")
        logger.addHandler(handler)
        logger.propagate = False
        try:
            logger.warning(
                "key %s failed",
                "sk-proj-abcdefghijklmnop1234",
                extra={"request_id": "r1", "secret": "hunter2hunter2"},
            )
            try:
                raise ValueError("token=sk-proj-abcdefghijklmnop9999")
            except ValueError:
                logger.exception("boom", extra={"request_id": "r2"})
        finally:
            logger.removeHandler(handler)
        output = stream.getvalue()
        assert "sk-proj-abcdefghijklmnop" not in output
        assert "hunter2hunter2" not in output
        assert "r1" in output


class TestThrottle:
    def test_backoff_and_reset(self) -> None:
        clock = FakeClock()
        throttle = LoginThrottle(clock, free_attempts=3, base_delay=1.0)
        for _ in range(3):
            assert throttle.retry_after("owner", "1.2.3.4") == 0
            throttle.record_failure("owner", "1.2.3.4")
        assert throttle.retry_after("owner", "1.2.3.4") == pytest.approx(1.0)
        assert throttle.retry_after("owner", "9.9.9.9") > 0  # per-username
        assert throttle.retry_after("other", "1.2.3.4") > 0  # per-IP
        clock.advance(1.5)
        throttle.record_failure("owner", "1.2.3.4")
        assert throttle.retry_after("owner", "1.2.3.4") == pytest.approx(2.0)
        throttle.record_success("owner", "1.2.3.4")
        assert throttle.retry_after("owner", "1.2.3.4") == 0

    def test_cap_and_forget(self) -> None:
        clock = FakeClock()
        throttle = LoginThrottle(clock, free_attempts=1, base_delay=1.0, max_delay=10.0)
        for _ in range(20):
            throttle.record_failure("u", None)
        assert throttle.retry_after("u", None) <= 10.0
        clock.advance(timedelta(hours=2))
        assert throttle.retry_after("u", None) == 0
