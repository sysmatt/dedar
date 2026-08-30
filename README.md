# dedar

A content-defined-chunking file deduplicator/archiver.

`dedar -c` splits a file (or stdin) into content-defined chunks
("shards"), stores each distinct shard once in an append-only bucket
file, and writes a small gzip-compressed **receipt** describing how to
reconstruct the original from those shards. `dedar -x` replays a receipt
back into the original bytes and verifies a whole-file digest.

Chunk boundaries are determined by content (FastCDC), not fixed offsets,
so an insertion or deletion upstream only disturbs the chunks touching
the edit -- everything else still dedups against what's already stored.
A run of `null_trigger_size` (default 32) or more null bytes is forced
into its own chunk, which recovers good dedup alignment on formats that
pad or separate segments with nulls (tar included).

Shards are content-addressed by a BLAKE3 digest and stored in a
repository directory alongside a SQLite index (`index.sqlite3`) mapping
digest -> shard location. Multiple `dedar -c` runs against the same repo
dedup against each other live, including concurrently.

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

Pick exactly one mode, `-c` or `-x`, same as `tar`. Every other flag
(`-d`, `-f`, `--stats`, etc.) can go anywhere on the command line, in any
order, before or after `-c`/`-x`.

```
dedar -c -d REPO_DIR -f receipt.gz SOURCE_FILE
dedar -c -d REPO_DIR -f receipt.gz -            # read from stdin

dedar -x -d REPO_DIR -f receipt.gz > SOURCE_FILE
```

`REPO_DIR` holds the shard index and shard bucket files; it's created if
it doesn't exist. An optional `dedar.toml` in `REPO_DIR` overrides
chunking/storage defaults -- see `dedar.toml.example` for the full list
of options and what they do.

## Hash collision safety

`shards.digest` is not a unique index: a BLAKE3 collision would mean two
genuinely different chunks sharing a digest, and the schema needs to be
able to represent that as two separate rows rather than structurally
forbid it.

By default, `dedar -c` reads a candidate's actual bytes back and compares
them before trusting a digest match as a dedup hit. If they ever differ,
the chunk is stored as its own new shard under the same digest, a warning
is logged, and the `COLLISIONS` column in `--stats` (see below) counts it
-- it should always read `0`.

`--no-hash-check` skips that extra read for a ~20% `-c` speed gain, at the
cost of that safety net -- a real collision would then go undetected
until (if ever) the whole-file digest check at `-x` time catches the
corruption, after already serving the wrong bytes. With `--no-hash-check`,
`--stats`'s `COLLISIONS` column reads `n/a` rather than `0`, since that
mode never compares bytes and so has no way to know whether one occurred.

## Standalone recovery (`--generate-extractor`)

Reconstructing a receipt only ever needs `gzip`, `json`, and plain file
I/O -- all stdlib. The only reason `dedar -x` itself needs anything
beyond that is the optional BLAKE3 digest verification. So, at `-c` time:

```
dedar -c -d REPO_DIR -f receipt.gz --generate-extractor recover.py SOURCE_FILE
```

also writes a small (~20 line), self-contained, executable Python script
to `recover.py` that reconstructs that one receipt with **no `dedar`
package and no third-party dependencies** -- just `python3 recover.py >
output`. It's additive (the receipt still gets written normally), skips
digest verification (no BLAKE3), and embeds `REPO_DIR`/`RECEIPT` exactly
as given to `-d`/`-f` (relative stays relative, absolute stays absolute).
Generating it at `-c` time, alongside the backup itself, means the
recovery bundle (repo directory + receipt + this script) is complete from
the moment it's made, rather than something you have to remember to add
later.

## Stats output (`--stats`)

`dedar --stats -c ...` (or `-x`) prints a periodic table of
throughput/progress to stderr, independent of `-v`/`-D` logging.
`--stats-every SECONDS` controls how often a new row appears (default 10).
A header is always shown immediately when `--stats` starts, reprinted
every 10 rows, and shown once more immediately before the guaranteed final
row when the run finishes -- so the closing totals are always
self-describing even after a long run with many rows in between.

Columns common to both `-c` and `-x`:

| Column  | Meaning |
|---------|---------|
| `TIME`  | Elapsed time, `HH:MM:SS` |
| `BYTES` | Total bytes processed so far (input read for `-c`; output written for `-x`) |
| `RATE`  | Throughput since the previous row |
| `AVG`   | Throughput averaged over the whole run |

`-c`-only columns:

| Column    | Meaning |
|-----------|---------|
| `DEDUP`   | Chunks that matched an already-known shard (a dedup hit) |
| `STORED`  | Chunks newly stored (not previously seen) |
| `WROTE`   | Actual bytes written to new shard buckets (only for newly stored chunks -- the real disk write volume) |
| `BUCKETS` | New shard bucket files created this run |
| `NULLS`   | Chunks produced by a null-run forced cut (see `null_trigger_size` in `dedar.toml.example`) |
| `COLLISIONS` | Digest matches whose bytes actually differed once compared (see [Hash collision safety](#hash-collision-safety) above) -- should always be `0`. Shows `n/a` with `--no-hash-check`, since that mode never compares bytes and so has no way to know |
| `SAVE`    | Live dedup ratio: `(BYTES - WROTE) / BYTES` |

`-x`-only columns:

| Column | Meaning |
|--------|---------|
| `READ` | Actual bytes read from shard storage (once per shard reference, regardless of repeat count -- the real disk read volume) |

## Tests

```
./.venv/bin/pytest
```
