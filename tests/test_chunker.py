import io
import os
import random

from fastcdc import fastcdc as oneshot_fastcdc

from dedar.chunker import chunk_file


def test_streaming_matches_oneshot_boundaries_across_many_windows():
    data = os.urandom(2_000_000)

    oneshot = [
        (c.offset, c.length, bytes(c.data))
        for c in oneshot_fastcdc(data, avg_size=4096, fat=True)
    ]

    # A small window_size forces many refill rounds, exercising the
    # tail-deferral logic repeatedly instead of chunking in one shot.
    # null_trigger_size=0 disables null-run forced cuts, since the
    # one-shot fastcdc call being compared against has no such concept.
    streamed = [
        (c.offset, c.length, c.data)
        for c in chunk_file(
            io.BytesIO(data), avg_size=4096, window_size=50_000, null_trigger_size=0
        )
    ]

    assert streamed == oneshot
    assert len(oneshot) > 10  # sanity: the test data actually produced multiple chunks


def test_streaming_reassembles_to_original_bytes():
    data = os.urandom(1_500_000)
    reassembled = b"".join(
        c.data for c in chunk_file(io.BytesIO(data), avg_size=8192, window_size=100_000)
    )
    assert reassembled == data


def test_chunk_file_accepts_a_real_path(tmp_path):
    data = os.urandom(500_000)
    path = tmp_path / "input.bin"
    path.write_bytes(data)

    reassembled = b"".join(c.data for c in chunk_file(path, avg_size=4096))
    assert reassembled == data


def test_empty_input_yields_no_chunks():
    assert list(chunk_file(io.BytesIO(b""))) == []


def test_input_smaller_than_min_size_is_a_single_chunk():
    data = os.urandom(100)
    chunks = list(chunk_file(io.BytesIO(data), avg_size=8192))
    assert len(chunks) == 1
    assert chunks[0].data == data


def test_null_run_becomes_its_own_chunk():
    head = os.urandom(3000)
    nulls = b"\x00" * 200
    tail = os.urandom(3000)
    data = head + nulls + tail

    chunks = list(
        chunk_file(io.BytesIO(data), avg_size=1024, null_trigger_size=32)
    )
    assert any(c.data == nulls for c in chunks), [c.length for c in chunks]
    assert b"".join(c.data for c in chunks) == data


def test_short_null_run_below_trigger_is_not_special_cased():
    head = os.urandom(3000)
    short_nulls = b"\x00" * 10  # below the default 32-byte trigger
    tail = os.urandom(3000)
    data = head + short_nulls + tail

    chunks = list(
        chunk_file(io.BytesIO(data), avg_size=1024, null_trigger_size=32)
    )
    assert not any(c.data == short_nulls for c in chunks)
    assert b"".join(c.data for c in chunks) == data


def test_null_trigger_size_zero_disables_forced_cuts():
    head = os.urandom(3000)
    nulls = b"\x00" * 200
    tail = os.urandom(3000)
    data = head + nulls + tail

    with_cuts = [c.length for c in chunk_file(io.BytesIO(data), avg_size=1024, null_trigger_size=32)]
    without_cuts = [
        c.length for c in chunk_file(io.BytesIO(data), avg_size=1024, null_trigger_size=0)
    ]
    assert with_cuts != without_cuts


def test_long_null_run_is_capped_at_max_size_per_chunk():
    head = os.urandom(1000)
    nulls = b"\x00" * 20_000  # much longer than max_size below
    tail = os.urandom(1000)
    data = head + nulls + tail

    chunks = list(
        chunk_file(
            io.BytesIO(data),
            avg_size=1024,
            max_size=2048,
            null_trigger_size=32,
            window_size=5000,  # force multiple refill rounds mid-null-run
        )
    )
    null_chunks = [c for c in chunks if set(c.data) == {0}]
    assert len(null_chunks) > 1  # the long run got split, not buffered whole
    assert all(c.length <= 2048 for c in null_chunks)
    assert sum(c.length for c in null_chunks) == len(nulls)
    assert b"".join(c.data for c in chunks) == data


def test_null_forced_cuts_improve_dedup_of_repeated_content_with_varying_headers():
    # Simulates the tar-like case: the same payload appears many times,
    # each preceded by a *different* but *fixed-length* header (exactly
    # like a real tar header: content differs per file -- name, mtime --
    # but every header is exactly 512 bytes) and followed by null padding.
    # The null-forced cut anchors a boundary right after the padding, i.e.
    # at the start of the *next* header; that only reaches the payload
    # reliably because the header length is constant, so the payload
    # always starts at the same fixed offset from that anchor. A
    # variable-length header would "absorb" the resync instead.
    #
    # Content is seeded pseudorandom (not os.urandom) so this test is
    # reproducible -- with few enough entries, whether plain CDC happens
    # to resync on its own by luck is noisy trial-to-trial.
    rng = random.Random(20240521)
    payload = rng.randbytes(4000)
    padding = b"\x00" * 64
    header_size = 512
    num_entries = 20

    def make_entry():
        return rng.randbytes(header_size) + payload + padding

    stream = b"".join(make_entry() for _ in range(num_entries))

    def unique_bytes(chunks):
        seen = {}
        total = 0
        for c in chunks:
            total += len(c.data)
            seen[bytes(c.data)] = True
        return total, sum(len(k) for k in seen)

    with_cuts = list(chunk_file(io.BytesIO(stream), avg_size=512, null_trigger_size=32))
    without_cuts = list(chunk_file(io.BytesIO(stream), avg_size=512, null_trigger_size=0))

    total_with, unique_with = unique_bytes(with_cuts)
    total_without, unique_without = unique_bytes(without_cuts)

    assert total_with == total_without == len(stream)
    # Enabling null-forced-cuts should find at least as much duplication
    # (usually strictly more) as leaving plain CDC to resync on its own.
    assert unique_with <= unique_without


def test_null_handling_boundaries_are_independent_of_window_size():
    head = os.urandom(5000)
    nulls = b"\x00" * 300
    mid = os.urandom(5000)
    more_nulls = b"\x00" * 9000  # spans multiple small windows below
    tail = os.urandom(5000)
    data = head + nulls + mid + more_nulls + tail

    reference = [
        (c.offset, c.length, c.data)
        for c in chunk_file(io.BytesIO(data), avg_size=1024, max_size=4096, null_trigger_size=32)
    ]

    for window_size in (5_000, 8_000, 20_000):
        variant = [
            (c.offset, c.length, c.data)
            for c in chunk_file(
                io.BytesIO(data),
                avg_size=1024,
                max_size=4096,
                null_trigger_size=32,
                window_size=window_size,
            )
        ]
        assert variant == reference, f"mismatch at window_size={window_size}"
