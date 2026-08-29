"""Shard/file hashing. BLAKE3 only, for now.

Kept as a thin module (rather than a hashlib-style algorithm-name dispatch
like the original tool had) since the algorithm is also recorded in each
receipt's header -- if we ever need to support more than one, dispatch can
grow here without touching callers.
"""

from __future__ import annotations

import blake3

ALGORITHM = "blake3"


def new_hasher():
    return blake3.blake3()


def digest(data: bytes) -> bytes:
    return blake3.blake3(data).digest()
