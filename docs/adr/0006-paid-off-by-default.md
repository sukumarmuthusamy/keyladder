# ADR 0006: Paid usage is off by default

Status: accepted (2026-11-26)

## Decision
A model counts as paid unless it is marked free. A paid deployment is usable only when the gateway
setting `paid_usage_enabled` is on, the credential has `paid_allowed`, and pricing is known so a
maximum cost can be reserved. If a request had a free candidate, the route must also set
`allow_paid_fallback` before a paid model can serve it. Unknown price on a paid path is a denial.

## Consequences
"Free" is a time-sensitive provider offer, so free-tier flags are dated and editable. A gateway
spending limit bounds what Keyladder admits; it is not a guarantee about the provider's invoice
(timeouts can still be billed, and traffic outside the gateway is invisible).
