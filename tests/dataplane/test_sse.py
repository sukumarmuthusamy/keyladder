from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from keyladder.protocol.sse import (
    DONE_BYTES,
    SSEDecoder,
    SSEError,
    SSEEvent,
    decode_all,
    encode_comment,
    encode_event,
    encode_json,
)


def test_basic_events_and_done() -> None:
    evs = decode_all([b'data: {"a":1}\n\n', b"event: ping\ndata: x\n\n", DONE_BYTES])
    assert evs[0] == SSEEvent(data='{"a":1}') and evs[0].json() == {"a": 1}
    assert evs[1].event == "ping"
    assert evs[2].is_done


def test_crlf_cr_lf_and_multiline() -> None:
    evs = decode_all([b"data: a\r\ndata: b\r\n\r\ndata: c\rdata: d\r\rdata:e\n\n"])
    assert [e.data for e in evs] == ["a\nb", "c\nd", "e"]


def test_cr_split_across_chunks() -> None:
    dec = SSEDecoder()
    out = dec.feed(b"data: a\r")
    out += dec.feed(b"\n\r")
    out += dec.feed(b"\n")
    out += dec.close()
    assert [e.data for e in out] == ["a"]


def test_comments_ids_retry_bom_and_unknown_fields() -> None:
    dec = SSEDecoder()
    evs = dec.feed("\ufeff: keepalive\nid: 7\nretry: 1500\nfoo: bar\ndata: x\n\n:\n\ndata: y\n\n".encode())
    assert dec.comments_seen == 2
    assert evs[0] == SSEEvent(data="x", id="7", retry=1500)
    assert evs[1].id == "7"  # last event id persists


def test_empty_data_not_dispatched_and_no_space_variant() -> None:
    assert decode_all([b"event: x\n\ndata:z\n\n"]) == [SSEEvent(data="z")]


def test_partial_utf8_across_chunks() -> None:
    raw = "data: héllo 🙂\n\n".encode()
    i = raw.index("🙂".encode()) + 1
    assert decode_all([raw[:i], raw[i:]])[0].data == "héllo 🙂"


def test_invalid_utf8_replaced_not_raised() -> None:
    assert "\ufffd" in decode_all([b"data: \xff\n\n"])[0].data


def test_lenient_close_dispatches_unterminated_event() -> None:
    assert decode_all([b"data: [DONE]"])[0].is_done


def test_size_limit() -> None:
    dec = SSEDecoder(max_event_bytes=10)
    with pytest.raises(SSEError):
        dec.feed(b"data: " + b"x" * 50 + b"\n")
    dec2 = SSEDecoder(max_event_bytes=10)
    with pytest.raises(SSEError):
        dec2.feed(b"x" * 50)


def test_encoder_rules() -> None:
    assert encode_event("a\nb", event="e") == b"event: e\ndata: a\ndata: b\n\n"
    assert encode_json({"a": 1}) == b'data: {"a":1}\n\n'
    assert encode_comment() == b":\n\n"
    with pytest.raises(ValueError):
        encode_event("x", event="bad\nname")


_text = st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\r"), max_size=40)
_event = st.tuples(_text, st.one_of(st.none(), st.text(alphabet="abcdefgh_", min_size=1, max_size=8)))


@settings(max_examples=300, deadline=None)
@given(
    events=st.lists(_event, min_size=1, max_size=8),
    newline=st.sampled_from(["\n", "\r\n", "\r"]),
    comments=st.booleans(),
    cuts=st.lists(st.integers(min_value=0, max_value=10_000), max_size=30),
)
def test_fuzz_fragmentation_is_invariant(events, newline, comments, cuts) -> None:  # type: ignore[no-untyped-def]
    stream = b""
    for data, name in events:
        if comments:
            stream += f": ping{newline}".encode()
        stream += encode_event(data, event=name).replace(b"\n", newline.encode())
    stream += DONE_BYTES
    reference = decode_all([stream])
    expected = [SSEEvent(data=d.replace("\n", "\n"), event=n) for d, n in events]
    assert reference[: len(events)] == expected
    assert reference[-1].is_done
    points = sorted({c % (len(stream) + 1) for c in cuts})
    pieces, prev = [], 0
    for p in points:
        pieces.append(stream[prev:p])
        prev = p
    pieces.append(stream[prev:])
    assert decode_all(pieces) == reference
    # byte-at-a-time
    assert decode_all([stream[i : i + 1] for i in range(len(stream))]) == reference
