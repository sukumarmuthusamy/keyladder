# API compatibility

This page describes what the protocol layer (`keyladder.protocol`) accepts. The rule throughout:
**anything not listed as supported is rejected explicitly**. Keyladder never silently ignores a
field that changes semantics.

## `POST /v1/chat/completions` (OpenAI Chat Completions)

### Request fields

| Field | Status |
|---|---|
| `model` | Supported: an alias, `model_id` or `provider/model_id`. See routing.md. |
| `messages` | Supported, at least one. Roles: `system`, `developer`, `user`, `assistant`, `tool`. |
| message `content` | A string or a **non-empty** list of parts. `text` parts are supported. `image_url` parts (`url`, `detail`) are supported in user messages, with `https:` or `data:` URLs only. Other part types (`input_audio`, `file`, `refusal`, ...) return `unsupported_feature`. |
| message `name` | 1–64 characters with no whitespace and none of `<\|\\/>` (OpenAI's rule; dots and unicode are allowed). Dropped for providers that reject it (Groq), recorded as an adjustment. |
| assistant `tool_calls` | Supported (`id`, `type: function`, `function.name`, `function.arguments`). |
| tool `tool_call_id` | Must reference a tool call issued by an earlier assistant message. |
| legacy `role: function` / `function_call` / `functions` | Rejected. |
| `tools` | Function tools with `name` (`[A-Za-z0-9_.-]{1,64}`, unique), `description`, `parameters` (JSON Schema) and `strict`. |
| `tool_choice` | `none`, `auto`, `required`, or `{type: function, function: {name}}` (the name must exist). |
| `parallel_tool_calls` | Supported; requires `tools`. |
| `response_format` | `text`, `json_object`, or `json_schema` (`name`, `schema` required, `strict`, `description`). |
| `stream`, `stream_options.include_usage` | Supported. `stream_options` requires `stream: true`. |
| `max_tokens`, `max_completion_tokens` | Supported. `max_completion_tokens` wins. Renamed per provider. |
| `temperature` (0–2), `top_p` (0–1), `stop` (up to 4), `seed`, `presence_penalty`, `frequency_penalty`, `logprobs`, `top_logprobs` (0–20), `user`, `metadata` (up to 16 pairs) | Supported. Provider profiles may drop or refuse some; see providers.md. |
| `reasoning_effort` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`. Any value other than `none` requires the `reasoning` capability. |
| `n` | Only `1`. Anything else returns `unsupported_parameter`. |
| `top_logprobs` | Requires `logprobs: true`. |
| a trailing assistant message (prefill) | Requires the `assistant_prefill` capability. This is documented for native Anthropic only, so OpenAI-shaped hosts are not planned for it by default. |
| `keyladder` | Keyladder extension, narrowing overrides only: `{provider, max_attempts (1-10), fallback (false = no fallback), free_only}`. Never forwarded upstream. |
| `logit_bias`, `top_k` | **Passthrough allowlist.** Stored separately and forwarded only to providers whose profile allows them; otherwise dropped, recorded as `dropped_passthrough:<field>`. |
| any other top-level field | Rejected with `unsupported_parameter` naming the field. |
| unknown fields with value `null` | Treated as absent (SDKs send explicit nulls). |

**No type coercion.** Request models are strict: `"stream": "yes"`, `"n": "1"`,
`"temperature": "0.5"` and `"max_tokens": 10.0` are rejected with `invalid_request`. JSON integers are
still accepted where a number is expected.

**Unknown fields inside messages** are rejected with a dotted path, for example `messages[0].zzz`.
Keys with a `null` value, and an empty `annotations` list on assistant messages, are tolerated
because SDKs echo them back.

### Input limits

All limits are configurable through `InputLimits`. The defaults are:

| Limit | Default |
|---|---|
| messages | 2,000 |
| total characters | 4,000,000 |
| tools | 128 |
| schema depth | 24 |
| schema size | 100 KB |
| images | 32 |
| tool calls per message | 128 |

Exceeding a limit returns `request_too_large`, as HTTP 413.

### Responses

* Known fields are type-checked; unknown upstream fields (for example `reasoning_content`) pass
  through.
* A response is treated as `malformed_response` if any of these hold: the JSON is invalid, `choices`
  is missing or empty, a choice has no `message`, or a field has the wrong type.
* A body with a top-level `error` object, or `finish_reason: "error"`, is a failure even if it also
  has `choices`.
* Non-standard finish reasons are normalized and the normalization is recorded:
  * `eos`, `end_turn` and `stop_sequence` become `stop`;
  * `max_tokens` and `model_length` become `length`;
  * `tool_use` becomes `tool_calls`;
  * `safety` becomes `content_filter`;
  * any other value becomes `null`, recorded as `finish_reason_unknown:<raw>`. It is never reported as
    a normal `stop`.

### Streaming

* The SSE decoder accepts any byte fragmentation, CRLF/LF/CR line endings, multi-line data,
  comments/keepalives, `event:`, `id:` and `retry:` fields, a BOM, and partial UTF-8.
* Tool-call deltas are merged by `index`, with stream-level normalization: a delta with a missing
  `index`, or a reused index carrying a new `id` or function `name`, starts a new call. The first `id`
  and `name` win, and `arguments` fragments are concatenated.
* Reasoning deltas (`reasoning_content`, `reasoning`, or any other non-empty delta field) count as
  output and are forwarded as they arrive.
* A stream consisting only of `[DONE]` (no role, content or finish reason) is a failure
  (`upstream_unavailable`) and falls back. It is never treated as an empty success.
* Content-free chunks (role-only, or empty content) are never forwarded on their own. Their role is
  merged into the first chunk with output. A stream counts as committed only once a chunk with
  output is forwarded, so an upstream error before that still falls back to the next candidate.
* Keyladder always requests upstream usage when the provider supports it, for accounting.
* When the client set `include_usage`, it gets a final chunk with `choices: []` and `usage`. This chunk
  is synthesized, with estimated usage, if the upstream sent none.
* When the client did not set `include_usage`, the usage-only chunk is swallowed and `usage` is
  removed from content chunks.
* The stream is complete on `[DONE]`. A `finish_reason` followed by EOF is also accepted.
* EOF without either is `upstream_unavailable` before any output (falls back) and
  `stream_interrupted` after output.
* An `{"error": ...}` chunk in the stream (OpenRouter mid-stream errors) is classified like an HTTP
  error before output, and is `stream_interrupted` after output.
* A pre-commit `malformed_response` falls back to the next candidate. Architecture §6 says
  "non-streaming only"; we read that as "nothing visible to the client yet".
* Leaving the stream early closes the upstream connection.

## `POST /v1/messages` (Anthropic Messages)

Requests are translated to the internal OpenAI shape (`anthropic_to_internal`) and responses and
streams are translated back. Tool ids (`toolu_…` / `call_…`) are preserved in both directions.

### Request fields

| Field | Status |
|---|---|
| `model`, `max_tokens` (required, at least 1), `messages` | Supported. |
| `system` | A string or text blocks. Blocks are joined with a blank line into one system string, because several OpenAI-compatible hosts reject array system content. |
| user content | `text`; `image` (`base64` jpeg/png/gif/webp, or an `https:` `url`); `tool_result` (string or text blocks, `is_error`). |
| assistant content | `text`, `tool_use` (`id`, `name`, `input`). |
| `tools` | Client tools (`name`, `description`, `input_schema`, `type: custom`). |
| `tool_choice` | `auto`, `any` (becomes `required`), `tool` (becomes a named function), `none`. `disable_parallel_tool_use` becomes `parallel_tool_calls: false`. |
| `stop_sequences`, `temperature` (0–1), `top_p`, `stream`, `metadata.user_id` | Supported. `metadata.user_id` becomes `user`. |
| `top_k` | Carried as passthrough; forwarded to providers that allow it, otherwise dropped and recorded. |
| `cache_control` (on blocks and tools) | **Ignored**, and reported as ignored. It only affects cost, never semantics. |
| `null`-valued keys inside blocks; `caller: {"type": "direct"}` on `tool_use` | Tolerated, because SDKs echo them. |
| `thinking`, `mcp_servers`, `container`, `service_tier`, any other top-level field | Rejected with `unsupported_parameter`. |
| server tools (`type` other than `custom`, for example `web_search_*`) | Rejected with `unsupported_feature`. |
| `document`, `thinking`, `redacted_thinking`, `search_result` and server-tool blocks | Rejected with `unsupported_feature`. |
| images inside `tool_result`; non-direct `caller` | Rejected with `unsupported_feature`. |

### Translation notes

* A user message containing `tool_result` blocks becomes one `tool` message per result, in order,
  followed by a user message with the remaining blocks.
* `is_error: true` is represented as a `[tool error] ` prefix, because OpenAI tool messages have no
  error flag.
* The same translation applies whichever provider the request is routed to.

### Responses

* `stop_reason` is mapped from the internal finish reason:

  | Internal finish reason | `stop_reason` |
  |---|---|
  | `stop` | `end_turn` |
  | `length` | `max_tokens` |
  | `tool_calls` | `tool_use` |
  | `content_filter` | `refusal` |

* A matched stop sequence cannot be told apart from a natural stop on OpenAI-shaped upstreams. In
  that case the response has `end_turn` and `stop_sequence: null`.
* If an upstream produced tool arguments that are not a JSON object, translation fails explicitly
  (502 `translation_failed`). Keyladder does not invent an `input` value.
* `usage.input_tokens` and `usage.output_tokens` come from the internal usage.

### Streaming

* Events: `message_start`, then content blocks with sequential indices in order of first appearance
  (text and multiple tool calls may interleave), with `text_delta` and `input_json_delta` deltas,
  then `content_block_stop`, then `message_delta` (stop reason and cumulative usage), then
  `message_stop`.
* `ping` and `error` events are produced by the gateway.
* Tool arguments are streamed live by default. If an upstream interleaves argument fragments of
  parallel tool calls, the live translator raises an error. The `buffered` tool mode emits every
  tool block at the end and is valid for any interleaving.
* In both modes, a tool call whose accumulated arguments are not a JSON object fails explicitly
  (`translation_failed`, surfaced as an `error` event). Clients never receive unusable `input`.

## Native Anthropic adapter (upstream direction)

When a request is routed to the `anthropic` provider, the internal request is translated to a
Messages request.

* System and developer messages are hoisted into the system prompt.
* Consecutive messages with the same role are merged.
* Tool messages become `tool_result` blocks placed first in their user message.

Anthropic stream events are translated back to OpenAI chunks. An in-stream `error` event, for
example `overloaded_error`, is classified with the same mapping as HTTP errors.

## `GET /v1/models`, `POST /v1/embeddings`

* Model listing is parsed from the OpenAI shape, plus OpenRouter's `context_length`, `pricing` and
  `supported_parameters` when present, and from Anthropic's paginated shape.
* Embeddings are a passthrough for profiles with `supports_embeddings`: `input` as a string, a list of
  strings or a list of token arrays, plus `encoding_format`, `dimensions` and `user`.
