"""Content-defined chunking, streamed with bounded memory.

Replaces the original tool's fixed-size-chunks-plus-null-byte-resync hack
with real FastCDC: chunk boundaries are determined by content, so an
insertion/deletion upstream only disturbs the chunks touching the edit
instead of shifting every following chunk boundary.

The `fastcdc` package's compiled chunker (`fastcdc.fastcdc_cy`, auto
selected by the top-level `fastcdc.fastcdc`) only needs an mmap when you
hand it a *file path* -- it opens and mmaps that path itself. Given an
in-memory buffer (bytes/bytearray/memoryview) directly, it just wraps it
and runs, no mmap involved. So instead of buffering an entire piped input
to a temp file first (which doesn't scale -- a multi-GB/TB stream would
try to use that much temp disk or, worse, RAM if temp space happens to be
tmpfs), we read the source in bounded windows and run the compiled
chunker on each window in turn.

Every chunk a window produces except the last is final and safe to emit
immediately: it was ended either by a genuine content-hash boundary or by
hitting `max_size`, and neither of those can be changed by bytes that
haven't been read yet. Only the last chunk in a non-final window might
still be "in progress" -- it gets carried over and prepended to the next
window's read instead of being emitted. This keeps memory bounded by the
window size regardless of total input size, while still running the fast
compiled algorithm on real multi-MB buffers each round rather than
byte-by-byte in Python.

Null-run forced cuts
---------------------
Plain CDC has a real weakness on data made of many separately-packed
segments (tar archives being the obvious case, but plenty of formats use
null-byte padding/gaps to separate or align segments): when the same
content shows up more than once but preceded by *different* bytes each
time (a different filename in the preceding tar header, say), the CDC
hash needs some bytes to "resync" before its cuts line up with the other
occurrence's -- costing a small dedup loss at the start of every
duplicate instance. A run of >= `null_trigger_size` consecutive null
bytes is forced into its own chunk, which acts as a hard resync point:
whatever follows it starts a fresh chunk boundary regardless of what
preceded it, recovering the alignment the original tool got from its
tar-specific null hack -- but for any format that pads/separates with
nulls, not just tar.

A subtlety: a run of nulls found in the current buffer might not really
be over yet -- more nulls could be next in the stream. Only two kinds of
null-run matches are treated as confirmed: one that hits a non-null byte
within the currently buffered data (so we know it truly ended), or one at
true end-of-input. An unconfirmed run at the tail of the current window
is left pending and re-scanned once more data arrives, mirroring the tail
deferral already used for FastCDC's own last chunk.

That still leaves one risk: some formats (VM disk snapshots among them --
found in this project's own historical use, via wrapper scripts calling
the original tool on libvirt snapshots) can have gigabyte-scale sparse
regions of nothing but nulls. Buffering an entire such run before calling
it "confirmed" would blow the whole point of bounded-memory streaming. So
the null-run pattern itself is length-capped at `max_size` -- a run
longer than that just becomes consecutive `max_size`-sized null chunks,
each confirmed (and emitted) as soon as it's fully buffered, without ever
needing to know how much more null padding follows.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import IO, Iterator, List, NamedTuple, Optional, Tuple, Union

from fastcdc import fastcdc as _fastcdc

# See module docstring: only a file *path* makes fastcdc.fastcdc mmap
# anything. A bytes/bytearray/memoryview buffer is used as-is.

_MIN_WINDOW_SIZE = 4 * 1024 * 1024
_WINDOW_SIZE_FACTOR = 8  # window >= max_size * this, so a window always
# contains at least one confirmed (non-final) chunk boundary to make
# progress on.


class Chunk(NamedTuple):
    data: bytes
    offset: int
    length: int
    is_null: bool = False  # True if this chunk is a confirmed null-run forced cut


def _resolve_sizes(avg_size: int, min_size: Optional[int], max_size: Optional[int]):
    if min_size is None:
        min_size = avg_size // 4
    if max_size is None:
        max_size = avg_size * 8
    return min_size, max_size


def _null_pattern(null_trigger_size: int, max_size: int) -> "re.Pattern[bytes]":
    # Length-capped at max_size: see "Null-run forced cuts" in the module
    # docstring -- this is what keeps an arbitrarily long null run (a huge
    # sparse VM disk region, say) from being buffered in one piece.
    upper = max(null_trigger_size, max_size)
    return re.compile(b"\x00{%d,%d}" % (null_trigger_size, upper))


def _split_null_segments(
    buf: bytes, null_re: Optional["re.Pattern[bytes]"], eof: bool
) -> List[Tuple[str, int, int]]:
    """Split `buf` into ("data", start, end) / ("null", start, end) segments.

    Only confirmed null runs (see module docstring) become "null"
    segments; everything else -- including a trailing, possibly still-
    growing null run -- is left as part of the final "data" segment for
    the caller to defer if needed.
    """
    if null_re is None:
        return [("data", 0, len(buf))] if buf else []

    segments: List[Tuple[str, int, int]] = []
    pos = 0
    buf_len = len(buf)
    for m in null_re.finditer(buf):
        confirmed = eof or m.end() < buf_len
        if not confirmed:
            break
        if m.start() > pos:
            segments.append(("data", pos, m.start()))
        segments.append(("null", m.start(), m.end()))
        pos = m.end()
    if pos < buf_len:
        segments.append(("data", pos, buf_len))
    return segments


def _stream_chunks(
    fh: IO[bytes],
    *,
    avg_size: int,
    min_size: int,
    max_size: int,
    window_size: int,
    null_trigger_size: int,
) -> Iterator[Chunk]:
    pending = bytearray()
    base_offset = 0
    eof = False
    null_re = _null_pattern(null_trigger_size, max_size) if null_trigger_size > 0 else None

    while True:
        if not eof:
            buf = fh.read(window_size)
            if buf:
                pending += buf
            else:
                eof = True
            if not eof and len(pending) < max_size:
                continue  # not enough buffered to guarantee a confirmed cut yet

        if not pending:
            return

        buf_bytes = bytes(pending)
        segments = _split_null_segments(buf_bytes, null_re, eof)
        if not segments:
            # Nothing confirmed at all yet (e.g. the whole buffer is one
            # still-growing null run) -- need more data before progressing.
            if eof:
                return
            continue

        consumed = 0
        last_index = len(segments) - 1
        for i, (kind, s, e) in enumerate(segments):
            if kind == "null":
                yield Chunk(
                    data=buf_bytes[s:e], offset=base_offset + s, length=e - s, is_null=True
                )
                consumed = e
                continue

            seg_bytes = buf_bytes[s:e]
            is_open_tail = i == last_index and not eof
            found = list(
                _fastcdc(
                    seg_bytes,
                    min_size=min_size,
                    avg_size=avg_size,
                    max_size=max_size,
                    fat=True,
                )
            )
            if not found:
                continue  # segment too small to have produced anything yet

            if is_open_tail:
                # This segment ends at the current buffer's edge and we're
                # not at eof -- its last chunk might still be growing, or
                # might turn out to butt up against more null padding next
                # round. Defer it, same tail-deferral principle as the
                # plain (no-null-detection) path below.
                emit_count = len(found) - 1
                last_emitted_end = 0
                for c in found[:emit_count]:
                    yield Chunk(data=c.data, offset=base_offset + s + c.offset, length=c.length)
                    last_emitted_end = c.offset + c.length
                consumed = s + last_emitted_end
            else:
                for c in found:
                    yield Chunk(data=c.data, offset=base_offset + s + c.offset, length=c.length)
                consumed = e

        del pending[:consumed]
        base_offset += consumed

        if eof:
            return


def chunk_file(
    source: Union[str, Path, IO[bytes]],
    *,
    avg_size: int = 8192,
    min_size: Optional[int] = None,
    max_size: Optional[int] = None,
    window_size: Optional[int] = None,
    null_trigger_size: int = 32,
) -> Iterator[Chunk]:
    """Chunk `source` (a path or a readable binary stream).

    `null_trigger_size <= 0` disables null-run forced cuts entirely,
    falling back to plain FastCDC.
    """
    resolved_min, resolved_max = _resolve_sizes(avg_size, min_size, max_size)
    if window_size is None:
        window_size = max(_MIN_WINDOW_SIZE, resolved_max * _WINDOW_SIZE_FACTOR)

    if isinstance(source, (str, Path)):
        with open(source, "rb") as fh:
            yield from _stream_chunks(
                fh,
                avg_size=avg_size,
                min_size=resolved_min,
                max_size=resolved_max,
                window_size=window_size,
                null_trigger_size=null_trigger_size,
            )
    else:
        yield from _stream_chunks(
            source,
            avg_size=avg_size,
            min_size=resolved_min,
            max_size=resolved_max,
            window_size=window_size,
            null_trigger_size=null_trigger_size,
        )
