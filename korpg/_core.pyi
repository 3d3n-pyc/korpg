"""Type stubs for the Rust core: it frames and decodes the Postgres protocol."""

from collections.abc import Callable
from typing import Any

AUTH: int
PARAM: int
KEY: int
READY: int
ROWDESC: int
ROWS: int
DONE: int
ERROR: int
NOTICE: int
PARSED: int
BOUND: int
NODATA: int
EMPTY: int
PARAMDESC: int
CLOSED: int
NOTIFICATION: int
COPY_IN: int
COPY_OUT: int
COPY_BOTH: int
COPY_DATA: int
COPY_DONE: int

class WireError(ValueError):
    """The server sent malformed data, or an authentication step failed."""

def protocol_version() -> int:
    """Return the Postgres protocol version used in the startup message."""

class Wire:
    """The wire state of one connection.

    It is not safe to use from two threads at once: a concurrent call raises
    a `RuntimeError` instead of waiting.
    """

    def __init__(self, max_message: int) -> None:
        """Create a wire that refuses messages larger than `max_message` bytes."""

    def skip_rows(self) -> None:
        """Ignore row descriptions and rows until the next `READY` (for scripts)."""

    def feed(self, data: bytes) -> list[tuple[int, object]]:
        """Add received bytes and return one `(kind, payload)` per whole message.

        Consecutive rows come back as one `ROWS` entry holding a list of rows.
        Raises `WireError` if the data is malformed.
        """

    def query(
        self,
        sql: str,
        params: tuple[Any, ...],
        row_type: Callable[..., Any] | None,
        statement: str | None = None,
        parse: bool = True,
        close: list[str] = ...,
    ) -> bytes:
        """Build the bytes that run `sql` with `params`.

        `statement` names a prepared statement (`None`: the unnamed one). With
        `parse=True` the batch has Parse and Describe, and the wire remembers
        the result column types under that name. With `parse=False` it only
        has Bind and Execute, and rows are decoded with the remembered types;
        an unknown name raises `WireError`. Each name in `close` is closed
        first and forgotten.

        Rows of the answer are built as `row_type(*values)`, or as tuples when
        `row_type` is `None`. Raises `TypeError` for an unsupported parameter
        and `OverflowError` for an integer that does not fit in 64 bits.
        """

def startup(user: str, database: str) -> bytes:
    """Build the startup message."""

def ssl_request() -> bytes:
    """Build the message that asks the server for TLS."""

def password(pw: str) -> bytes:
    """Build a cleartext password message."""

def md5(user: str, pw: str, salt: bytes) -> bytes:
    """Build the password message that answers an MD5 request."""

def sasl_initial(mechanism: str, data: bytes) -> bytes:
    """Build the first SASL message."""

def sasl_response(data: bytes) -> bytes:
    """Build a later SASL message."""

def terminate() -> bytes:
    """Build the message that closes the session."""

def pick_mechanism(server_list: bytes) -> str:
    """Choose the SASL mechanism from the server's list, or raise `WireError`."""

class Scram:
    """A SCRAM-SHA-256 login exchange."""

    def __init__(self, password: str) -> None:
        """Start an exchange with `password`."""

    def client_first(self) -> bytes:
        """Return the first message to send."""

    def client_final(self, server_first: bytes) -> bytes:
        """Take the server's first message and return the final client message."""

    def verify(self, server_final: bytes) -> None:
        """Check the server's last message; raise `WireError` if the signature is wrong."""

def copy_data(data: bytes) -> bytes:
    """Build a CopyData message carrying `data`."""

def copy_done() -> bytes:
    """Build the CopyDone message."""

def copy_fail(message: str) -> bytes:
    """Build a CopyFail message; raise `WireError` if `message` has a NUL byte."""

class CopyIn:
    """Encodes binary COPY data for columns of the given type oids."""

    def __init__(self, oids: list[int]) -> None:
        """Start an encoder for one column per oid."""

    @property
    def size(self) -> int:
        """The number of buffered bytes."""

    def header(self) -> bytes:
        """Return the stream header."""

    def row(self, values: tuple[Any, ...] | list[Any]) -> None:
        """Append one row to the buffer.

        Raises `ValueError` for a wrong length or a value that does not fit
        its column (the message names the column); the buffer is then unchanged.
        """

    def take(self) -> bytes:
        """Return the buffered bytes and clear the buffer."""

    def trailer(self) -> bytes:
        """Return the stream trailer."""

class CopyOut:
    """Decodes binary COPY data into rows."""

    def __init__(self, oids: list[int], max_row: int = ...) -> None:
        """Start a decoder for one column per oid; refuse a row over `max_row` bytes."""

    def feed(self, chunk: bytes) -> list[tuple[Any, ...]]:
        """Add a chunk and return the rows it completes. Raises `WireError`."""

    def finish(self) -> None:
        """Raise `WireError` if the stream did not end with its trailer."""
