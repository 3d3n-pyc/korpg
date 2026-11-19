import korpg
from korpg import _core


def test_protocol_version() -> None:
    assert _core.protocol_version() == 196608


def test_public_api() -> None:
    assert callable(korpg.connect)
    assert issubclass(korpg.PostgresError, korpg.KorpgError)
