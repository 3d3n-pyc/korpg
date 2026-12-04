# Changelog

## Unreleased

- Added `Connection.fetch_columns()`: like `fetch`, but returns `(names, rows)` with the result column names.

## 0.1.0

- `korpg.connect()` opens a connection, with TLS modes (`verify-full` by default), `ssl=` for your own context, and a timeout.
- Authentication: trust, cleartext, MD5 and SCRAM-SHA-256. Cleartext and MD5 need TLS unless `allow_insecure_auth=True`.
- `fetch`, `fetchrow` and `execute` with `$1` parameters. Rows are tuples, or `row_type=` a dataclass or msgspec Struct.
- Decodes bool, bytea, int2/4/8, float4/8, text, varchar, bpchar, name, uuid, timestamp, timestamptz and NULL. Other types come back as bytes.
- Errors: `PostgresError` with the SQLSTATE, and `UniqueViolation` for 23505.
- Test server script `tests/pg/start.sh`.
- Decodes `date`, `time`, `numeric` (as `Decimal`), `json` and `jsonb` (as `str`), `interval` (as `timedelta`) and one-dimensional arrays.
- Parameters accept `date`, `time`, `Decimal`, `timedelta` and lists (sent as arrays, empty lists included).
- `PostgresError` gets `detail`, `hint`, `schema_name`, `table_name`, `column_name`, `constraint_name` and `data_type` fields.
- `Connection.execute_script()` runs SQL text with several statements, without parameters.
- `Connection.is_closed()` reports whether the connection is closed.
