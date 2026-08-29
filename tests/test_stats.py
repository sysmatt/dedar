from dedar.stats import (
    CREATE_COLUMNS,
    EXTRACT_COLUMNS,
    Column,
    Stats,
    _AVG_WIDTH,
    _BYTES_WIDTH,
    _RATE_WIDTH,
    _TIME_WIDTH,
    _human_bytes,
    _human_count,
    _human_duration,
)


class FakeClock:
    def __init__(self, start: float = 0.0):
        self.t = start

    def advance(self, dt: float) -> None:
        self.t += dt

    def __call__(self) -> float:
        return self.t


def test_human_bytes_formatting():
    assert _human_bytes(0) == "0B"
    assert _human_bytes(500) == "500B"
    assert _human_bytes(1024) == "1.0KB"
    assert _human_bytes(1024 * 1024) == "1.0MB"
    assert _human_bytes(1024**3) == "1.0GB"
    assert _human_bytes(1024**4) == "1.0TB"


def test_human_count_formatting():
    assert _human_count(0) == "0"
    assert _human_count(999) == "999"
    assert _human_count(1_000) == "1.0k"
    assert _human_count(2_500) == "2.5k"
    assert _human_count(3_400_000) == "3.4m"
    assert _human_count(5_600_000_000) == "5.6g"


def test_human_duration_formatting():
    assert _human_duration(0) == "00:00:00"
    assert _human_duration(5) == "00:00:05"
    assert _human_duration(65) == "00:01:05"
    assert _human_duration(3661) == "01:01:01"
    assert _human_duration(7325) == "02:02:05"


def test_disabled_stats_never_print(capsys):
    clock = FakeClock()
    stats = Stats(enabled=False, every_seconds=0.001, clock=clock)
    stats.incr("bytes", 100)
    clock.advance(5)
    stats.incr("bytes", 100)
    stats.finish()
    assert capsys.readouterr().err == ""


def test_reports_only_after_interval_elapses(capsys):
    clock = FakeClock()
    stats = Stats(enabled=True, every_seconds=10.0, clock=clock)
    # Constructing with enabled=True immediately prints a header, before
    # any data exists -- drain it so it doesn't trip up the "no report
    # yet" checks below.
    capsys.readouterr()

    stats.incr("bytes", 100)
    assert capsys.readouterr().err == ""  # no time has passed yet

    clock.advance(5)
    stats.incr("bytes", 100)
    assert capsys.readouterr().err == ""  # still under the 10s interval

    clock.advance(5)
    stats.incr("bytes", 100)
    out = capsys.readouterr().err
    # This is the run's first-ever report: it reuses the header already
    # shown at construction rather than repeating it, so just one line.
    assert out.count("\n") == 1
    assert "B/s" in out


def test_finish_forces_a_report_even_under_interval(capsys):
    clock = FakeClock()
    stats = Stats(enabled=True, every_seconds=100.0, clock=clock)
    capsys.readouterr()  # drain the eager header printed at construction

    stats.incr("bytes", 10)
    assert capsys.readouterr().err == ""

    stats.finish()
    out = capsys.readouterr().err
    # Still this run's first-ever report -- reuses the startup header.
    assert out.count("\n") == 1


def test_header_repeats_every_header_every_rows(capsys):
    clock = FakeClock()
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, header_every=3)
    for _ in range(7):
        clock.advance(1)
        stats.incr("bytes", 10)
    out = capsys.readouterr().err

    header_line = "  ".join(
        [
            "TIME".rjust(_TIME_WIDTH),
            "BYTES".rjust(_BYTES_WIDTH),
            "RATE".rjust(_RATE_WIDTH),
            "AVG".rjust(_AVG_WIDTH),
        ]
    )
    # header_every=3 over 7 reports -> reprinted at rows 1, 4, 7
    assert out.count(header_line) == 3
    assert out.count("\n") == 7 + 3  # 7 data rows + 3 header rows


def test_header_and_row_are_exactly_aligned(capsys):
    clock = FakeClock()
    columns = [
        Column("chunks_deduped", "DEDUP", "count", 7),
        Column("bytes_stored", "WROTE", "bytes", 9),
    ]
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, columns=columns)

    stats.incr("bytes", 200)
    stats.incr("chunks_deduped", 5)
    stats.incr("bytes_stored", 1024)
    clock.advance(2)
    stats.incr("bytes", 0)  # zero-amount incr, purely to trigger the report

    expected_header = "  ".join(
        [
            "TIME".rjust(_TIME_WIDTH),
            "BYTES".rjust(_BYTES_WIDTH),
            "RATE".rjust(_RATE_WIDTH),
            "AVG".rjust(_AVG_WIDTH),
            "DEDUP".rjust(7),
            "WROTE".rjust(9),
        ]
    )
    expected_row = "  ".join(
        [
            "00:00:02".rjust(_TIME_WIDTH),
            "200B".rjust(_BYTES_WIDTH),
            "100B/s".rjust(_RATE_WIDTH),
            "100B/s".rjust(_AVG_WIDTH),
            "5".rjust(7),
            "1.0KB".rjust(9),
        ]
    )
    assert capsys.readouterr().err == expected_header + "\n" + expected_row + "\n"


def test_saved_percentage_reflects_bytes_stored(capsys):
    clock = FakeClock()
    columns = [Column("_saved", "SAVE", "percent", 5)]
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, columns=columns)
    stats.incr("bytes", 100)
    stats.incr("bytes_stored", 40)
    stats.incr("bytes", 100)
    stats.incr("bytes_stored", 10)
    clock.advance(2)
    stats.incr("bytes", 0)
    out = capsys.readouterr().err
    # total bytes=200, bytes_stored=50 -> 75% saved
    assert "75%" in out


def test_saved_is_100_percent_when_nothing_ever_stored(capsys):
    # If bytes_stored was never touched at all (100% dedup -- every chunk
    # was already known), saved should read 100%, not be blank/omitted.
    clock = FakeClock()
    columns = [Column("_saved", "SAVE", "percent", 5)]
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, columns=columns)
    stats.incr("bytes", 100)
    clock.advance(2)
    stats.incr("bytes", 100)
    out = capsys.readouterr().err
    assert "100%" in out


def test_extract_columns_show_bytes_read(capsys):
    clock = FakeClock()
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, columns=EXTRACT_COLUMNS)
    stats.incr("bytes", 500)
    stats.incr("bytes_read", 500)
    clock.advance(2)
    stats.incr("bytes", 0)
    out = capsys.readouterr().err
    assert "READ" in out
    assert "500B" in out


def test_create_and_extract_column_sets_are_distinct():
    create_headers = {c.header for c in CREATE_COLUMNS}
    extract_headers = {c.header for c in EXTRACT_COLUMNS}
    assert create_headers.isdisjoint(extract_headers)


def test_header_shown_immediately_on_construction_before_any_data(capsys):
    clock = FakeClock()
    Stats(enabled=True, every_seconds=10.0, clock=clock)
    out = capsys.readouterr().err
    assert out.count("\n") == 1  # a header, and nothing else yet
    assert "TIME" in out and "BYTES" in out


def test_short_run_reuses_startup_header_without_duplicating_it(capsys):
    # A run that finishes before even one periodic interval elapses
    # should show [header][row], not [header][header][row].
    clock = FakeClock()
    stats = Stats(enabled=True, every_seconds=100.0, clock=clock)
    stats.incr("bytes", 10)
    stats.finish()
    out = capsys.readouterr().err
    assert out.count("\n") == 2  # one header total, one data row


def test_finish_always_shows_a_fresh_header_before_the_final_row(capsys):
    # Once several periodic rows have already been printed, the run's
    # closing finish() must still get its own header immediately above
    # it, regardless of how far that leaves the header_every cadence.
    clock = FakeClock()
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, header_every=10)
    for _ in range(4):
        clock.advance(1)
        stats.incr("bytes", 10)
    capsys.readouterr()  # drain everything printed so far

    clock.advance(1)
    stats.finish()
    out = capsys.readouterr().err
    lines = out.rstrip("\n").split("\n")
    assert len(lines) == 2
    assert "TIME" in lines[0] and "BYTES" in lines[0]  # a fresh header line
    assert "TIME" not in lines[1]  # the actual data row, not another header


def test_finish_does_not_duplicate_header_when_already_on_a_boundary(capsys):
    # If finish()'s forced header coincides with a row that would have
    # gotten a header naturally anyway (header_every=1: every row is a
    # boundary), it should still be exactly one header + one row.
    clock = FakeClock()
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, header_every=1)
    clock.advance(1)
    stats.incr("bytes", 10)  # first report: reuses the startup header
    capsys.readouterr()

    clock.advance(1)
    stats.finish()
    out = capsys.readouterr().err
    assert out.count("\n") == 2


def test_count_or_na_shows_na_when_key_never_touched(capsys):
    clock = FakeClock()
    columns = [Column("hash_collisions", "COLLISIONS", "count_or_na", 10)]
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, columns=columns)
    stats.incr("bytes", 10)
    clock.advance(2)
    stats.incr("bytes", 10)
    out = capsys.readouterr().err
    assert "n/a" in out


def test_count_or_na_shows_zero_once_registered(capsys):
    clock = FakeClock()
    columns = [Column("hash_collisions", "COLLISIONS", "count_or_na", 10)]
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, columns=columns)
    stats.incr("hash_collisions", 0)  # registered, but no collisions found
    stats.incr("bytes", 10)
    clock.advance(2)
    stats.incr("bytes", 10)
    out = capsys.readouterr().err
    assert "n/a" not in out
    lines = out.rstrip("\n").split("\n")
    assert lines[-1].rstrip().endswith("0")


def test_count_or_na_shows_actual_count(capsys):
    clock = FakeClock()
    columns = [Column("hash_collisions", "COLLISIONS", "count_or_na", 10)]
    stats = Stats(enabled=True, every_seconds=1.0, clock=clock, columns=columns)
    stats.incr("hash_collisions", 0)
    stats.incr("hash_collisions", 3)
    stats.incr("bytes", 10)
    clock.advance(2)
    stats.incr("bytes", 10)
    out = capsys.readouterr().err
    assert "n/a" not in out
    lines = out.rstrip("\n").split("\n")
    assert lines[-1].rstrip().endswith("3")
