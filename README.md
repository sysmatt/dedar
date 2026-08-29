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
- **Hashing**: BLAKE3, chosen for speed plus cryptographic collision
  resistance -- every chunk is hashed regardless of hit/miss, so hashing
  speed matters, and a hash collision would mean two different chunks
  treated as identical (wrong bytes served on extract), so the hash needs
  to actually resist that. See [Hash collision safety](#hash-collision-safety)
  below for how `create` guards against that possibility by default.
- **Index**: SQLite in WAL mode with batched commits, instead of an
  in-memory pickle snapshot (no live cross-process dedup, and a full index
  load up front) or a memcached layer (an external service to run). WAL
  mode gives concurrent readers without blocking a writer, so multiple
  `dedar create` runs against the same repo dedup against each other live.
- **Shard storage**: kept the original's spirit -- append-only bucket files
  that never need in-place rewrites -- but bucket ids are small integers
  issued from a counter table in the index's own SQLite database (via its
  normal row-locking) rather than UUIDs, since concurrent writers already
  need that database for shard lookups anyway. Bucket filenames and the
  index's per-shard storage overhead both shrink as a result.
- **Receipt format**: JSON-lines + gzip instead of a fixed tab-separated
  layout, so it can grow new fields later.
- **Streaming, bounded memory**: reads input in bounded windows and chunks
  each window in turn, rather than buffering the whole input first.
  Memory use stays flat (tens of MB) regardless of whether the input is a
  few KB or several TB -- the original handled large inputs by chunking a
  live stream directly; an earlier pass at this rewrite briefly regressed
  that by buffering piped input to a temp file so a chunking library could
  mmap it, which doesn't scale (see the disk-quota story in project
  history) and was replaced with this approach.
- **CLI**: clean one-line error messages for expected failures (a receipt
  that already exists, a missing file, a malformed config) instead of a
  raw Python traceback; `-D`/`--debug` still shows the full traceback.
  `--stats`/`--stats-every` prints a live throughput/progress table (see
  below). `--help` documents REPO/RECEIPT concepts and flag ordering, not
  just flag names.

## Install

Requires Python 3.11+ (uses `tomllib` for config, stdlib since 3.11).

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

## Hash collision safety

`shards.digest` is deliberately not a unique index (kept from the
original tool, whose schema comment called this out explicitly: `-- Not
unique!`): a real BLAKE3 collision would mean two genuinely different
chunks sharing a digest, and the schema needs to be able to represent
that as two separate rows rather than structurally forbid it.

By default, `dedar create` reads a candidate's actual bytes back and
compares them before trusting a digest match as a dedup hit. If they ever
differ, the chunk is stored as its own new shard under the same digest,
a warning is logged, and the `COLLISIONS` column in `--stats` (see below)
counts it -- it should always read `0`.

`--no-hash-check` skips that extra read for a ~20% `create` speed gain,
at the cost of that safety net -- a real collision would then go
undetected until (if ever) the whole-file digest check at `extract` time
catches the corruption after already serving the wrong bytes. With
`--no-hash-check`, `--stats`'s `COLLISIONS` column reads `n/a` rather than
`0`, since that mode never compares bytes and so has no way to know
whether one occurred.

## Standalone recovery (`--generate-extractor`)

Reconstructing a receipt only ever needs `gzip`, `json`, and plain file
I/O -- all stdlib. The only reason `dedar extract` itself needs anything
beyond that is the optional BLAKE3 digest verification. So, at `create`
time:

```
dedar create -d REPO_DIR -f receipt.gz --generate-extractor recover.py SOURCE_FILE
```

also writes a small (~20 line), self-contained, executable Python script
to `recover.py` that reconstructs that one receipt with **no `dedar`
package and no third-party dependencies** -- just `python3 recover.py >
output`. It's additive (the receipt still gets written normally), skips
digest verification (no BLAKE3), and embeds `REPO_DIR`/`RECEIPT` exactly
as given to `-d`/`-f` (relative stays relative, absolute stays absolute).
Generating it at `create` time, alongside the backup itself, means the
recovery bundle (repo directory + receipt + this script) is complete from
the moment it's made, rather than something you have to remember to add
later -- it outlives any dependency on `dedar` itself still being
installable, or even still existing.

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
| `COLLISIONS` | Digest matches whose bytes actually differed once compared (see [hash collision safety](#hash-collision-safety) below) -- should always be `0`. Shows `n/a` with `--no-hash-check`, since that mode never compares bytes and so has no way to know |
| `SAVE`    | Live dedup ratio: `(BYTES - WROTE) / BYTES` |

`extract`-only columns:

| Column | Meaning |
|--------|---------|
| `READ` | Actual bytes read from shard storage (once per shard reference, regardless of repeat count -- the real disk read volume) |

## Tests

```
./.venv/bin/pytest
```
