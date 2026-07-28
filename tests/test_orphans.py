"""Orphan detection tests (spec §8).

The distinction that matters: an abandoned session (safe to process) versus a
recording that is still running right now (must not be touched). During v0.1
testing a recording ran unnoticed for eight minutes; `looks_active` is what
surfaces that.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

from scribe.orphans import STALE_AFTER, find_orphans


def make_session(root, session_id, status, chunks=3, title="Sync",
                 age_minutes=0.0, with_audio=True):
    folder = root / session_id
    folder.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc) - timedelta(minutes=30)
    (folder / "session.json").write_text(json.dumps({
        "session_id": session_id,
        "started": started.isoformat(),
        "stopped": None,
        "title": title,
        "status": status,
        "chunks": {"sys": chunks, "mic": chunks},
    }), encoding="utf-8")

    if with_audio:
        for i in range(1, chunks + 1):
            for stream in ("sys", "mic"):
                f = folder / f"{stream}_{i:04d}.wav"
                f.write_bytes(b"RIFF")
        if age_minutes:
            old = time.time() - age_minutes * 60
            for f in folder.glob("*.wav"):
                os.utime(f, (old, old))
            os.utime(folder / "session.json", (old, old))
    return folder


def test_no_sessions_yields_nothing(tmp_path):
    assert find_orphans(tmp_path) == []


def test_missing_root_is_not_an_error(tmp_path):
    assert find_orphans(tmp_path / "does-not-exist") == []


def test_completed_session_is_not_an_orphan(tmp_path):
    make_session(tmp_path, "2026-07-28T090000", "done")
    assert find_orphans(tmp_path) == []


def test_recorded_but_unprocessed_session_is_found(tmp_path):
    make_session(tmp_path, "2026-07-28T090000", "recorded", age_minutes=60)
    orphans = find_orphans(tmp_path)
    assert len(orphans) == 1
    assert orphans[0].status == "recorded"


def test_half_transcribed_session_is_found(tmp_path):
    make_session(tmp_path, "2026-07-28T090000", "transcribing", age_minutes=60)
    assert len(find_orphans(tmp_path)) == 1


def test_session_with_no_audio_is_ignored(tmp_path):
    """An empty shell has nothing to recover."""
    make_session(tmp_path, "2026-07-28T090000", "recorded", with_audio=False)
    assert find_orphans(tmp_path) == []


def test_orphans_are_returned_newest_first(tmp_path):
    make_session(tmp_path, "2026-07-28T090000", "recorded", age_minutes=60)
    make_session(tmp_path, "2026-07-28T120000", "recorded", age_minutes=60)
    assert [o.session_id for o in find_orphans(tmp_path)] == [
        "2026-07-28T120000", "2026-07-28T090000",
    ]


# -- active vs abandoned --------------------------------------------------


def test_a_freshly_written_recording_looks_active(tmp_path):
    """The v0.1 failure: a recording still running, invisible to the user."""
    make_session(tmp_path, "2026-07-28T090000", "recording", age_minutes=0)
    orphan = find_orphans(tmp_path)[0]
    assert orphan.looks_active
    assert not orphan.is_stale


def test_an_untouched_recording_is_stale_not_active(tmp_path):
    stale_minutes = STALE_AFTER.total_seconds() / 60 + 5
    make_session(tmp_path, "2026-07-28T090000", "recording",
                 age_minutes=stale_minutes)
    orphan = find_orphans(tmp_path)[0]
    assert orphan.is_stale
    assert not orphan.looks_active


def test_a_finished_session_is_never_active(tmp_path):
    """Only status 'recording' can be live, however recent the files are."""
    make_session(tmp_path, "2026-07-28T090000", "recorded", age_minutes=0)
    assert not find_orphans(tmp_path)[0].looks_active


def test_corrupt_manifest_is_skipped_not_fatal(tmp_path):
    good = make_session(tmp_path, "2026-07-28T090000", "recorded", age_minutes=60)
    bad = tmp_path / "2026-07-28T100000"
    bad.mkdir()
    (bad / "session.json").write_text("{ not json", encoding="utf-8")
    (bad / "sys_0001.wav").write_bytes(b"RIFF")
    orphans = find_orphans(tmp_path)
    assert [o.path for o in orphans] == [good]


def test_label_is_human_readable(tmp_path):
    make_session(tmp_path, "2026-07-28T090000", "recorded", chunks=7,
                 title="Avantra sync", age_minutes=60)
    label = find_orphans(tmp_path)[0].label
    assert "Avantra sync" in label
    assert "14 chunks" in label   # 7 sys + 7 mic
    assert "recorded" in label


def test_untitled_session_still_gets_a_label(tmp_path):
    make_session(tmp_path, "2026-07-28T090000", "recorded", title=None,
                 age_minutes=60)
    assert "Untitled" in find_orphans(tmp_path)[0].label
