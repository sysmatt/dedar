"""Receipt files: the manifest needed to reconstruct a deduplicated file.

Same spirit as the original (a small, gzip-compressed, append-only,
human-inspectable manifest) but JSON-lines instead of a fixed tab-separated
layout, so it can grow new fields later without a bespoke parser rewrite.

Line 1 is a JSON header (hash algorithm, chunker params, creation time).
Each following line is either a 4-element shard reference
`[bucket, offset, length, repeat_count]`, or a JSON object footer carrying
the whole-file digest. Consecutive identical shard references are
collapsed into one line with an incremented repeat count, same trick the
original used to cheaply handle long runs of an identical chunk (e.g. runs
of zero bytes).
"""

from __future__ import annotations

import gzip
import json
import time
from pathlib import Path
from typing import Iterator, Optional, Tuple

FORMAT_VERSION = 1


class ReceiptWriter:
    def __init__(self, path: Path, *, hash_algorithm: str, chunker_params: dict):
        path = Path(path)
        if path.exists():
            raise FileExistsError(
                f"Receipt file already exists: {path} "
                "(pick a different --file, or remove the existing one first)"
            )
        self._fh = gzip.open(path, "wt", encoding="utf-8")
        header = {
            "type": "dedar-receipt",
            "version": FORMAT_VERSION,
            "created": time.time(),
            "hash_algorithm": hash_algorithm,
            "chunker": chunker_params,
        }
        self._fh.write(json.dumps(header) + "\n")
        self._pending: Optional[Tuple[int, int, int, int]] = None

    def add_shard_ref(self, bucket: int, offset: int, length: int) -> None:
        if self._pending is not None:
            p_bucket, p_offset, p_length, p_count = self._pending
            if (p_bucket, p_offset, p_length) == (bucket, offset, length):
                self._pending = (p_bucket, p_offset, p_length, p_count + 1)
                return
            self._flush_pending()
        self._pending = (bucket, offset, length, 1)

    def _flush_pending(self) -> None:
        if self._pending is not None:
            self._fh.write(json.dumps(list(self._pending)) + "\n")
            self._pending = None

    def set_digest(self, digest_hex: str) -> None:
        self._flush_pending()
        self._fh.write(json.dumps({"type": "footer", "digest": digest_hex}) + "\n")

    def close(self) -> None:
        self._flush_pending()
        self._fh.close()

    def __enter__(self) -> "ReceiptWriter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class ReceiptReader:
    def __init__(self, path: Path):
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"Receipt file not found: {path}")
        self._fh = gzip.open(path, "rt", encoding="utf-8")
        self.header = json.loads(self._fh.readline())
        self.footer: Optional[dict] = None

    def __iter__(self) -> Iterator[Tuple[int, int, int, int]]:
        for line in self._fh:
            rec = json.loads(line)
            if isinstance(rec, dict):
                if rec.get("type") == "footer":
                    self.footer = rec
                continue
            bucket, offset, length, count = rec
            yield bucket, offset, length, count

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> "ReceiptReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
