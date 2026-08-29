"""Create/extract logic: wires chunker + hashing + index + storage + receipt
together.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import IO, Optional, Union

from . import hashing
from .chunker import chunk_file
from .receipt import ReceiptReader, ReceiptWriter
from .repository import Repository
from .stats import Stats

logger = logging.getLogger("dedar")


def create(
    repo: Repository,
    receipt_path: Path,
    source: Union[str, Path, IO[bytes]],
    *,
    stats: Optional[Stats] = None,
) -> str:
    """Chunk, dedup, and store `source`; write a receipt at `receipt_path`.

    Returns the whole-input BLAKE3 hex digest.
    """
    cfg = repo.config
    stats = stats if stats is not None else Stats(enabled=False)
    file_hasher = hashing.new_hasher()

    with ReceiptWriter(
        receipt_path,
        hash_algorithm=hashing.ALGORITHM,
        chunker_params={
            "avg_size": cfg.chunk_avg_size,
            "min_size": cfg.chunk_min_size,
            "max_size": cfg.chunk_max_size,
            "null_trigger_size": cfg.null_trigger_size,
        },
    ) as writer:
        for chunk in chunk_file(
            source,
            avg_size=cfg.chunk_avg_size,
            min_size=cfg.chunk_min_size,
            max_size=cfg.chunk_max_size,
            null_trigger_size=cfg.null_trigger_size,
        ):
            file_hasher.update(chunk.data)
            digest = hashing.digest(chunk.data)

            if chunk.is_null:
                stats.incr("null_cuts")

            existing = repo.index.lookup(digest)
            if existing is not None:
                bucket, offset, length = existing
                stats.incr("chunks_deduped")
            else:
                bucket, offset, length, is_new_bucket = repo.store.write(chunk.data)
                repo.index.insert(digest, bucket, offset, length)
                stats.incr("chunks_stored")
                stats.incr("bytes_stored", chunk.length)
                if is_new_bucket:
                    stats.incr("shard_files_created")

            writer.add_shard_ref(bucket, offset, length)
            stats.incr("bytes", chunk.length)

        file_digest = file_hasher.hexdigest()
        writer.set_digest(file_digest)

    repo.index.flush()
    stats.finish()
    logger.info("Wrote receipt %s (digest=%s)", receipt_path, file_digest)
    return file_digest


def extract(
    repo: Repository,
    receipt_path: Path,
    dest: IO[bytes],
    *,
    stats: Optional[Stats] = None,
) -> bool:
    """Reconstruct the original file from a receipt, writing to `dest`.

    Returns True if the reconstructed digest matches the recorded one (or
    none was recorded), False on mismatch.
    """
    stats = stats if stats is not None else Stats(enabled=False)
    file_hasher = hashing.new_hasher()

    with ReceiptReader(receipt_path) as reader:
        for bucket, offset, length, count in reader:
            data = repo.store.read(bucket, offset, length)
            stats.incr("bytes_read", length)
            for _ in range(count):
                dest.write(data)
                file_hasher.update(data)
            stats.incr("bytes", length * count)
        footer = reader.footer

    stats.finish()

    expected = footer.get("digest") if footer else None
    actual = file_hasher.hexdigest()
    if expected is None:
        logger.warning("Receipt has no recorded digest; skipping verification")
        return True
    if expected == actual:
        logger.info("Digest OK: %s", actual)
        return True
    logger.warning("Digest MISMATCH: expected=%s actual=%s", expected, actual)
    return False
