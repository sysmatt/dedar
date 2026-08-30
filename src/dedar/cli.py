from __future__ import annotations

import argparse
import logging
import signal
import sqlite3
import sys
from pathlib import Path

from . import archiver
from . import extractor_template
from .repository import Repository
from .stats import CREATE_COLUMNS, EXTRACT_COLUMNS, Stats


_DESCRIPTION = """\
dedar splits a file (or stdin) into content-defined chunks, stores each
distinct chunk once in a repository directory, and writes a small receipt
file describing how to reconstruct the original from those chunks.

A REPO is just a directory holding the shard index (index.sqlite3) and
shard bucket files; it's created automatically the first time you use it.
A RECEIPT is a separate, portable, gzip-compressed manifest file -- it's
what you keep/copy/ship per input, not the repo itself.

Pick exactly one mode, -c or -x, same as tar. -d/-f/--stats/etc. can go
anywhere on the command line, in any order, before or after -c/-x.
"""

_EPILOG = """\
examples:
  # Deduplicate a file into ./repo, writing a receipt next to it
  dedar -c -d ./repo -f myfile.receipt.gz myfile.bin

  # Pipe a stream in instead of naming a file (the common case)
  tar -cf - /some/dir | dedar -c -d ./repo -f backup.receipt.gz -

  # Reconstruct the original bytes from a receipt
  dedar -x -d ./repo -f backup.receipt.gz > restored.tar

  # Same repo, second input -- shares/dedups shards with the first
  dedar -c -d ./repo -f myfile2.receipt.gz myfile2.bin

  # Show throughput on stderr every 5s while it runs (default: every 10s)
  dedar -c --stats --stats-every 5 -d ./repo -f backup.receipt.gz -

  # Also write a tiny standalone recovery script needing no dedar/
  # third-party deps -- keep it alongside REPO+RECEIPT for posterity
  dedar -c -d ./repo -f backup.receipt.gz --generate-extractor recover.py -

--stats columns (TIME/BYTES/RATE/AVG are shown for both -c and -x):
  TIME     elapsed time, HH:MM:SS
  BYTES    bytes processed so far (input read for -c, output written for -x)
  RATE     throughput since the previous row
  AVG      throughput averaged over the whole run
  -c only:
    DEDUP    chunks that matched an already-known shard (a dedup hit)
    STORED   chunks newly stored (not previously seen)
    WROTE    actual bytes written to new shard buckets
    BUCKETS  new shard bucket files created this run
    NULLS    chunks from a null-run forced cut (see null_trigger_size)
    COLLISIONS  digest matches whose bytes actually differed (should
                always be 0); shows n/a with --no-hash-check, since
                that mode never checks and so can't tell
    SAVE     live dedup ratio: (BYTES - WROTE) / BYTES
  -x only:
    READ     actual bytes read from shard storage

See dedar.toml.example for repo-level config (chunk size, bucket file
size, etc.) -- copy it to REPO/dedar.toml to override defaults. See
README.md for more on --stats.
"""

_DIR_HELP = "Repository directory holding the shard index and shard data (default: %(default)s; created if missing)"

# Exceptions that represent an expected, user-actionable failure (a
# receipt that already exists, a missing/corrupt file, a bad permission,
# disk full, a malformed dedar.toml, an index problem) rather than a bug
# in dedar itself. Shown as a clean one-line message; -D/--debug shows the
# full traceback instead, same as it does for debug logging.
_USER_FACING_ERRORS = (OSError, ValueError, sqlite3.Error)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dedar",
        description=_DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Info-level logging")
    parser.add_argument(
        "-D",
        "--debug",
        action="store_true",
        help="Debug-level logging; also shows full tracebacks on errors instead of a one-line message",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Print periodic throughput/progress stats to stderr",
    )
    parser.add_argument(
        "--stats-every",
        type=float,
        default=10.0,
        metavar="SECONDS",
        help="Seconds between --stats updates (default: %(default)s)",
    )

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "-c",
        "--create",
        action="store_true",
        help="Chunk, dedup, and store SOURCE (or stdin) into REPO, writing a new RECEIPT",
    )
    mode.add_argument(
        "-x",
        "--extract",
        action="store_true",
        help="Reconstruct RECEIPT's file from REPO, writing it to stdout",
    )

    parser.add_argument(
        "-d", "--dir", type=Path, default=Path("."), metavar="REPO", help=_DIR_HELP
    )
    parser.add_argument(
        "-f",
        "--file",
        type=Path,
        required=True,
        metavar="RECEIPT",
        help="Receipt path: written by -c (must not already exist), read by -x",
    )
    parser.add_argument(
        "--no-hash-check",
        dest="hash_check",
        action="store_false",
        default=True,
        help=(
            "-c only: trust a digest match as a dedup hit without reading the "
            "candidate shard back to compare bytes (faster, but a hash "
            "collision -- astronomically unlikely with BLAKE3, not impossible "
            "-- would then go undetected instead of being caught and stored "
            "separately)"
        ),
    )
    parser.add_argument(
        "--generate-extractor",
        type=Path,
        metavar="FILE.py",
        help=(
            "-c only: after creating, also write a tiny standalone Python "
            "script to FILE.py that can reconstruct this receipt with no "
            "dedar package or third-party dependencies (stdlib only; skips "
            "digest verification, which needs BLAKE3). REPO and RECEIPT are "
            "embedded exactly as given to -d/-f -- relative stays relative, "
            "absolute stays absolute."
        ),
    )
    parser.add_argument(
        "source",
        nargs="?",
        default="-",
        metavar="SOURCE",
        help="-c only: file to read, or - to read from stdin (default: -)",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(signal, "SIGPIPE"):
        # dedar's whole point is to sit in pipelines (`dedar -x ... | head`).
        # Without this, a downstream reader closing early surfaces as a
        # Python BrokenPipeError traceback instead of a quiet exit, unlike
        # well-behaved Unix tools.
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.extract:
        if args.source != "-":
            parser.error("SOURCE is not used with -x/--extract")
        if not args.hash_check:
            parser.error("--no-hash-check only applies with -c/--create")
        if args.generate_extractor:
            parser.error("--generate-extractor only applies with -c/--create")

    level = logging.WARNING
    if args.verbose:
        level = logging.INFO
    if args.debug:
        level = logging.DEBUG
    logging.basicConfig(
        level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr
    )

    try:
        stats_columns = CREATE_COLUMNS if args.create else EXTRACT_COLUMNS
        stats = Stats(enabled=args.stats, every_seconds=args.stats_every, columns=stats_columns)

        with Repository(args.dir) as repo:
            if args.create:
                source = sys.stdin.buffer if args.source == "-" else args.source
                archiver.create(repo, args.file, source, stats=stats, hash_check=args.hash_check)
                if args.generate_extractor:
                    extractor_template.write(
                        args.generate_extractor, repo_dir=str(args.dir), receipt=str(args.file)
                    )
                    print(f"Wrote standalone extractor: {args.generate_extractor}", file=sys.stderr)
                return 0
            else:
                ok = archiver.extract(repo, args.file, sys.stdout.buffer, stats=stats)
                return 0 if ok else 1
    except _USER_FACING_ERRORS as exc:
        if args.debug:
            raise
        print(f"dedar: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
