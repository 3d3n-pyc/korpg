# Working on korpg

Instructions for AI coding agents working on this repository.

korpg is an async Postgres driver for Python. Its core is Rust, built with
PyO3 and maturin. The Rust code does no I/O: it frames and decodes protocol
messages and decodes rows. asyncio owns the socket and TLS.

## Setup and checks

```sh
uv sync                              # Python, the tools, and korpg built from source
uv run maturin develop --release     # after changing Rust code, before running Python
```

Before saying a change is done, run what CI runs:

```sh
cargo fmt && cargo clippy --all-targets -- -D warnings && cargo test
uv run ruff check . && uv run ruff format .
uv run pyright
uv run pytest
uv run --group docs zensical build --strict --clean   # if docs or docstrings changed
```

Tests need a Postgres server, named by the `KORPG_TEST_DSN` environment
variable. To start one:

```sh
docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=postgres postgres:18
```

## Rules

- **Python 3.10 to 3.15, and free-threaded 3.14t and 3.15t.** Write `X | Y` only in
  annotations, with `from __future__ import annotations` at the top of
  the module. Use `Union[X, Y]` and `Optional[X]` elsewhere.
- **msgspec and pydantic are optional.** Import them lazily, only where
  a model of that kind is used, never at the top of a module.
- **Rust**: only `src/lib.rs` uses PyO3. The rest of the Rust stays plain
  Rust, and does no I/O.
- **Performance is the point.** Measure a change against asyncpg before
  you claim it is faster. Do not add an allocation or a call per row
  without measuring it.
- **Before 1.0, break the API directly**: no deprecation shims. Every
  change goes in `CHANGELOG.md` under `## Unreleased`, with how to update.
- **New behavior needs a test.**
- **Docstrings are documentation.** Write them for users, in plain English.
- **Code, comments, docs and commit messages are in English.** Commits
  follow Conventional Commits (`feat:`, `fix:`, `docs:`, `perf:`...).
