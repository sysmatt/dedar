"""Hash-collision safety net: a digest match is only trusted after
comparing actual bytes, unless hash_check=False. A genuine BLAKE3
collision is computationally infeasible to construct for a test, so these
tests plant a bogus index row under a real digest instead -- from the
code's point of view (digest matches, bytes differ) that's indistinguishable
from an actual collision.
"""

import io
import os

from dedar import archiver, hashing
from dedar.index import ShardIndex
from dedar.repository import Repository


def test_index_lookup_returns_a_list(tmp_path):
    idx = ShardIndex(tmp_path)
    try:
        assert idx.lookup(b"\x00" * 32) == []
        idx.insert(b"\x01" * 32, 1, 0, 10)
        assert idx.lookup(b"\x01" * 32) == [(1, 0, 10)]
    finally:
        idx.close()


def test_index_allows_multiple_rows_for_the_same_digest(tmp_path):
    # The schema must not enforce digest uniqueness -- see index.py's
    # module docstring for why.
    idx = ShardIndex(tmp_path)
    try:
        digest = b"\x02" * 32
        idx.insert(digest, 1, 0, 10)
        idx.insert(digest, 2, 0, 20)
        idx.flush()
        assert sorted(idx.lookup(digest)) == [(1, 0, 10), (2, 0, 20)]
    finally:
        idx.close()


def test_collision_detected_and_stored_as_separate_shard(tmp_path, caplog):
    repo_dir = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    # Smaller than the default min_size (avg_size//4 = 2048), so this is
    # guaranteed to be chunked as exactly one chunk -- its digest is
    # deterministic and known ahead of time.
    payload = os.urandom(100)
    real_digest = hashing.digest(payload)

    with Repository(repo_dir) as repo:
        bogus_bucket, bogus_offset, bogus_length, _ = repo.store.write(b"not the real payload")
        repo.index.insert(real_digest, bogus_bucket, bogus_offset, bogus_length)
        repo.index.flush()

        with caplog.at_level("WARNING"):
            archiver.create(repo, receipt, io.BytesIO(payload))
        assert "Hash collision" in caplog.text

        candidates = repo.index.lookup(real_digest)
        assert len(candidates) == 2  # the bogus row, plus a new correct one

    with Repository(repo_dir) as repo:
        out = io.BytesIO()
        assert archiver.extract(repo, receipt, out) is True
        assert out.getvalue() == payload  # correctly served the real bytes


def test_no_hash_check_trusts_a_collision_blindly(tmp_path):
    repo_dir = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    payload = os.urandom(100)
    bogus_bytes = b"x" * 100
    real_digest = hashing.digest(payload)

    with Repository(repo_dir) as repo:
        bogus_bucket, bogus_offset, bogus_length, _ = repo.store.write(bogus_bytes)
        repo.index.insert(real_digest, bogus_bucket, bogus_offset, bogus_length)
        repo.index.flush()

        archiver.create(repo, receipt, io.BytesIO(payload), hash_check=False)

        # Nothing new stored -- the bogus row was trusted without checking.
        assert repo.index.lookup(real_digest) == [(bogus_bucket, bogus_offset, bogus_length)]

    with Repository(repo_dir) as repo:
        out = io.BytesIO()
        # The whole-file digest check at extract time still catches the
        # corruption eventually -- just after already serving wrong bytes,
        # and only because this test's receipt records the real payload's
        # digest while the stored bytes are the bogus ones.
        ok = archiver.extract(repo, receipt, out)
        assert ok is False
        assert out.getvalue() == bogus_bytes
