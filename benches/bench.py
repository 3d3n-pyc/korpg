"""G1 benchmark: korpg against asyncpg on the same server, alternating rounds.

Run: KORPG_TEST_DSN=... uv run --group bench python benches/bench.py
"""

from __future__ import annotations

import asyncio
import os
import platform
import statistics
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib import metadata
from typing import Any

import asyncpg
import msgspec

import korpg

ROUNDS = 9
WIDE_SQL = (
    "select i::int4 as a, i::int8 as b, (i * 0.5)::float8 as c, "
    "repeat('x', 16) || lpad(i::text, 4, '0') as d, (i % 2 = 0) as e, "
    "md5(i::text)::uuid as f, "
    "timestamptz '2024-01-01 00:00:00+00' + i * interval '1 second' as g, "
    "decode(md5(i::text), 'hex') as h, (i % 7)::int2 as i2, "
    "('k' || i)::varchar as j from generate_series(1, 10000) as i"
)
NO_UUID_SQL = WIDE_SQL.replace("md5(i::text)::uuid as f", "(i * 3)::int8 as f")
SMALL_SQL = "select $1::int4 as a, $1::int8 + 1 as b, 'x' || $1::text as c"
INSERT_SQL = "insert into bench_t (a, b, c) values ($1, $2, $3)"
SMALL_N = 2000
INSERT_N = 1000


class Wide(msgspec.Struct):
    """Row shape for the msgspec case."""

    a: int
    b: int
    c: float
    d: str
    e: bool
    f: Any
    g: Any
    h: bytes
    i2: int
    j: str


@dataclass(slots=True)
class WideDC:
    """Row shape for the dataclass case."""

    a: int
    b: int
    c: float
    d: str
    e: bool
    f: Any
    g: Any
    h: bytes
    i2: int
    j: str


Timed = Callable[[], Awaitable[list[float]]]


async def _wide_with(run: Callable[[], Awaitable[object]]) -> list[float]:
    """Time one fetch of the wide result; return it as a single sample."""
    start = time.perf_counter()
    await run()
    return [time.perf_counter() - start]


async def _each(n: int, run: Callable[[int], Awaitable[object]]) -> list[float]:
    """Time `n` sequential calls and return every latency."""
    out = []
    for i in range(n):
        start = time.perf_counter()
        await run(i)
        out.append(time.perf_counter() - start)
    return out


async def _as_models(a: asyncpg.Connection, row_type: Any) -> list[Any]:
    """Fetch the wide result with asyncpg and build one model per row."""
    return [row_type(*r) for r in await a.fetch(WIDE_SQL)]


def _cases(k: korpg.Connection, a: asyncpg.Connection) -> dict[str, dict[str, Timed]]:
    """Build every case as a map from driver name to a timed coroutine."""
    return {
        "wide": {
            "korpg tuples": lambda: _wide_with(lambda: k.fetch(WIDE_SQL)),
            "korpg Struct": lambda: _wide_with(lambda: k.fetch(WIDE_SQL, row_type=Wide)),
            "asyncpg": lambda: _wide_with(lambda: a.fetch(WIDE_SQL)),
        },
        "wide-no-uuid": {
            "korpg tuples": lambda: _wide_with(lambda: k.fetch(NO_UUID_SQL)),
            "asyncpg": lambda: _wide_with(lambda: a.fetch(NO_UUID_SQL)),
        },
        "models-struct": {
            "korpg": lambda: _wide_with(lambda: k.fetch(WIDE_SQL, row_type=Wide)),
            "asyncpg": lambda: _wide_with(lambda: _as_models(a, Wide)),
        },
        "models-dataclass": {
            "korpg": lambda: _wide_with(lambda: k.fetch(WIDE_SQL, row_type=WideDC)),
            "asyncpg": lambda: _wide_with(lambda: _as_models(a, WideDC)),
        },
        "small": {
            "korpg": lambda: _each(SMALL_N, lambda i: k.fetchrow(SMALL_SQL, i)),
            "asyncpg": lambda: _each(SMALL_N, lambda i: a.fetchrow(SMALL_SQL, i)),
        },
        "insert": {
            "korpg": lambda: _each(INSERT_N, lambda i: k.execute(INSERT_SQL, i, i, "v")),
            "asyncpg": lambda: _each(INSERT_N, lambda i: a.execute(INSERT_SQL, i, i, "v")),
        },
    }


def _p99(samples: list[float]) -> float:
    """Return the 99th percentile of `samples`."""
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]


async def _measure(cases: dict[str, dict[str, Timed]]) -> dict[str, dict[str, list[float]]]:
    """Warm up, then run the drivers in alternating rounds."""
    results: dict[str, dict[str, list[float]]] = {}
    for case, drivers in cases.items():
        for fn in drivers.values():
            await fn()
        samples: dict[str, list[float]] = {name: [] for name in drivers}
        for _ in range(ROUNDS):
            for name, fn in drivers.items():
                samples[name].extend(await fn())
        results[case] = samples
    return results


def _print(results: dict[str, dict[str, list[float]]]) -> None:
    """Print the results table; ratio is asyncpg median over korpg median."""
    print(f"{'case':16} {'driver':14} {'median ms':>10} {'p99 ms':>10} {'asyncpg/korpg':>14}")
    for case, drivers in results.items():
        base = statistics.median(drivers["asyncpg"])
        for name, s in drivers.items():
            med = statistics.median(s)
            ratio = "" if name == "asyncpg" else f"{base / med:.2f}"
            print(f"{case:16} {name:14} {med * 1e3:10.3f} {_p99(s) * 1e3:10.3f} {ratio:>14}")


async def main() -> None:
    """Connect both drivers, run every case and print the table."""
    dsn = os.environ.get("KORPG_TEST_DSN")
    if not dsn:
        sys.exit("set KORPG_TEST_DSN")
    k = await korpg.connect(dsn)
    a = await asyncpg.connect(dsn)
    version = await a.fetchval("show server_version")
    print(
        f"python {platform.python_version()}, korpg {metadata.version('korpg')}, "
        f"asyncpg {asyncpg.__version__}, postgres {version}"
    )
    await k.execute("create temp table bench_t (a int4, b int8, c text)")
    await a.execute("create temp table bench_t (a int4, b int8, c text)")
    try:
        _print(await _measure(_cases(k, a)))
    finally:
        await k.close()
        await a.close()


if __name__ == "__main__":
    asyncio.run(main())
