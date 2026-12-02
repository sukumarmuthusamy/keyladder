# ADR 0010: Route drafts, gated publishing and the agent presets

Status: accepted (2026-11-30); amended 2026-12-02 (every check required unless waived)

## Context
A route change took effect the moment it was saved: `PATCH /admin/api/routes/{id}` with a new `config`
created a version and made it current. Rollback existed, but there was no way to prepare a change without
affecting traffic, to see it next to the live configuration, or to dry-run it before it went live. The
blueprint (FR-04, Routing Studio) asks for drafts, a compare view, and a publish step that needs a comment
and passing synthetic checks. The fresh-eyes review (M1) also found that the simulator could not evaluate
an unsaved configuration, and (m14) that the blueprint's "deep" and "exact" profiles had no presets.

## Decision
- **Drafts.** `routes` gains `draft_config`, `draft_comment`, `draft_updated_at` and `draft_base_version`
  (migration 0006). `PUT /routes/{id}/draft` saves one after structural checks only (JSON object, size,
  depth), so work in progress can be saved before it validates; the response reports whether it would.
  The draft columns are volatile for the configuration-version cache (ADR 0009): saving or discarding a
  draft never bumps `config_state.version`, and the snapshot never reads them. A draft is *stale* when the
  published version changed after it was started (rollback, apply, another publish).
- **Publishing.** `POST /routes/{id}/publish` requires a non-empty comment. It validates the draft fully,
  then runs a synthetic check set through the simulator's planning path (same snapshot, same
  `prepare_routing`/`plan()`): plain chat, tool calling, strict JSON schema and streaming chat, each a real
  chat-completions body. Publishing passes only when **every** check finds an eligible candidate, except
  the checks the publisher names in `waive`; at least one check must stay required and pass. Every check is
  reported with its eligible candidates or a summary of rejection reason codes, `422
  publish_checks_failed` carries all of them, and the audit entry records the waived checks. The first
  version of this decision passed a draft when *any* check passed. The owner chose the stricter rule on
  2026-12-02: a draft that quietly loses tool calling or strict JSON is a regression for the clients that
  rely on it, and it should take a deliberate, recorded choice to publish one. The waiver exists because
  many valid routes are narrow on purpose (a text-only free ladder has no tool-capable model), and without
  it they could only be published from the command line. A draft that routes nothing at all is refused
  whatever is waived. Checks judge the configuration, not the moment: cooldowns, open
  circuits, exhausted limits and the kill switch are ignored, and so are project-scoped credential
  restrictions unless the caller names a `project_id`. Admission is not checked (limits are transient). The
  publish creates a new immutable version, makes it current, clears the draft and bumps the configuration
  version in one transaction, under a row lock on PostgreSQL.
- **Dry run.** `POST /simulate` accepts `route_config`, which replaces (or adds) the route named by `model`
  in the snapshot for that call only. It is validated like a publish and never stored.
- **Direct paths stay.** `POST /routes` (a new name has no traffic yet), `PATCH /routes/{id}` with
  `config`, and `keyladder apply` / `POST /config/import` still publish directly, with schema validation
  but without the synthetic checks. `apply` is config-as-code: the review happens where the file lives,
  and a CI pipeline must be able to converge a gateway without an interactive step. Keeping `PATCH` keeps
  existing scripts and tests working. Apply leaves a pending dashboard draft alone (it shows as stale), and
  `export` writes published configurations only.
- **Dashboard.** The Routes page edits drafts, shows the published configuration next to the draft with a
  key-sorted line diff, has "Simulate draft" and "Publish…" (comment required; failing checks are listed),
  and keeps the versions drawer with rollback.
- **Presets.** Two built-in presets are added, named like the existing one-word presets (`auto`, `free`,
  `fast`, `cheap`, `reliable`) rather than the blueprint's `agent-*` profile names: `reasoning` (requires
  the `reasoning` capability) and `exact` (requires documented `json_schema` and rejects unknown
  capability states, so it never falls back to a model without it). They use a new route filter,
  `filters.require_capabilities`. The blueprint's `agent-fast` and `agent-balanced` map to `fast` and
  `auto`.

## Consequences
Owners can stage and dry-run a change without risk, and a publish that would route nothing is caught
before it reaches clients. The guarantee is only as strong as the path used: scripts that `PATCH` or
`apply` bypass the synthetic checks by design, which is documented in `docs/api.md` and
`docs/configuration.md`. A route that cannot serve some request shapes publishes only with those checks waived,
by name, in the audit log. Each response carries `x-keyladder-route-version`, so
clients and traces show which published version served a request.
