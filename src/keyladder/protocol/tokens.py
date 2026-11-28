"""Conservative token estimation (no tokenizer dependency).

The estimate is deliberately an *upper-bound-leaning* heuristic, used for admission reservations, context
window filtering and cost ceilings. It is never reported as observed usage.

Heuristic (documented in docs/routing.md):

* text: ``ceil(utf8_bytes / 3)`` tokens. Typical BPE tokenizers average ~4 bytes per token for English
  prose and ~3 for code; CJK characters are 3 UTF-8 bytes and usually ~1 token. Dividing by 3 therefore
  overestimates ordinary text by ~25-35% and is close for code/CJK. Pathological inputs (random base64,
  rare scripts) can still exceed the estimate; provider-reported usage always wins at settlement.
* per message overhead: 4 tokens; per request overhead: 8 tokens.
* image parts: a flat 2000 tokens each (high-detail images on several providers cost 1-1.6k tokens).
* tool definitions and JSON schemas: the compact JSON serialisation is counted as text.
"""

from __future__ import annotations

import json
import math
from typing import Any

BYTES_PER_TOKEN = 3
MESSAGE_OVERHEAD_TOKENS = 4
REQUEST_OVERHEAD_TOKENS = 8
IMAGE_TOKENS = 2000


def estimate_text_tokens(text: str) -> int:
    """Upper-bound-leaning token estimate for a piece of text (0 for empty text)."""
    if not text:
        return 0
    return math.ceil(len(text.encode("utf-8")) / BYTES_PER_TOKEN)


def estimate_json_tokens(value: Any) -> int:
    """Estimate tokens for a JSON-serialisable value (tool schemas, tool arguments)."""
    if value is None:
        return 0
    return estimate_text_tokens(json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str))
