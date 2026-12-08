<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/3d3n-pyc/korpg/main/docs/assets/banner-dark.svg">
  <img alt="korpg" src="https://raw.githubusercontent.com/3d3n-pyc/korpg/main/docs/assets/banner-light.svg" width="380">
</picture>

*An async Postgres driver for Python, with a Rust core.*

[![PyPI](https://img.shields.io/pypi/v/korpg.svg)](https://pypi.org/project/korpg/)
[![Python versions](https://img.shields.io/pypi/pyversions/korpg.svg)](https://pypi.org/project/korpg/)
[![CI](https://github.com/3d3n-pyc/korpg/actions/workflows/ci.yml/badge.svg)](https://github.com/3d3n-pyc/korpg/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/3d3n-pyc/korpg/blob/main/LICENSE)

<a href="https://www.cybedefend.com/badge"><img src="https://www.cybedefend.com/badge/ship.svg" alt="CybeDefend: SHIP" height="36"></a>

<p>
  <a href="#why-korpg">Why korpg</a> ·
  <a href="#the-guide">Guide</a> ·
  <a href="#contributing">Contributing</a> ·
  <a href="#license">License</a>
</p>

</div>

```sh
pip install korpg
```

```python
import asyncio

import korpg


async def main() -> None:
    async with await korpg.connect("postgresql://user:pw@localhost/db?sslmode=disable") as conn:
        rows = await conn.fetch("SELECT id, name FROM users WHERE id > $1", 1)
        tag = await conn.execute("UPDATE users SET name = $1 WHERE id = $2", "Ada", 1)
        print(rows, tag)


asyncio.run(main())
```

## Why korpg

An async Postgres driver whose Rust core does no I/O.

- **Secure by default.** TLS (`verify-full` by default) and trust,
  cleartext, MD5 and SCRAM-SHA-256 authentication.
- **Fast and safe to cancel.** Prepared statements are cached per
  connection, and cancellation stops the query on the server.
- **Types and rows.** Many types are decoded and encoded, with arrays of
  any depth. Rows come as tuples, dataclasses or msgspec Structs.
- **Everything around the query.** Transactions with savepoints, a
  connection pool, `LISTEN`/`NOTIFY` and binary `COPY`
  (`copy_from_records`, `copy_to` for a table and `copy_query` for a
  query).
- **Useful errors.** They carry the SQLSTATE and the server's details.

**Status: alpha.** korpg is 0.x, so a minor release may still change the
API. The CHANGELOG says how to update. It supports Python 3.10 to 3.15.
korbase uses it as one of its two Postgres drivers.

## The guide

The full guide is at <https://3d3n-pyc.github.io/korpg/>. For AI tools, it also
publishes `llms.txt`.

- [Home](https://3d3n-pyc.github.io/korpg/): what korpg is, and a first query.
- [Your first program](https://3d3n-pyc.github.io/korpg/tutorial/): a step-by-step tutorial.
- [Connecting](https://3d3n-pyc.github.io/korpg/connect/): DSNs and connection options.
- [Queries](https://3d3n-pyc.github.io/korpg/queries/): `fetch`, `fetchrow`, `execute` and parameters.
- [Types](https://3d3n-pyc.github.io/korpg/types/): how Postgres types map to Python values.
- [Transactions](https://3d3n-pyc.github.io/korpg/transactions/): transactions and savepoints.
- [Pool](https://3d3n-pyc.github.io/korpg/pool/): the connection pool.
- [Listen and notify](https://3d3n-pyc.github.io/korpg/listen/): `LISTEN` and `NOTIFY`.
- [Copy](https://3d3n-pyc.github.io/korpg/copy/): bulk load and export with `COPY`.
- [Errors](https://3d3n-pyc.github.io/korpg/errors/): the exceptions korpg raises.
- [Glossary](https://3d3n-pyc.github.io/korpg/glossary/): the terms used in the guide.
- [Reference](https://3d3n-pyc.github.io/korpg/reference/korpg/): the API of the `korpg` module.

## Contributing

Needs Docker and openssl. `tests/pg/start.sh` starts a throwaway Postgres 18.
The tests skip when `KORPG_TEST_DSN` is not set.

```sh
uv sync && uv run maturin develop --release
eval "$(bash tests/pg/start.sh)"   # sets KORPG_TEST_DSN and KORPG_TEST_CA
uv run pytest
```

The Python blocks in `docs/` run as tests (`tests/test_docs_snippets.py`).

- [AGENTS.md](https://github.com/3d3n-pyc/korpg/blob/main/AGENTS.md)
- [CHANGELOG.md](https://github.com/3d3n-pyc/korpg/blob/main/CHANGELOG.md)

## License

MIT. See [LICENSE](https://github.com/3d3n-pyc/korpg/blob/main/LICENSE).
