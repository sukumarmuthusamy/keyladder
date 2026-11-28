"""Regression tests for review findings in the protocol layer."""

from __future__ import annotations

import time

import pytest

from keyladder.protocol.sse import SSEDecoder, SSEError, decode_all

# ---------------------------------------------------------------- H6 / L15: linear SSE decoding


def _feed_chunks(dec: SSEDecoder, data: bytes, size: int = 16384) -> int:
    n = 0
    for i in range(0, len(data), size):
        n += len(dec.feed(data[i : i + size]))
    return n


def test_h6_long_single_line_is_linear() -> None:
    line = b"data: " + b"x" * (4 * 1024 * 1024 - 64) + b"\n\n"
    dec = SSEDecoder()
    t = time.perf_counter()
    assert _feed_chunks(dec, line) == 1
    assert time.perf_counter() - t < 0.5  # old decoder: ~42 s (quadratic rescans)


def test_h6_throughput_for_normal_events() -> None:
    ev = b'data: {"choices":[{"delta":{"content":"' + b"y" * 1000 + b'"}}]}\n\n'
    body = ev * 8000  # ~8 MB
    dec = SSEDecoder()
    t = time.perf_counter()
    assert _feed_chunks(dec, body) == 8000
    elapsed = time.perf_counter() - t
    assert len(body) / elapsed > 20e6  # measured ~100 MB/s; bound leaves CI headroom


def test_h6_limit_enforced_in_small_chunks_before_overbuffering() -> None:
    limit = 64 * 1024
    dec = SSEDecoder(max_event_bytes=limit)
    fed = 0
    with pytest.raises(SSEError):
        for _ in range(10_000):
            dec.feed(b"data: " + b"z" * 1018 if fed == 0 else b"z" * 1024)
            fed += 1024
    assert fed <= limit + 2048  # raised within one chunk of the limit, not after buffering everything


def test_l15_limit_counts_utf8_bytes_not_characters() -> None:
    dec = SSEDecoder(max_event_bytes=1000)
    with pytest.raises(SSEError):
        dec.feed(("data: " + "😀" * 300 + "\n").encode())  # 300 chars, 1200 bytes
    ok = SSEDecoder(max_event_bytes=1000)
    assert ok.feed(("data: " + "😀" * 200 + "\n\n").encode())[0].data == "😀" * 200


def test_m1_retry_field_hostile_values_never_raise() -> None:
    for raw in (b"retry: \xc2\xb2\n", b"retry: " + b"9" * 5000 + b"\n", b"retry: -1\n", b"retry: 1e9\n"):
        evs = decode_all([raw + b"data: x\n\n"])
        assert evs[0].data == "x" and evs[0].retry is None
    assert decode_all([b"retry: 1500\ndata: y\n\n"])[0].retry == 1500


# ---------------------------------------------------------------- L5: strict request coercion

from keyladder.protocol.errors import ProtocolError  # noqa: E402
from keyladder.protocol.openai_chat import parse_chat_request  # noqa: E402

BASE = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize(
    "extra",
    [
        {"stream": "yes"},
        {"n": "1"},
        {"temperature": "0.5"},
        {"logprobs": "on"},
        {"max_tokens": 10.0},
        {"messages": [{"role": "user", "content": []}]},
        {"messages": [{"role": "user", "content": "x", "name": "has spaces"}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": "file:///etc/passwd"}}],
                }
            ]
        },
        {
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://x/y.png"}}]}
            ]
        },
        {"top_logprobs": 2},
    ],
)
def test_l5_lax_values_rejected(extra) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ProtocolError):
        parse_chat_request({**BASE, **extra})


def test_l5_valid_values_still_accepted() -> None:
    req = parse_chat_request(
        {
            **BASE,
            "temperature": 1,
            "max_tokens": 10,
            "logprobs": True,
            "top_logprobs": 2,
            "messages": [
                {
                    "role": "user",
                    "name": "bob_1",
                    "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}],
                }
            ],
        }
    )
    assert req.temperature == 1.0
