# dedar

A content-defined-chunking file deduplicator/archiver.

`dedar create` splits an input file (or stdin) into content-defined chunks
("shards"), stores each distinct shard once in an append-only bucket file,
and writes a small gzip-compressed **receipt** describing how to
reconstruct the original from those shards. `dedar extract` replays a
receipt back into the original bytes and verifies a whole-file digest.

This is a from-scratch modernization of an old Python 2 prototype (kept in
`ATTIC/`, untracked, for reference only). Notable differences from the
original:

- **Chunking**: real content-defined chunking (FastCDC) instead of fixed-size
  chunks. Boundaries move with the content, so an insertion/deletion
  upstream only disturbs the chunks touching the edit. A run of
  `null_trigger_size` (default 32) or more null bytes is still forced into
  its own chunk -- a generalized, non-tar-specific version of the original
  tool's null-byte hack, recovering dedup alignment for any format that
  pads/separates segments with nulls (tar included), not just tar.
- **Hashing**: BLAKE3.
- **Index**: SQLite in WAL mode with batched commits, instead of an
  in-memory pickle snapshot (no live cross-process dedup, and a full index
  load up front) or a memcached layer (an external service to run). WAL
  mode gives concurrent readers without blocking a writer, so multiple
  `dedar create` runs against the same repo dedup against each other live.
- **Shard storage**: kept from the original — append-only, UUID-named
  bucket files, so concurrent writers never collide on a shared mutable
  file.
- **Receipt format**: JSON-lines + gzip instead of a fixed tab-separated
  layout, so it can grow new fields later.

## Install

```
pipx install --global .
```

or, for local development:

```
python3 -m venv .venv
./.venv/bin/pip install -e . pytest
```

## Usage

```
dedar create -d REPO_DIR -f receipt.gz SOURCE_FILE
dedar create -d REPO_DIR -f receipt.gz -            # read from stdin

dedar extract -d REPO_DIR -f receipt.gz > SOURCE_FILE
```

`REPO_DIR` holds the shard index (`index.sqlite3`) and shard bucket files;
it's created if it doesn't exist. An optional `dedar.toml` in `REPO_DIR`
can override chunking/storage defaults -- see `dedar.toml.example` for the
full list of options and what they do.

## Stats output (`--stats`)

`dedar --stats create ...` (or `extract`) prints a periodic table of
throughput/progress to stderr, independent of `-v`/`-D` logging.
`--stats-every SECONDS` controls how often a new row appears (default 10).
A header is always shown immediately when `--stats` starts, reprinted
every 10 rows, and shown once more immediately before the guaranteed final
row when the run finishes -- so the closing totals are always
self-describing even after a long run with many rows in between.

Columns common to both `create` and `extract`:

| Column  | Meaning |
|---------|---------|
| `TIME`  | Elapsed time, `HH:MM:SS` |
| `BYTES` | Total bytes processed so far (input read for `create`; output written for `extract`) |
| `RATE`  | Throughput since the previous row |
| `AVG`   | Throughput averaged over the whole run |

`create`-only columns:

| Column    | Meaning |
|-----------|---------|
| `DEDUP`   | Chunks that matched an already-known shard (a dedup hit) |
| `STORED`  | Chunks newly stored (not previously seen) |
| `WROTE`   | Actual bytes written to new shard buckets (only for newly stored chunks -- the real disk write volume) |
| `BUCKETS` | New shard bucket files created this run |
| `NULLS`   | Chunks produced by a null-run forced cut (see `null_trigger_size` in `dedar.toml.example`) |
| `SAVE`    | Live dedup ratio: `(BYTES - WROTE) / BYTES` |

`extract`-only columns:

| Column | Meaning |
|--------|---------|
| `READ` | Actual bytes read from shard storage (once per shard reference, regardless of repeat count -- the real disk read volume) |

## Tests

```
./.venv/bin/pytest
```
