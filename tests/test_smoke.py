import asyncio

import pytest

import korpg
from korpg import _core


def test_protocol_version() -> None:
    assert _core.protocol_version() == 196608


def test_connect_not_implemented() -> None:
    with pytest.raises(NotImplementedError):
        asyncio.run(korpg.connect("postgres://localhost/db"))
