"""Cost log tests (NFR-5)."""

from __future__ import annotations

import csv

from scribe.costlog import FIELDS, record, summarise_costs


def write(tmp_path, **kwargs):
    defaults = dict(
        session_id="2026-07-28T094007",
        title="Live test",
        meeting_minutes=32.0,
        billable_audio_minutes=56.4,
        segments_uploaded=9,
        segments_skipped=1,
        summary_blocks=0,
        usage={"prompt_tokens": 6936, "completion_tokens": 1897,
               "total_tokens": 8833},
    )
    defaults.update(kwargs)
    return record(path=tmp_path / "costs.csv", **defaults)


def test_a_header_is_written_once(tmp_path):
    write(tmp_path)
    write(tmp_path, session_id="second")
    lines = (tmp_path / "costs.csv").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("processed_at")
    assert sum(1 for line in lines if line.startswith("processed_at")) == 1


def test_all_fields_are_recorded(tmp_path):
    path = write(tmp_path)
    with path.open(encoding="utf-8", newline="") as fh:
        row = next(csv.DictReader(fh))
    assert set(row) == set(FIELDS)
    assert row["billable_audio_minutes"] == "56.4"
    assert row["chat_total_tokens"] == "8833"
    assert row["segments_skipped_silent"] == "1"


def test_rows_accumulate(tmp_path):
    write(tmp_path)
    write(tmp_path, session_id="b", billable_audio_minutes=10.0)
    assert summarise_costs(tmp_path / "costs.csv")["meetings"] == 2


def test_totals_sum_across_meetings(tmp_path):
    write(tmp_path, billable_audio_minutes=56.4, meeting_minutes=32)
    write(tmp_path, billable_audio_minutes=24.4, meeting_minutes=12)
    totals = summarise_costs(tmp_path / "costs.csv")
    assert totals["billable_audio_minutes"] == 80.8
    assert totals["meeting_minutes"] == 44.0
    assert totals["chat_total_tokens"] == 8833 * 2


def test_missing_log_reports_zero_not_an_error(tmp_path):
    assert summarise_costs(tmp_path / "nope.csv")["meetings"] == 0


def test_missing_usage_does_not_break_the_row(tmp_path):
    """A summariser that returned no usage block must not lose the audio row."""
    path = write(tmp_path, usage={})
    with path.open(encoding="utf-8", newline="") as fh:
        row = next(csv.DictReader(fh))
    assert row["chat_total_tokens"] == ""
    assert row["billable_audio_minutes"] == "56.4"


def test_untitled_meeting_is_recorded(tmp_path):
    path = write(tmp_path, title=None)
    with path.open(encoding="utf-8", newline="") as fh:
        assert next(csv.DictReader(fh))["title"] == ""


def test_map_reduce_block_count_is_recorded(tmp_path):
    path = write(tmp_path, summary_blocks=4)
    with path.open(encoding="utf-8", newline="") as fh:
        assert next(csv.DictReader(fh))["summary_blocks"] == "4"


def test_a_write_failure_does_not_raise(tmp_path):
    """Bookkeeping must never take down a pipeline run that otherwise worked."""
    # A directory where the file should be makes the open() fail.
    bad = tmp_path / "costs.csv"
    bad.mkdir()
    assert write(tmp_path) == bad
