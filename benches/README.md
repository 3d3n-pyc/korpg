# Benchmarks (G1)

```sh
eval "$(bash tests/pg/start.sh | grep '^export')"   # or set KORPG_TEST_DSN yourself
uv run maturin develop --release
uv run --group bench python benches/bench.py
```

korpg and asyncpg run on the same server and machine, on one reused
connection each. Each case is warmed up once, then run for 9 alternating
rounds (A B A B ...). Median and p99 are over all samples.

## Cases

- `wide`: fetch 10 000 rows of 10 columns (int4, int8, float8, text, bool,
  uuid, timestamptz, bytea, int2, varchar) from `generate_series`. Each
  sample is one fetch. korpg returns tuples, or msgspec Structs; asyncpg
  returns Records.
- `wide-no-uuid`: the same query with the uuid column replaced by an int8,
  to show what uuid alone costs. korpg tuples vs asyncpg Records.
- `models-struct`: the `wide` query into a msgspec Struct. korpg uses
  `fetch(..., row_type=Row)`; asyncpg uses `[Row(*r) for r in await conn.fetch(...)]`.
  This is the ORM's real path.
- `models-dataclass`: same, with a `@dataclass(slots=True)`.
- `small`: 1 row of 3 columns with 1 parameter, 2 000 sequential queries.
  Samples are per-query latencies.
- `insert`: 1 000 single-row `execute` INSERTs with 3 parameters into a
  temp table. Samples are per-statement latencies.

The ratio is asyncpg median / korpg median: above 1 means korpg is faster.

## G1 rule

Go if `models-struct` or `wide` is at least 1.3x faster than asyncpg AND the
`small` median is not worse than asyncpg's by more than 5%. Otherwise no-go.

korpg now has a prepared-statement cache and faster UUID decoding.

## Latest local results

Machine: 11th Gen Intel(R) Core(TM) i7-11800H @ 2.30GHz.
Python 3.14.7, korpg 0.0.1, asyncpg 0.32.0, Postgres 18.7.

```
case             driver          median ms     p99 ms  asyncpg/korpg
wide             korpg tuples       23.308     24.589           0.97
wide             korpg Struct       23.388     25.057           0.96
wide             asyncpg            22.553     25.182               
wide-no-uuid     korpg tuples       15.260     15.539           0.96
wide-no-uuid     asyncpg            14.667     14.947               
models-struct    korpg              23.680     24.490           1.05
models-struct    asyncpg            24.845     25.788               
models-dataclass korpg              23.489     25.640           1.10
models-dataclass asyncpg            25.747     30.308               
small            korpg               0.040      0.098           1.06
small            asyncpg             0.042      0.078               
insert           korpg               0.042      0.145           1.04
insert           asyncpg             0.044      0.134
```

G1 verdict on this run: NO-GO. `models-struct` 1.05x and `wide` 0.97x are
both below 1.3x. `small` passes (1.06x).

Run-to-run noise is large on this laptop. An earlier run of the same code
had asyncpg's `wide` at 34 ms (korpg 1.42x) and `models-struct` korpg at
35 ms (0.77x), so single runs of the large cases are not reliable.
