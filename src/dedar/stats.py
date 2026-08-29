"""Optional periodic throughput/progress reporting, as a fixed-column table.

Deliberately independent of the -v/-D logging config: this is a
user-facing progress indicator (`--stats`/`--stats-every`), not a debug
log, so it prints straight to stderr on its own schedule rather than going
through the logging module's level filtering.

Header placement rules:
- A header is shown immediately when reporting starts (at construction,
  before any data exists), so `--stats` gives visible confirmation right
  away instead of leaving the terminal blank until the first interval
  elapses.
- That startup header is reused (not repeated) for whichever row turns
  out to be the run's first -- otherwise every short run (finishing
  before even one periodic interval passes) would show a redundant
  [header][header][row].
- After that, a header reprints every `header_every` rows, same as
  before.
- `finish()` always shows a header immediately before the final row,
  regardless of where that leaves the periodic cadence, so the run's
  closing totals are self-describing even after many interior rows.
"""

from __future__ import annotations

import sys
import time
from typing import Callable, IO, NamedTuple, Optional, Sequence


def _human_bytes(n: float) -> str:
    # 1024-based math (this is real chunk/file byte counting, not a
    # marketing figure), colloquial B/KB/MB/GB/TB labels -- matches what
    # `ls -lh`/`du -h` already show operators, rather than the technically
    # correct but less familiar KiB/MiB/GiB/TiB.
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"  # unreachable, keeps type checkers happy


def _human_rate(bytes_per_sec: float) -> str:
    return f"{_human_bytes(bytes_per_sec)}/s"


def _human_count(n: float) -> str:
    # 1000-based: these count discrete things (chunks, files), not bytes.
    if abs(n) < 1000:
        return str(int(n))
    n = float(n)
    for suffix in ("k", "m", "g"):
        n /= 1000
        if abs(n) < 1000:
            return f"{n:.1f}{suffix}"
    return f"{n / 1000:.1f}t"


def _human_duration(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class Column(NamedTuple):
    key: str  # counter name in Stats.counters, or "_saved" for the derived percent column
    header: str  # short column header label
    kind: str  # "bytes" | "count" | "percent" | "count_or_na"
    width: int


# Fixed leading columns, always present regardless of mode.
_TIME_WIDTH = 8  # "HH:MM:SS"
_BYTES_WIDTH = 9
_RATE_WIDTH = 10
_AVG_WIDTH = 10

CREATE_COLUMNS = [
    Column("chunks_deduped", "DEDUP", "count", 7),
    Column("chunks_stored", "STORED", "count", 7),
    Column("bytes_stored", "WROTE", "bytes", 9),
    Column("shard_files_created", "BUCKETS", "count", 7),
    Column("null_cuts", "NULLS", "count", 6),
    # "count_or_na": renders "n/a" when the key was never touched at all
    # (--no-hash-check), vs an actual count once hash_check registers it
    # with a zero-amount incr up front -- see archiver.create.
    Column("hash_collisions", "COLLISIONS", "count_or_na", 10),
    Column("_saved", "SAVE", "percent", 5),
]

EXTRACT_COLUMNS = [
    Column("bytes_read", "READ", "bytes", 9),
]


class Stats:
    def __init__(
        self,
        enabled: bool = False,
        every_seconds: float = 10.0,
        stream: Optional[IO[str]] = None,
        clock: Callable[[], float] = time.monotonic,
        columns: Sequence[Column] = (),
        header_every: int = 10,
    ):
        self.enabled = enabled
        self.every_seconds = max(every_seconds, 0.1)
        # Resolved at call time, not import time -- a module-level default
        # of `sys.stderr` would bind to whatever object that name pointed
        # to when this module was first imported, silently ignoring any
        # later reassignment (pytest's capsys, a reopened stderr, etc.).
        self.stream = stream if stream is not None else sys.stderr
        self._clock = clock
        self.columns = list(columns)
        self.header_every = max(header_every, 1)
        self.counters: dict[str, int] = {}

        now = self._clock()
        self.start = now
        self._last_report_time = now
        self._last_report_bytes = 0
        self._rows_since_header = 0
        self._header_pending = False  # True once a header has been shown
        # but not yet "claimed" by a following data row.

        if self.enabled:
            self._print_header()
            self._header_pending = True

    def incr(self, key: str, amount: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + amount
        if self.enabled and self._clock() - self._last_report_time >= self.every_seconds:
            self._report()

    def finish(self) -> None:
        """Force a final report, if enabled, with a header immediately
        above it, regardless of the periodic interval or header cadence.
        """
        if self.enabled:
            self._report(force_header=True)

    def _print_header(self) -> None:
        headers = ["TIME", "BYTES", "RATE", "AVG"] + [c.header for c in self.columns]
        widths = [_TIME_WIDTH, _BYTES_WIDTH, _RATE_WIDTH, _AVG_WIDTH] + [
            c.width for c in self.columns
        ]
        print("  ".join(h.rjust(w) for h, w in zip(headers, widths)), file=self.stream)

    def _report(self, force_header: bool = False) -> None:
        now = self._clock()
        total_elapsed = now - self.start
        interval = now - self._last_report_time
        total_bytes = self.counters.get("bytes", 0)
        interval_bytes = total_bytes - self._last_report_bytes

        rate = interval_bytes / interval if interval > 0 else 0.0
        avg_rate = total_bytes / total_elapsed if total_elapsed > 0 else 0.0

        wants_header = force_header or self._rows_since_header == 0
        if wants_header and not self._header_pending:
            self._print_header()
        if wants_header:
            self._rows_since_header = 0

        cells = [
            _human_duration(total_elapsed).rjust(_TIME_WIDTH),
            _human_bytes(total_bytes).rjust(_BYTES_WIDTH),
            _human_rate(rate).rjust(_RATE_WIDTH),
            _human_rate(avg_rate).rjust(_AVG_WIDTH),
        ]
        for col in self.columns:
            if col.kind == "percent":
                bytes_stored = self.counters.get("bytes_stored", 0)
                value = (total_bytes - bytes_stored) / total_bytes * 100 if total_bytes > 0 else 0.0
                cell = f"{value:.0f}%"
            elif col.kind == "count_or_na":
                cell = "n/a" if col.key not in self.counters else _human_count(self.counters[col.key])
            else:
                raw = self.counters.get(col.key, 0)
                cell = _human_bytes(raw) if col.kind == "bytes" else _human_count(raw)
            cells.append(cell.rjust(col.width))

        print("  ".join(cells), file=self.stream)

        self._header_pending = False
        self._rows_since_header = (self._rows_since_header + 1) % self.header_every
        self._last_report_time = now
        self._last_report_bytes = total_bytes
