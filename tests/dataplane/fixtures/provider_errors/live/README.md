# Live provider error bodies (2026-11-30)

These responses were **captured live on 2026-11-30** during owner-authorized validation of Keyladder against
real provider APIs (the owner's own free-tier keys; see `docs/live-validation-results.md`). Each file is
`{"status": <int>, "headers": {...}, "body": <json>}` exactly as the provider returned it, reduced to the
`content-type` header. They were checked before being committed: they contain no keys, tokens, account ids
or other personal data.

| File | What happened |
|---|---|
| `gemini_404_not_available_to_new_users.json` | `gemini-2.5-flash` on a new Google project. Note the JSON **list** wrapper `[{"error": …}]`. |
| `gemini_503_high_demand.json` | Transient "high demand" overload (also list-wrapped). |
| `groq_404_decommissioned_model.json` | A decommissioned model id (`llama-3.3-70b-versatile`). |
| `huggingface_402_prepaid_credits_required.json` | Inference Providers on a free account: pre-paid credits required. |
| `cerebras_401_wrong_api_key.json` | A key that Cerebras no longer accepts (free access now needs a card). |

`tests/dataplane/test_live_error_fixtures.py` pins their classification.
