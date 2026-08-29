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

`digest` is intentionally NOT a primary key / unique constraint, even
though in practice it almost always identifies exactly one shard: a
cryptographic hash collision would mean two genuinely different chunks
sharing a digest, and the schema needs to be able to represent that (as
two separate rows) rather than structurally forbid it. archiver.create's
hash_check reads a candidate's actual bytes back and compares them before
trusting a digest match; if that ever fails, the new chunk is stored as
its own row under the same digest rather than silently treated as a
duplicate. Same approach the original tool used (its schema comment
called this out explicitly: "-- Not unique!").
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import List, Tuple

INDEX_FILENAME = "index.sqlite3"

_SHARDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS shards (
    digest BLOB NOT NULL,
    bucket INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL
);
"""

_SHARDS_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS shards_digest_idx ON shards (digest);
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
        self.conn.execute(_SHARDS_INDEX_SCHEMA)
        self.conn.execute(_BUCKETS_SCHEMA)
        self.conn.commit()

    def lookup(self, digest: bytes) -> List[Tuple[int, int, int]]:
        """Every (bucket, offset, length) stored under `digest`.

        Normally zero or one rows; more than one only happens on a
        genuine hash collision. Callers that care about that (see
        archiver.create's hash_check) read each candidate's actual bytes
        back and compare before trusting a match.
        """
        rows = self.conn.execute(
            "SELECT bucket, offset, length FROM shards WHERE digest = ?", (digest,)
        ).fetchall()
        return [tuple(row) for row in rows]

    def insert(self, digest: bytes, bucket: int, offset: int, length: int) -> None:
        self.conn.execute(
            "INSERT INTO shards (digest, bucket, offset, length) VALUES (?, ?, ?, ?)",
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
