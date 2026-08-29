"""Append-only shard bucket storage.

Shard bytes are appended to "bucket" files that roll over past a
configured max size. Buckets are named by a small integer id, allocated
by the caller-supplied `allocate_bucket_id` callback (see index.py's
`ShardIndex.next_bucket_id`) rather than minted here -- that keeps this
module from needing to know anything about SQLite/the index, while still
getting ids that are safely unique across concurrent writers via the
index's own row-locking. Multiple processes can still write new buckets
at the same time with no shared mutable *file* -- only the id allocation
itself is coordinated, and that's a single cheap transaction per bucket
rotation, not per shard.
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO, Callable, Dict, Optional, Tuple

BUCKET_PREFIX = "bucket."


class ShardStore:
    def __init__(
        self,
        repo_dir: Path,
        bucket_max_size: int,
        allocate_bucket_id: Callable[[], int],
        max_open_readers: int = 64,
    ):
        self.repo_dir = Path(repo_dir)
        self.bucket_max_size = bucket_max_size
        self.max_open_readers = max_open_readers
        self._allocate_bucket_id = allocate_bucket_id

        self._write_bucket_id: Optional[int] = None
        self._write_handle: Optional[BinaryIO] = None
        self._read_handles: Dict[int, BinaryIO] = {}

    def _bucket_path(self, bucket_id: int) -> Path:
        return self.repo_dir / f"{BUCKET_PREFIX}{bucket_id}"

    def _ensure_writer(self) -> bool:
        """Open a new bucket file if needed. Returns True if it did."""
        needs_new = self._write_handle is None or self._write_handle.tell() >= self.bucket_max_size
        if needs_new:
            if self._write_handle is not None:
                self._write_handle.close()
            self._write_bucket_id = self._allocate_bucket_id()
            self._write_handle = open(self._bucket_path(self._write_bucket_id), "ab")
        return needs_new

    def write(self, data: bytes) -> Tuple[int, int, int, bool]:
        """Append `data` to the current bucket.

        Returns (bucket_id, offset, length, is_new_bucket) -- the last
        element tells the caller whether this write just opened a brand
        new bucket file, so it can track that without ShardStore needing
        to know anything about stats/reporting itself.
        """
        is_new_bucket = self._ensure_writer()
        offset = self._write_handle.tell()
        self._write_handle.write(data)
        return self._write_bucket_id, offset, len(data), is_new_bucket

    def read(self, bucket_id: int, offset: int, length: int) -> bytes:
        # If this bucket is still the active write target, its Python-level
        # write buffer may hold bytes not yet visible to a separate read
        # handle on the same file -- flush before reading. Only relevant
        # since hash_check can now read a shard back within the same
        # create() run that's still writing to this same bucket; any
        # bucket that's already rotated away from is fully flushed and
        # closed the moment that happens (see _ensure_writer).
        if bucket_id == self._write_bucket_id and self._write_handle is not None:
            self._write_handle.flush()

        handle = self._read_handles.get(bucket_id)
        if handle is None:
            path = self._bucket_path(bucket_id)
            if not path.exists():
                raise FileNotFoundError(f"Missing shard bucket: {path}")
            handle = open(path, "rb")
            if len(self._read_handles) >= self.max_open_readers:
                for h in self._read_handles.values():
                    h.close()
                self._read_handles.clear()
            self._read_handles[bucket_id] = handle
        handle.seek(offset)
        data = handle.read(length)
        if len(data) != length:
            raise IOError(
                f"Short read from bucket {bucket_id} at offset {offset}: "
                f"wanted {length} bytes, got {len(data)}"
            )
        return data

    def close(self) -> None:
        if self._write_handle is not None:
            self._write_handle.close()
            self._write_handle = None
        for h in self._read_handles.values():
            h.close()
        self._read_handles.clear()
