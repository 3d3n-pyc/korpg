"""Connection tests against the local test server (see tests/pg/start.sh)."""

from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit

import pytest

import korpg._connection as c
from korpg._errors import AuthenticationError, InterfaceError, PostgresError

BASE = os.environ.get("KORPG_TEST_DSN")
CA = os.environ.get("KORPG_TEST_CA", "")
pytestmark = pytest.mark.skipif(BASE is None, reason="KORPG_TEST_DSN is not set")


def dsn(user: str, pw: str | None = None, query: str = "sslmode=disable") -> str:
    """Build a DSN for `user` on the test server."""
    url = urlsplit(BASE or "")
    auth = user if pw is None else f"{user}:{pw}"
    return f"postgresql://{auth}@{url.hostname}:{url.port}/korpg?{query}"


async def ok(*args: object, **kw: object) -> dict[str, str]:
    """Connect, close and return the server parameters."""
    async with await c.connect(*args, **kw) as conn:  # type: ignore[arg-type]
        assert conn.backend_pid > 0
        return conn.server_params


def run(*args: object, **kw: object) -> dict[str, str]:
    """Run `ok` in a fresh loop."""
    return asyncio.run(ok(*args, **kw))


def test_trust_and_scram() -> None:
    """Trust and SCRAM users log in; the server version is reported."""
    assert "server_version" in run(dsn("k_trust"))
    assert run(dsn("k_scram", "scram-pw"))


def test_tls_verify_full() -> None:
    """The TLS-only user works with full verification."""
    run(dsn("k_tls", "tls-pw", f"sslmode=verify-full&sslrootcert={CA}"))
    run(dsn("k_tls", "tls-pw", "sslmode=require"))
    run(dsn("k_tls", "tls-pw", f"sslmode=verify-ca&sslrootcert={CA}"))


@pytest.mark.parametrize(("user", "pw"), [("k_clear", "clear-pw"), ("k_md5", "md5-pw")])
def test_insecure_auth(user: str, pw: str) -> None:
    """Cleartext and MD5 need the flag over plain text, not over TLS."""
    with pytest.raises(AuthenticationError, match="allow_insecure_auth"):
        run(dsn(user, pw))
    run(dsn(user, pw), allow_insecure_auth=True)
    run(dsn(user, pw, "sslmode=require"))


def test_wrong_password() -> None:
    """A wrong password raises PostgresError with SQLSTATE 28P01."""
    with pytest.raises(PostgresError) as err:
        run(dsn("k_scram", "nope"))
    assert err.value.sqlstate == "28P01"
    assert "nope" not in str(err.value)


def test_unreachable() -> None:
    """A closed port fails quickly."""
    with pytest.raises(OSError):
        run("postgresql://u:p@127.0.0.1:1/x?sslmode=disable", timeout=5)


def test_timeout() -> None:
    """The whole connect is bounded by the timeout."""

    async def silent() -> None:
        async def hold(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            await asyncio.sleep(1)

        server = await asyncio.start_server(hold, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            with pytest.raises(asyncio.TimeoutError):
                await c.connect(f"postgresql://u@127.0.0.1:{port}/x?sslmode=disable", timeout=0.3)

    asyncio.run(silent())


def test_tls_user_over_disable_refused() -> None:
    """hostssl-only user cannot log in without TLS."""
    with pytest.raises(PostgresError):
        run(dsn("k_tls", "tls-pw"))


def test_no_tls_on_server_refused() -> None:
    """A server answering N makes sslmode=require fail."""

    async def fake() -> None:
        async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            await r.read(8)
            w.write(b"N")
            await w.drain()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            with pytest.raises(InterfaceError):
                await c.connect(f"postgresql://u@127.0.0.1:{port}/x?sslmode=require")

    asyncio.run(fake())


def test_wrong_ca() -> None:
    """verify-full fails when the CA is not the server's."""
    import ssl

    ctx = ssl.create_default_context()
    with pytest.raises(ssl.SSLError):
        run(dsn("k_tls", "tls-pw", "sslmode=verify-full"), ssl=ctx)


def test_close_twice_and_repr() -> None:
    """close() is idempotent and the repr shows no secret."""

    async def go() -> None:
        conn = await c.connect(dsn("k_scram", "scram-pw"))
        await conn.close()
        await conn.close()
        assert "scram-pw" not in repr(conn)

    asyncio.run(go())
