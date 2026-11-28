# Provider error bodies

Provenance (honest): no provider endpoint is reachable from the build environment, so these bodies were
**not captured live**. They reproduce the documented/observed shapes (Google `google.rpc` error details,
OpenRouter `metadata`, OpenAI error objects) as used by an independent review's reproduction scripts.
Replace them with real captures when a live check is run;
each file name says provider, status and situation. Format: {"status": <int>, "body": <json>}.
