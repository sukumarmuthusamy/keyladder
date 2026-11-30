# Provider error bodies

Provenance (honest): the bodies in this directory were **not captured live** (no provider endpoint was
reachable from the build environment when they were written). Real captures from the 2026-11-30
owner-authorized live validation are in [`live/`](live/README.md); prefer those where they overlap. They reproduce the documented/observed shapes (Google `google.rpc` error details,
OpenRouter `metadata`, OpenAI error objects) as used by an independent review's reproduction scripts.
Replace them with real captures when a live check is run;
each file name says provider, status and situation. Format: {"status": <int>, "body": <json>}.
