from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

CONFIG_FILENAME = "dedar.toml"

_DEFAULTS = {
    "chunk_avg_size": 8192,
    "chunk_min_size": None,
    "chunk_max_size": None,
    "null_trigger_size": 32,
    "shard_bucket_max_size": 256 * 1024 * 1024,
    "max_open_shard_files": 64,
    "index_commit_batch": 500,
}


@dataclass
class Config:
    chunk_avg_size: int = 8192
    chunk_min_size: int | None = None
    chunk_max_size: int | None = None
    null_trigger_size: int = 32
    shard_bucket_max_size: int = 256 * 1024 * 1024
    max_open_shard_files: int = 64
    index_commit_batch: int = 500

    @classmethod
    def load(cls, repo_dir: Path) -> "Config":
        cfg_path = Path(repo_dir) / CONFIG_FILENAME
        data = {}
        if cfg_path.exists():
            with open(cfg_path, "rb") as fh:
                try:
                    data = tomllib.load(fh)
                except tomllib.TOMLDecodeError as exc:
                    raise ValueError(f"Malformed config file {cfg_path}: {exc}") from exc
        merged = {**_DEFAULTS, **data}
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in merged.items() if k in known})
