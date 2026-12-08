"""Tests of the Rust core with hand-built backend bytes: no server needed."""

import base64
import dataclasses
import datetime
import struct
import threading
import uuid

import msgspec
import pytest

from korpg import _core

UTC = datetime.timezone.utc


def msg(tag: bytes, body: bytes = b"") -> bytes:
    return tag + struct.pack("!i", len(body) + 4) + body


def cstr(s: str) -> bytes:
    return s.encode() + b"\0"


def rowdesc(cols: list[tuple[str, int]]) -> bytes:
    body = struct.pack("!h", len(cols))
    for name, oid in cols:
        body += cstr(name) + struct.pack("!ihihih", 0, 0, oid, 0, -1, 1)
    return msg(b"T", body)


def datarow(values: list[bytes | None]) -> bytes:
    body = struct.pack("!h", len(values))
    for v in values:
        body += struct.pack("!i", -1) if v is None else struct.pack("!i", len(v)) + v
    return msg(b"D", body)


def feed_all(data: bytes, max_message: int = 1 << 20) -> list:
    """Feed in one chunk and byte by byte; both must agree."""
    one = _core.Wire(max_message).feed(data)
    wire = _core.Wire(max_message)
    out = []
    for i in range(len(data)):
        out += wire.feed(data[i : i + 1])
    # Byte by byte may split a run of rows into several entries: merge them.
    merged = []
    for kind, payload in out:
        if merged and kind == _core.ROWS and merged[-1][0] == _core.ROWS:
            merged[-1] = (kind, merged[-1][1] + payload)
        else:
            merged.append((kind, payload))
    assert merged == one
    return one


def test_simple_messages() -> None:
    data = (
        msg(b"R", struct.pack("!i", 5) + b"salt")
        + msg(b"S", cstr("server_version") + cstr("18"))
        + msg(b"K", struct.pack("!i", 42) + b"\x01\x02\x03\x04")
        + msg(b"Z", b"I")
        + msg(b"C", cstr("SELECT 1"))
        + msg(b"1")
        + msg(b"2")
        + msg(b"n")
        + msg(b"I")
        + msg(b"3")
    )
    assert feed_all(data) == [
        (_core.AUTH, (5, b"salt")),
        (_core.PARAM, ("server_version", "18")),
        (_core.KEY, (42, b"\x01\x02\x03\x04")),
        (_core.READY, "I"),
        (_core.DONE, "SELECT 1"),
        (_core.PARSED, None),
        (_core.BOUND, None),
        (_core.NODATA, None),
        (_core.EMPTY, None),
        (_core.CLOSED, None),
    ]


EPOCH = datetime.datetime(2000, 1, 1, tzinfo=UTC)
UID = uuid.UUID("12345678-1234-5678-1234-567812345678")
COLS = [
    ("i", 20), ("s", 21), ("n", 23), ("b", 16), ("t", 25), ("f", 701),
    ("r", 700), ("y", 17), ("u", 2950), ("ts", 1184), ("x", 9999),
]  # fmt: skip


def row_bytes(i: int) -> list[bytes | None]:
    return [
        struct.pack("!q", i), struct.pack("!h", i), struct.pack("!i", i),
        b"\x01", f"txt{i}".encode(), struct.pack("!d", i + 0.5),
        struct.pack("!f", 1.5), b"\x00\xff", UID.bytes,
        struct.pack("!q", 1_000_000 * i), b"raw",
    ]  # fmt: skip


def expected(i: int) -> tuple:
    return (
        i, i, i, True, f"txt{i}", i + 0.5, 1.5, b"\x00\xff", UID,
        EPOCH + datetime.timedelta(seconds=i), b"raw",
    )  # fmt: skip


def rows_data() -> bytes:
    data = rowdesc(COLS)
    for i in range(2):
        data += datarow(row_bytes(i))
    return data + datarow([None] * len(COLS)) + msg(b"C", cstr("SELECT 3"))


def test_rows_grouped_and_typed() -> None:
    out = feed_all(rows_data())
    assert [k for k, _ in out] == [_core.ROWDESC, _core.ROWS, _core.DONE]
    assert out[0][1] == tuple((n, o) for n, o in COLS)
    rows = out[1][1]
    assert rows == [expected(0), expected(1), (None,) * len(COLS)]
    assert type(rows[0][8]) is uuid.UUID
    assert rows[0][9].tzinfo is not None


def test_timestamp_limits() -> None:
    wire = _core.Wire(1 << 20)
    wire.feed(rowdesc([("a", 1184), ("b", 1114)]))
    big, small = struct.pack("!q", 2**63 - 1), struct.pack("!q", -(2**63))
    [(_, [row])] = wire.feed(datarow([big, small]))
    assert row == (datetime.datetime.max.replace(tzinfo=UTC), datetime.datetime.min)
    assert row[0].tzinfo is not None
    assert row[1].tzinfo is None


def test_naive_timestamp_and_infinity() -> None:
    wire = _core.Wire(1 << 20)
    wire.feed(rowdesc([("a", 1114), ("b", 1184), ("c", 1114), ("d", 1184)]))
    inf, ninf = struct.pack("!q", 2**63 - 1), struct.pack("!q", -(2**63))
    one = struct.pack("!q", 1_000_000)
    [(_, [row])] = wire.feed(datarow([one, one, inf, ninf]))
    assert row[0] == datetime.datetime(2000, 1, 1, 0, 0, 1) and row[0].tzinfo is None
    assert row[1] == EPOCH + datetime.timedelta(seconds=1) and row[1].tzinfo is not None
    assert row[2] == datetime.datetime.max and row[2].tzinfo is None
    assert row[3] == datetime.datetime.min.replace(tzinfo=UTC)


def _param_wire(value: object) -> tuple[int, bytes]:
    """Sends one parameter and returns its (type oid, binary value)."""
    data = _core.Wire(1 << 20).query("select $1", (value,), None)
    parse = data[: data.index(b"B")]
    oid = struct.unpack("!i", parse[-4:])[0]
    body = data[data.index(b"B") :]
    at = body.index(struct.pack("!i", 8)) + 4
    return oid, body[at : at + 8]


def test_datetime_params() -> None:
    naive = datetime.datetime(2000, 1, 1, 0, 0, 2)
    aware = naive.replace(tzinfo=UTC)
    assert _param_wire(naive) == (1114, struct.pack("!q", 2_000_000))
    assert _param_wire(aware) == (1184, struct.pack("!q", 2_000_000))


def test_infinity_params() -> None:
    top, bottom = struct.pack("!q", 2**63 - 1), struct.pack("!q", -(2**63))
    assert _param_wire(datetime.datetime.max) == (1114, top)
    assert _param_wire(datetime.datetime.min) == (1114, bottom)
    assert _param_wire(datetime.datetime.max.replace(tzinfo=UTC)) == (1184, top)
    assert _param_wire(datetime.datetime.min.replace(tzinfo=UTC)) == (1184, bottom)


def test_uuid_is_a_real_uuid() -> None:
    import pickle

    wire = _core.Wire(1 << 20)
    wire.feed(rowdesc([("u", 2950)]))
    raw = bytes(range(1, 17))
    [(_, [(got,)])] = wire.feed(datarow([raw]))
    want = uuid.UUID(bytes=raw)
    assert type(got) is uuid.UUID
    assert got == want and hash(got) == hash(want) and str(got) == str(want)
    assert got.bytes == raw and got.version == want.version
    assert got.is_safe == uuid.SafeUUID.unknown
    assert pickle.loads(pickle.dumps(got)) == want
    assert got < uuid.UUID(int=want.int + 1)


class Point(msgspec.Struct):
    i: int
    t: str


@dataclasses.dataclass
class Item:
    i: int
    t: str


@pytest.mark.parametrize("model", [Point, Item])
def test_row_type(model: type) -> None:
    wire = _core.Wire(1 << 20)
    wire.query("select 1", (), model)
    data = rowdesc([("i", 23), ("t", 25)]) + datarow([struct.pack("!i", 7), b"x"])
    [_, (_, [row])] = wire.feed(data)
    assert row == model(7, "x")
    wire.query("select 1", (), None)
    [(_, [row])] = wire.feed(datarow([struct.pack("!i", 7), b"x"]))
    assert row == (7, "x")


def test_error_fields() -> None:
    body = b"SERROR\0C42P01\0Mno table\0\0"
    [(kind, fields)] = feed_all(msg(b"E", body))
    assert kind == _core.ERROR
    assert fields == {"S": "ERROR", "C": "42P01", "M": "no table"}
    [(kind, fields)] = feed_all(msg(b"N", b"SNOTICE\0Mhi\0\0"))
    assert kind == _core.NOTICE
    assert fields == {"S": "NOTICE", "M": "hi"}


def test_oversize_message() -> None:
    with pytest.raises(_core.WireError):
        _core.Wire(100).feed(b"D" + struct.pack("!i", 1000))
    assert issubclass(_core.WireError, ValueError)


def test_malformed_message() -> None:
    with pytest.raises(_core.WireError):
        _core.Wire(100).feed(msg(b"Z", b""))
    with pytest.raises(_core.WireError):
        _core.Wire(100).feed(datarow([b"x"]))


def test_query_params_encode() -> None:
    wire = _core.Wire(1 << 20)
    params = (
        None, True, 5, 1.5, "s", b"b", bytearray(b"c"), memoryview(b"m"),
        UID, datetime.datetime(2000, 1, 2, tzinfo=UTC),
    )  # fmt: skip
    data = wire.query("select $1", params, None)
    assert isinstance(data, bytes)
    assert data.endswith(msg(b"S"))
    assert UID.bytes in data


def test_query_param_errors() -> None:
    wire = _core.Wire(1 << 20)
    with pytest.raises(OverflowError):
        wire.query("x", (2**63,), None)
    with pytest.raises(TypeError, match=r"object.*\$2"):
        wire.query("x", (1, object()), None)
    with pytest.raises(TypeError, match="set"):
        wire.query("x", ({1},), None)


def test_frontend_messages() -> None:
    assert _core.terminate() == msg(b"X")
    assert _core.ssl_request() == struct.pack("!ii", 8, 80877103)
    assert _core.startup("u", "d").startswith(struct.pack("!i", len(_core.startup("u", "d"))))
    assert _core.password("pw") == msg(b"p", cstr("pw"))
    assert _core.md5("u", "p", b"salt") == msg(b"p", cstr(_md5("u", "p", b"salt")))
    assert _core.sasl_response(b"abc") == msg(b"p", b"abc")
    assert _core.sasl_initial("M", b"ab") == msg(b"p", cstr("M") + struct.pack("!i", 2) + b"ab")


def _md5(user: str, pw: str, salt: bytes) -> str:
    import hashlib

    inner = hashlib.md5(pw.encode() + user.encode()).hexdigest()
    return "md5" + hashlib.md5(inner.encode() + salt).hexdigest()


def test_pick_mechanism() -> None:
    assert _core.pick_mechanism(b"SCRAM-SHA-256\0\0") == "SCRAM-SHA-256"
    with pytest.raises(_core.WireError):
        _core.pick_mechanism(b"OTHER\0\0")


def test_scram_forged_signature() -> None:
    scram = _core.Scram("secret")
    first = scram.client_first()
    assert first.startswith(b"n,,")
    nonce = first.split(b",r=", 1)[1]
    server_first = b"r=" + nonce + b"srv,s=" + base64.b64encode(b"saltsalt") + b",i=4096"
    assert scram.client_final(server_first).startswith(b"c=")
    forged = b"v=" + base64.b64encode(b"x" * 32)
    with pytest.raises(_core.WireError):
        scram.verify(forged)


def test_concurrent_use_raises() -> None:
    wire = _core.Wire(1 << 30)
    chunk = datarow([b"x" * 1000]) * 2000
    wire.feed(rowdesc([("t", 25)]))
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def work() -> None:
        barrier.wait()
        try:
            for _ in range(200):
                wire.feed(chunk)
        except RuntimeError as e:
            errors.append(e)

    threads = [threading.Thread(target=work) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if not errors:
        pytest.skip("no overlap observed")
    assert "borrow" in str(errors[0]).lower()
