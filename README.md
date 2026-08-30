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
chunking/storage defaults -- see [Configuration](#configuration) below,
or copy `dedar.toml.example` as a starting point.

## Configuration

All keys are optional -- omit a key to keep its default. Every key only
takes effect for `-c` (they describe how new data gets chunked/stored);
`-x` just replays whatever a receipt recorded.

| Key | Default | Meaning |
|-----|---------|---------|
| `chunk_avg_size` | `8192` | Target average chunk size in bytes. Smaller chunks find more duplicate data (better dedup ratio) but mean more index rows and more per-chunk overhead; larger chunks are faster with less overhead but coarser dedup. |
| `chunk_min_size` | `chunk_avg_size // 4` | Minimum chunk size in bytes. |
| `chunk_max_size` | `chunk_avg_size * 8` | Maximum chunk size in bytes. |
| `null_trigger_size` | `32` | A run of at least this many consecutive null bytes is forced into its own chunk, acting as a hard resync point. Plain content-defined chunking has a real weakness on data made of many separately-packed segments (tar archives, but really any format that pads/separates segments with nulls): when the same content shows up more than once but preceded by different bytes each time, the chunker needs some bytes to "resync" before its cuts line up, losing some dedup at the start of every duplicate. Forcing a cut at null runs recovers that alignment for any null-padded format, not just tar. Set to `0` to disable and fall back to plain FastCDC. |
| `shard_bucket_max_size` | `268435456` (256 MiB) | Shard data is appended to integer-named `bucket.<n>` files in the repo dir; once a bucket file reaches this size, a new one is started. Keeps individual bucket files at a manageable size for copying/backing up, without fragmenting into too many small files. |
| `max_open_shard_files` | `64` | Maximum number of shard bucket files to keep open for reading at once during `-x`, before the reader closes its cache and starts fresh. Only matters for very fragmented repos (many small bucket files). |
| `index_commit_batch` | `500` | Number of new shard-index rows to buffer before committing a batch to `index.sqlite3`. Higher values commit less often (faster large `-c` runs) at the cost of losing more uncommitted index entries if the process is killed mid-run -- already-written shard bytes aren't lost, just their index entries, so a retry would just re-write those shards. |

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
