# SPDX-License-Identifier: Apache-2.0
"""File fingerprints (BLAKE3).

partial hash: first 64 KB + last 64 KB (+ the size). Files of 128 KB or less are read whole,
              so for them the partial hash *is* a full-content hash and both are returned.
full hash:    the whole file, read in 1 MB chunks.
"""

from __future__ import annotations

from blake3 import blake3

EDGE = 64 * 1024
CHUNK = 1024 * 1024


def partial_hash(path: str, size: int) -> tuple[str, str | None]:
    """Return (partial_hash, full_hash_or_None)."""
    with open(path, "rb") as fh:
        if size <= 2 * EDGE:
            data = fh.read()
            digest = blake3(data).hexdigest()
            return digest, digest
        h = blake3()
        h.update(size.to_bytes(8, "little"))
        h.update(fh.read(EDGE))
        fh.seek(-EDGE, 2)
        h.update(fh.read(EDGE))
        return h.hexdigest(), None


def full_hash(path: str, on_chunk=None) -> str:
    """`on_chunk()` is called after every 1 MB (used to pause/stop inside very large files)."""
    h = blake3()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
            if on_chunk is not None:
                on_chunk()
    return h.hexdigest()
