# ADR 0007: Envelope encryption for provider credentials

Status: accepted (2026-11-26)

## Decision
Each secret gets a random 256-bit data key; the secret is encrypted with AES-256-GCM and the data
key is wrapped by the master key (also AES-256-GCM) with a key id. Associated data binds the
credential id, provider and secret version so ciphertexts cannot be swapped between rows. The
master key comes from `KEYLADDER_MASTER_KEY` or a generated `data/master.key` (mode 0600).
Rotation re-wraps data keys in one transaction after a decrypt self-test.

## Consequences
A stolen database alone does not reveal provider keys. A compromised running gateway does; that
residual risk is documented. Losing the master key makes stored credentials unrecoverable, so the
first run tells the user to back it up.
