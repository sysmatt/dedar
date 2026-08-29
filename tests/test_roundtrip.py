import io
import os

import pytest

from dedar import archiver
from dedar.repository import Repository


def _write_input(path, *blocks):
    with open(path, "wb") as f:
        for b in blocks:
            f.write(b)


def test_roundtrip_basic(tmp_path):
    repo_dir = tmp_path / "repo"
    src = tmp_path / "input.bin"
    receipt = tmp_path / "receipt.gz"

    block = os.urandom(50_000)
    _write_input(src, block, os.urandom(10_000), block, os.urandom(5_000))

    with Repository(repo_dir) as repo:
        digest = archiver.create(repo, receipt, src)

    with Repository(repo_dir) as repo:
        out = io.BytesIO()
        assert archiver.extract(repo, receipt, out) is True
        assert out.getvalue() == src.read_bytes()

    assert len(digest) == 64  # blake3 hex digest


def test_dedup_across_runs_reuses_shards(tmp_path):
    repo_dir = tmp_path / "repo"
    block = os.urandom(50_000)

    src1 = tmp_path / "a.bin"
    _write_input(src1, block, os.urandom(1_000))
    receipt1 = tmp_path / "a.receipt.gz"

    src2 = tmp_path / "b.bin"
    _write_input(src2, block, os.urandom(1_000))
    receipt2 = tmp_path / "b.receipt.gz"

    with Repository(repo_dir) as repo:
        archiver.create(repo, receipt1, src1)
        buckets_after_first = list(repo_dir.glob("bucket.*"))
        archiver.create(repo, receipt2, src2)
        buckets_after_second = list(repo_dir.glob("bucket.*"))

    # The shared `block` shouldn't cause a second copy of that data to be
    # written; bucket file set shouldn't need to grow much for the second
    # (mostly-duplicate) input.
    assert len(buckets_after_second) == len(buckets_after_first)


def test_extract_detects_digest_mismatch(tmp_path):
    repo_dir = tmp_path / "repo"
    src = tmp_path / "input.bin"
    receipt = tmp_path / "receipt.gz"
    _write_input(src, os.urandom(20_000))

    with Repository(repo_dir) as repo:
        archiver.create(repo, receipt, src)

    # Corrupt one of the shard bucket files after the fact.
    bucket = next(repo_dir.glob("bucket.*"))
    data = bytearray(bucket.read_bytes())
    data[0] ^= 0xFF
    bucket.write_bytes(bytes(data))

    with Repository(repo_dir) as repo:
        out = io.BytesIO()
        assert archiver.extract(repo, receipt, out) is False


def test_stdin_like_stream_is_chunked_correctly(tmp_path):
    repo_dir = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    payload = os.urandom(300_000)

    with Repository(repo_dir) as repo:
        archiver.create(repo, receipt, io.BytesIO(payload))

    with Repository(repo_dir) as repo:
        out = io.BytesIO()
        assert archiver.extract(repo, receipt, out) is True
        assert out.getvalue() == payload


def test_create_refuses_to_overwrite_existing_receipt(tmp_path):
    repo_dir = tmp_path / "repo"
    src = tmp_path / "input.bin"
    receipt = tmp_path / "receipt.gz"
    _write_input(src, os.urandom(1_000))

    with Repository(repo_dir) as repo:
        archiver.create(repo, receipt, src)
        with pytest.raises(FileExistsError):
            archiver.create(repo, receipt, src)
