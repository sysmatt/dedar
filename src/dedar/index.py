"""Shard index: digest -> (bucket, offset, length), plus bucket id issuance.

SQLite in WAL mode, with shard-digest inserts batched into periodic
commits rather than committing after every single shard. The original
tool committed once per shard on a non-WAL journal, which was close to
worst-case for a disk-backed transactional store (a journal file
created/removed for every ~8KB chunk). WAL mode also lets concurrent
processes read the index without blocking a writer, so multiple
`dedar create` runs against the same repo dedup against each other live
-- the thing that pushed the original towards memcached.

Bucket ids are small integers (not UUIDs) allocated from a `buckets`
counter table in this same database, via SQLite's own row-locking --
the same guarantee that already makes concurrent `shards` inserts safe.
Unlike the batched shard inserts, each bucket id allocation commits
immediately: it only happens once per bucket rotation (roughly once per
`shard_bucket_max_size` of new data), so the extra commit is cheap, and
committing it right away means a crash can never cause a later run to be
handed back an id whose file may already have bytes in it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional, Tuple

INDEX_FILENAME = "index.sqlite3"

_SHARDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS shards (
    digest BLOB PRIMARY KEY,
    bucket INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL
);
"""

_BUCKETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets (
    id INTEGER PRIMARY KEY
);
"""


class ShardIndex:
    def __init__(self, repo_dir: Path, commit_batch: int = 500):
        self.path = Path(repo_dir) / INDEX_FILENAME
        self.commit_batch = commit_batch
        self._pending = 0

        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute(_SHARDS_SCHEMA)
        self.conn.execute(_BUCKETS_SCHEMA)
        self.conn.commit()

    def lookup(self, digest: bytes) -> Optional[Tuple[int, int, int]]:
        row = self.conn.execute(
            "SELECT bucket, offset, length FROM shards WHERE digest = ?", (digest,)
        ).fetchone()
        return tuple(row) if row else None

    def insert(self, digest: bytes, bucket: int, offset: int, length: int) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO shards (digest, bucket, offset, length) "
            "VALUES (?, ?, ?, ?)",
            (digest, bucket, offset, length),
        )
        self._pending += 1
        if self._pending >= self.commit_batch:
            self.flush()

    def next_bucket_id(self) -> int:
        """Atomically allocate a new, globally-unique bucket id."""
        cur = self.conn.execute("INSERT INTO buckets DEFAULT VALUES")
        self.conn.commit()
        return cur.lastrowid

    def flush(self) -> None:
        if self._pending:
            self.conn.commit()
            self._pending = 0

    def close(self) -> None:
        self.flush()
        self.conn.close()
