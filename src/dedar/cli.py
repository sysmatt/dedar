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


_TOP_DESCRIPTION = """\
dedar splits a file (or stdin) into content-defined chunks, stores each
distinct chunk once in a repository directory, and writes a small receipt
file describing how to reconstruct the original from those chunks.

A REPO is just a directory holding the shard index (index.sqlite3) and
shard bucket files; it's created automatically the first time you use it.
A RECEIPT is a separate, portable, gzip-compressed manifest file -- it's
what you keep/copy/ship per input, not the repo itself.
"""

_TOP_EPILOG = """\
examples:
  # Deduplicate a file into ./repo, writing a receipt next to it
  dedar create -d ./repo -f myfile.receipt.gz myfile.bin

  # Pipe a stream in instead of naming a file (the common case)
  tar -cf - /some/dir | dedar create -d ./repo -f backup.receipt.gz -

  # Reconstruct the original bytes from a receipt
  dedar extract -d ./repo -f backup.receipt.gz > restored.tar

  # Same repo, second input -- shares/dedups shards with the first
  dedar create -d ./repo -f myfile2.receipt.gz myfile2.bin

  # Show throughput on stderr every 5s while it runs (default: every 10s)
  dedar --stats --stats-every 5 create -d ./repo -f backup.receipt.gz -

  # Also write a tiny standalone recovery script needing no dedar/
  # third-party deps -- keep it alongside REPO+RECEIPT for posterity
  dedar create -d ./repo -f backup.receipt.gz --generate-extractor recover.py -

--stats columns (TIME/BYTES/RATE/AVG are shown for both create/extract):
  TIME     elapsed time, HH:MM:SS
  BYTES    bytes processed so far (input read for create, output written
           for extract)
  RATE     throughput since the previous row
  AVG      throughput averaged over the whole run
  create only:
    DEDUP    chunks that matched an already-known shard (a dedup hit)
    STORED   chunks newly stored (not previously seen)
    WROTE    actual bytes written to new shard buckets
    BUCKETS  new shard bucket files created this run
    NULLS    chunks from a null-run forced cut (see null_trigger_size)
    COLLISIONS  digest matches whose bytes actually differed (should
                always be 0); shows n/a with --no-hash-check, since
                that mode never checks and so can't tell
    SAVE     live dedup ratio: (BYTES - WROTE) / BYTES
  extract only:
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
        description=_TOP_DESCRIPTION,
        epilog=_TOP_EPILOG,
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

    sub = parser.add_subparsers(dest="command", required=True, metavar="{create,extract}")

    create_p = sub.add_parser(
        "create",
        help="Chunk, dedup, and store a file (or stdin) into a repo, writing a receipt",
        description=(
            "Chunk SOURCE (or stdin), store any not-yet-seen chunks in REPO, "
            "and write a receipt describing how to rebuild SOURCE from REPO's "
            "shards. Fails if the receipt file already exists."
        ),
    )
    create_p.add_argument(
        "-d", "--dir", type=Path, default=Path("."), metavar="REPO", help=_DIR_HELP
    )
    create_p.add_argument(
        "-f",
        "--file",
        type=Path,
        required=True,
        metavar="RECEIPT",
        help="Path to write the new receipt file to (must not already exist)",
    )
    create_p.add_argument(
        "source",
        nargs="?",
        default="-",
        metavar="SOURCE",
        help="File to read, or - to read from stdin (default: -)",
    )
    create_p.add_argument(
        "--no-hash-check",
        dest="hash_check",
        action="store_false",
        default=True,
        help=(
            "Trust a digest match as a dedup hit without reading the candidate "
            "shard back to compare bytes (faster, but a hash collision -- "
            "astronomically unlikely with BLAKE3, not impossible -- would then "
            "go undetected instead of being caught and stored separately)"
        ),
    )
    create_p.add_argument(
        "--generate-extractor",
        type=Path,
        metavar="FILE.py",
        help=(
            "After creating, also write a tiny standalone Python script to "
            "FILE.py that can reconstruct this receipt with no dedar package "
            "or third-party dependencies (stdlib only; skips digest "
            "verification, which needs BLAKE3). REPO and RECEIPT are embedded "
            "exactly as given to -d/-f -- relative stays relative, absolute "
            "stays absolute."
        ),
    )

    extract_p = sub.add_parser(
        "extract",
        help="Reconstruct a file from a receipt, writing the result to stdout",
        description=(
            "Read RECEIPT, pull each referenced shard out of REPO, and write "
            "the reconstructed bytes to stdout. Verifies the result against "
            "the whole-file digest recorded in the receipt and exits "
            "non-zero on a mismatch."
        ),
    )
    extract_p.add_argument(
        "-d", "--dir", type=Path, default=Path("."), metavar="REPO", help=_DIR_HELP
    )
    extract_p.add_argument(
        "-f",
        "--file",
        type=Path,
        required=True,
        metavar="RECEIPT",
        help="Path to the receipt file to read",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(signal, "SIGPIPE"):
        # dedar's whole point is to sit in pipelines (`dedar extract ... |
        # head`). Without this, a downstream reader closing early surfaces
        # as a Python BrokenPipeError traceback instead of a quiet exit,
        # unlike well-behaved Unix tools.
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    parser = build_parser()
    args = parser.parse_args(argv)

    level = logging.WARNING
    if args.verbose:
        level = logging.INFO
    if args.debug:
        level = logging.DEBUG
    logging.basicConfig(
        level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr
    )

    try:
        stats_columns = CREATE_COLUMNS if args.command == "create" else EXTRACT_COLUMNS
        stats = Stats(enabled=args.stats, every_seconds=args.stats_every, columns=stats_columns)

        with Repository(args.dir) as repo:
            if args.command == "create":
                source = sys.stdin.buffer if args.source == "-" else args.source
                archiver.create(repo, args.file, source, stats=stats, hash_check=args.hash_check)
                if args.generate_extractor:
                    extractor_template.write(
                        args.generate_extractor, repo_dir=str(args.dir), receipt=str(args.file)
                    )
                    print(f"Wrote standalone extractor: {args.generate_extractor}", file=sys.stderr)
                return 0
            elif args.command == "extract":
                ok = archiver.extract(repo, args.file, sys.stdout.buffer, stats=stats)
                return 0 if ok else 1
    except _USER_FACING_ERRORS as exc:
        if args.debug:
            raise
        print(f"dedar: error: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
