# Changelog

## Unreleased

### Fixed

- A server can no longer crash the client with a deeply nested array. An array whose element type is itself an array type is now a protocol error.

## 0.2.0

- Added `Connection.fetch_columns()`: like `fetch`, but returns `(names, rows)` with the result column names.
- Added `Connection.transaction()` with `isolation=`, `readonly=` and `deferrable=`. Nested blocks are savepoints. Added `Connection.transaction_status`.
- Added `korpg.create_pool()` and `Pool` with `acquire()` and `close()`. A released connection that is closed, was cancelled mid-query, is in a transaction or has listeners is closed, not reused. Release sends no reset.
- Added LISTEN/NOTIFY: `add_listener()`, `remove_listener()` and `notify()`. Callbacks can be sync or async.
- Added `Connection.copy_from_records()` (binary COPY) and `Connection.copy_to()`.
- Added types: `timetz`, `inet`, `cidr`, `macaddr`, `macaddr8` and arrays of any number of dimensions. They can also be passed as parameters.

### Changed

- A parameter that cannot be encoded now raises an error. Before, it was sent as NULL. Fix the value or cast it.
- Arrays with two or more dimensions now come back as nested lists. Before, they came back as `bytes`.
- A `time` with a `tzinfo` is now sent as `timetz`.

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
