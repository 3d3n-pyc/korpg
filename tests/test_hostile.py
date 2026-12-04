"""Hostile server data must raise an error, never crash the process."""

from __future__ import annotations

import struct
import sys

import pytest

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from test_core import datarow, feed_all, msg, rowdesc  # noqa: E402


def _nested(depth: int) -> bytes:
    """Builds an int4 array value nested `depth` arrays deep."""
    parts = [struct.pack(">iiiiii", 1, 0, 1007, 1, 1, 12 + 24 * (k - 1)) for k in range(depth, 0, -1)]
    parts.append(struct.pack(">iii", 0, 0, 23))
    return b"".join(parts)


@pytest.mark.parametrize("depth", [2, 50, 20000])
def test_array_of_arrays_is_rejected(depth: int) -> None:
    data = rowdesc([("a", 1007)]) + datarow([_nested(depth)]) + msg(b"C", b"SELECT 1\0") + msg(b"Z", b"I")
    with pytest.raises(Exception, match="array"):
        feed_all(data, max_message=64 << 20)
