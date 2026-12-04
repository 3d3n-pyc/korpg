"""Tests of the binary COPY encoder and decoder: no server needed."""

import datetime
import struct

import pytest

from korpg import _core

INT4, INT8, TEXT, BOOL, FLOAT8, DATE = 23, 20, 25, 16, 701, 1082
INT4_ARRAY, TEXT_ARRAY = 1007, 1009
OIDS = [INT4, TEXT, BOOL, FLOAT8, DATE, INT4_ARRAY, TEXT_ARRAY]
ROWS = [
    (1, "héllo", True, 1.5, datetime.date(2024, 2, 29), [1, 2, 3], ["a", "b"]),
    (-7, None, False, -0.25, None, [], None),
    (None, "", None, None, datetime.date(1999, 12, 31), None, ["x"]),
]


def encode(rows: list[tuple], oids: list[int] = OIDS) -> bytes:
    enc = _core.CopyIn(oids)
    for r in rows:
        enc.row(r)
    return enc.header() + enc.take() + enc.trailer()


def test_round_trip() -> None:
    out = _core.CopyOut(OIDS)
    assert out.feed(encode(ROWS)) == ROWS
    out.finish()


def test_every_split_offset() -> None:
    oids = [INT4, TEXT]
    rows = [(1, "ab"), (None, "cde")]
    data = encode(rows, oids)
    for cut in range(len(data) + 1):
        out = _core.CopyOut(oids)
        got = out.feed(data[:cut]) + out.feed(data[cut:])
        assert got == rows
        out.finish()


def test_byte_by_byte() -> None:
    data = encode(ROWS)
    out = _core.CopyOut(OIDS)
    got = [r for i in range(len(data)) for r in out.feed(data[i : i + 1])]
    assert got == ROWS
    out.finish()


def test_wrong_row_length() -> None:
    enc = _core.CopyIn([INT4, TEXT])
    with pytest.raises(ValueError, match="expected 2"):
        enc.row((1,))
    with pytest.raises(TypeError):
        enc.row("ab")
    assert enc.size == 0


def test_unencodable_value_leaves_buffer() -> None:
    enc = _core.CopyIn([INT4, TEXT])
    enc.row((1, "a"))
    before = enc.size
    with pytest.raises(ValueError, match=r"column 0 \(type oid 23\)"):
        enc.row((2**40, "b"))
    with pytest.raises(ValueError, match="column 1"):
        enc.row((3, 5))
    assert enc.size == before
    assert _core.CopyOut([INT4, TEXT]).feed(enc.header() + enc.take()) == [(1, "a")]


def test_take_clears() -> None:
    enc = _core.CopyIn([INT4])
    enc.row([5])
    assert enc.size > 0
    assert enc.take()
    assert enc.size == 0
    assert enc.take() == b""


def test_truncated_stream() -> None:
    data = encode(ROWS)
    out = _core.CopyOut(OIDS)
    out.feed(data[:-2])
    with pytest.raises(_core.WireError):
        out.finish()
    with pytest.raises(_core.WireError):
        _core.CopyOut(OIDS).finish()


def test_bad_input() -> None:
    with pytest.raises(_core.WireError):
        _core.CopyOut([INT4]).feed(b"not a copy stream")
    with pytest.raises(_core.WireError):
        _core.CopyOut([INT4]).feed(encode(ROWS) + b"x")
    with pytest.raises(_core.WireError):
        _core.CopyOut([INT4]).feed(encode(ROWS))


def test_row_size_limit() -> None:
    head = _core.CopyIn([TEXT]).header()
    big = struct.pack(">hi", 1, 10_000)
    out = _core.CopyOut([TEXT], 100)
    out.feed(head + big)
    with pytest.raises(_core.WireError, match="too large"):
        for _ in range(10):
            out.feed(b"x" * 50)


def test_builders() -> None:
    assert _core.copy_data(b"ab") == b"d\x00\x00\x00\x06ab"
    assert _core.copy_done() == b"c\x00\x00\x00\x04"
    assert _core.copy_fail("no") == b"f\x00\x00\x00\x07no\x00"
    with pytest.raises(_core.WireError):
        _core.copy_fail("a\x00b")


def test_wire_reports_copy_messages() -> None:
    def msg(tag: bytes, body: bytes) -> bytes:
        return tag + struct.pack(">i", len(body) + 4) + body

    cols = struct.pack(">bhhh", 1, 2, 1, 1)
    notify = struct.pack(">i", 42) + b"chan\x00hi\x00"
    wire = _core.Wire(1 << 20)
    data = msg(b"A", notify) + msg(b"G", cols) + msg(b"H", cols) + msg(b"W", cols) + msg(b"d", b"xy") + msg(b"c", b"")
    assert wire.feed(data) == [
        (_core.NOTIFICATION, (42, "chan", "hi")),
        (_core.COPY_IN, (1, (1, 1))),
        (_core.COPY_OUT, (1, (1, 1))),
        (_core.COPY_BOTH, (1, (1, 1))),
        (_core.COPY_DATA, b"xy"),
        (_core.COPY_DONE, None),
    ]
