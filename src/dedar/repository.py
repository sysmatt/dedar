from __future__ import annotations

from pathlib import Path

from .config import Config
from .index import ShardIndex
from .storage import ShardStore


class Repository:
    """A shard-store + index pair rooted at one directory on disk."""

    def __init__(self, repo_dir: Path):
        self.repo_dir = Path(repo_dir)
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.config = Config.load(self.repo_dir)
        self.index = ShardIndex(self.repo_dir, commit_batch=self.config.index_commit_batch)
        self.store = ShardStore(
            self.repo_dir,
            bucket_max_size=self.config.shard_bucket_max_size,
            allocate_bucket_id=self.index.next_bucket_id,
            max_open_readers=self.config.max_open_shard_files,
        )

    def close(self) -> None:
        self.index.close()
        self.store.close()

    def __enter__(self) -> "Repository":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
