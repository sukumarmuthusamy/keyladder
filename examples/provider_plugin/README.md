# Example Keyladder provider plugin (`example_echo`)

A minimal, installable third-party adapter. It echoes the last user message and never touches the
network, so it is safe to try.

## How plugins work

* Keyladder discovers adapters through the Python entry-point group **`keyladder.providers`**.
  The entry-point *name* is the `adapter_type` (here `example_echo`); the *value* is a factory called
  as `factory(profile: ProviderProfile, client: httpx.AsyncClient) -> ProviderAdapter`.
* The adapter must implement the `keyladder.providers.base.ProviderAdapter` protocol: `profile`,
  `chat()`, `chat_stream()` (an async context manager + async iterator of chunks with a `summary`),
  `list_models()` and `check_credential()`. Raise `keyladder.providers.base.UpstreamError` with an
  `ErrorClass` for failures so the gateway's fallback policy works.
* Plugins are **only loaded when the owner enables them** (a settings flag; optionally an allowlist of
  entry-point names). They can never replace a built-in adapter type (`openai_compat`, `anthropic`,
  `mock`): name collisions are refused.

## Trust implications (read before enabling)

A plugin is arbitrary Python code running inside the gateway process. It receives the **decrypted
provider secret** for every credential routed to it, and it can read process memory and the database
file. Install only plugins you would trust with every secret in the vault, pin their versions, and
review their code. Keyladder isolates nothing here.

## Try it

```bash
uv pip install -e examples/provider_plugin
python - <<'PY'
from keyladder.providers.registry import AdapterRegistry
reg = AdapterRegistry()
print(reg.load_plugins(enable_plugins=True))   # loaded=['example_echo']
PY
```

Then create a provider whose profile has `adapter_type: example_echo`.
