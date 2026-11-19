# Changelog

## Unreleased

- `korpg.connect()` opens a connection, with TLS modes (`verify-full` by default), `ssl=` for your own context, and a timeout.
- Authentication: trust, cleartext, MD5 and SCRAM-SHA-256. Cleartext and MD5 need TLS unless `allow_insecure_auth=True`.
- `fetch`, `fetchrow` and `execute` with `$1` parameters. Rows are tuples, or `row_type=` a dataclass or msgspec Struct.
- Decodes bool, bytea, int2/4/8, float4/8, text, varchar, bpchar, name, uuid, timestamp, timestamptz and NULL. Other types come back as bytes.
- Errors: `PostgresError` with the SQLSTATE, and `UniqueViolation` for 23505.
- Test server script `tests/pg/start.sh`.
