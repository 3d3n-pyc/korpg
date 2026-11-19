# korpg

An async Postgres driver for Python.

korpg is pre-alpha. Nothing works yet: `connect()` is a stub.

The goal is to be as fast as [asyncpg](https://github.com/MagicStack/asyncpg),
and every change is measured against it.

- **Rust core**: PyO3 and maturin. Rust frames and decodes protocol
  messages, and decodes rows straight into tuples, msgspec Structs or
  dataclasses.
- **No I/O in Rust**: asyncio owns the socket and TLS (Python `ssl`).
- **Versions**: Python 3.10 to 3.14, and free-threaded 3.14t. Postgres 15 to 18.

## Setup

```sh
uv sync                              # Python, the tools, and korpg built from source
uv run maturin develop --release     # after changing Rust code
```

## Tests

Tests need a Postgres server, given by the `KORPG_TEST_DSN` environment
variable:

```sh
docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=postgres postgres:18
export KORPG_TEST_DSN=postgresql://postgres:postgres@localhost:5432/postgres
uv run pytest
```

## Contributing

See [AGENTS.md](AGENTS.md) for the rules and the checks CI runs. Every
change is listed in [CHANGELOG.md](CHANGELOG.md).
