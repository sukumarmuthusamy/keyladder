# ADR 0011: "Verified upstream" versus "verified on this install"

Status: accepted (2026-11-30). Amends [ADR 0005](0005-capability-states.md): replaces its sentence "A
shipped catalog can never claim `verified`; only probes run by the owner can."

## Context
ADR 0005 reserved `verified` for probes run by the owner of an installation. Since the 2026-11-30 live
validation, the bundled catalog (`src/keyladder/catalog/models.yaml`) ships `verified` for a few
capabilities. These are the capabilities that a `keyladder live-check --probe` run by the maintainers, with
their own provider accounts, confirmed through gateway requests on that date
([live-validation-results.md](../live-validation-results.md)). That contradicts ADR 0005. A new user also
sees "verified" for checks made with someone else's key, on someone else's account, on a past date. The
fresh-eyes review recorded this as finding m5.

Both kinds of evidence are useful, and both are better than `documented`: a real request went through the
real API. They are different claims, though, and must not be confused.

## Decision
`verified` keeps one meaning: **a recorded live probe passed**. Where and when it passed is part of the
state and is always recorded with it:

| Evidence | `state` | `source` | `checked_at` | Written by |
|---|---|---|---|---|
| Verified upstream by the maintainers | `verified` | `catalog:live_probe` | the catalog's `live_probe` date | catalog sync, from `models.yaml` |
| Verified on this install | `verified` | `live_probe` | when the probe ran | `keyladder live-check --probe` or `POST /admin/api/models/{id}/probe` (audited) |

Rules:

1. The catalog may ship `verified` only on a model that carries a `live_probe: YYYY-MM-DD` date, and only
   for capabilities a live probe confirmed on that date. The loader refuses `verified` without the date
   (`catalog/registry.py`). Everything else in the catalog stays at most `documented`.
2. Catalog sync records those states with source `catalog:live_probe` and the probe date, never with the
   owner's probe source. A probe on this install overwrites them with source `live_probe` and its own time,
   so the two can always be told apart (`capabilities.<name>.source` in `GET /admin/api/models`).
3. Routing treats both as `verified`. Strict mode (`unknown_capability_policy=reject`) is unchanged. An
   upstream verification is evidence about the provider's model and API, not about the owner's account,
   region or plan. A plain probe run skips every capability that is already `verified`, including the
   catalog's. Owners who need install-specific evidence re-probe: `keyladder live-check --probe --reprobe`
   or "Re-check verified results" in the dashboard.
4. Documentation and UI text that says "verified" must say which kind when it matters ("verified by the
   maintainers on DATE" versus "verified on this install"). The catalog's honesty note says so too.

## Consequences
- A fresh install can route a capability the maintainers saw working, without each owner spending probe
  calls first. The date makes the age of the evidence visible.
- The claim stays honest: nothing presents a maintainer probe as a probe of the owner's own key.
- Stale upstream verifications are possible (providers change models). They decay like any dated fact:
  the next catalog refresh re-probes or downgrades them, and owners can re-probe at any time.
- ADR 0005 stays in force for everything else (the five states, deriving required capabilities, filtering
  before ranking, and recording every rejection).
