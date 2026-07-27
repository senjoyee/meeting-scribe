"""Tests for the session manifest — resume and crash-recovery depend on it."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

import pytest

from scribe.session import ChunkRecord, Gap, Session, load_manifest


@pytest.fixture
def session(tmp_path):
    started = datetime(2026, 7, 27, 14, 5, 2, tzinfo=timezone.utc)
    s = Session.create(tmp_path / "sess", started, "2026-07-27T140502")
    s.register_stream("sys", "Jabra [Loopback]", 48000, 2)
    s.register_stream("mic", "Jabra mic", 44100, 1)
    return s


def test_session_id_is_sortable_and_filesystem_safe():
    sid = Session.make_session_id(datetime(2026, 7, 27, 14, 5, 2))
    assert sid == "2026-07-27T140502"
    assert not set(sid) & set('\\/:*?"<>|')


def test_initial_status_is_recording(session):
    """§8 orphan recovery needs an in-progress marker on disk from the start."""
    assert load_manifest(session.manifest_path)["status"] == "recording"


def test_manifest_is_written_after_every_chunk(session):
    session.add_chunk("sys", ChunkRecord(1, "sys_0001.wav", "2026-07-27T14:05:02", 60.0))
    data = load_manifest(session.manifest_path)
    assert data["chunks"]["sys"] == 1
    assert data["streams"]["sys"]["chunks"][0]["file"] == "sys_0001.wav"


def test_per_chunk_timestamps_are_recorded(session):
    """The whole point of the manifest deviation: real times, not index * 60."""
    session.add_chunk("mic", ChunkRecord(1, "mic_0001.wav", "2026-07-27T14:05:02", 60.0))
    session.add_chunk("mic", ChunkRecord(2, "mic_0002.wav", "2026-07-27T14:06:03", 59.4))
    chunks = load_manifest(session.manifest_path)["streams"]["mic"]["chunks"]
    assert [c["start"] for c in chunks] == [
        "2026-07-27T14:05:02",
        "2026-07-27T14:06:03",
    ]
    assert chunks[1]["duration_s"] == 59.4


def test_spec_chunk_counts_match_detailed_records(session):
    for i in range(1, 4):
        session.add_chunk("sys", ChunkRecord(i, f"sys_{i:04d}.wav", "t", 60.0))
    data = load_manifest(session.manifest_path)
    assert data["chunks"]["sys"] == len(data["streams"]["sys"]["chunks"]) == 3


def test_gaps_are_recorded(session):
    session.add_gap(Gap("sys", "2026-07-27T14:30:00", "2026-07-27T14:30:06", "unplugged"))
    gaps = load_manifest(session.manifest_path)["gaps"]
    assert gaps[0]["stream"] == "sys"
    assert gaps[0]["reason"] == "unplugged"


def test_finish_sets_stopped_and_status(session):
    session.finish(datetime(2026, 7, 27, 15, 1, 44, tzinfo=timezone.utc))
    data = load_manifest(session.manifest_path)
    assert data["status"] == "recorded"
    assert data["stopped"].startswith("2026-07-27T15:01:44")


def test_save_is_atomic_no_temp_file_left_behind(session):
    session.add_chunk("sys", ChunkRecord(1, "sys_0001.wav", "t", 60.0))
    leftovers = list(session.dir.glob("*.tmp"))
    assert leftovers == []


def test_manifest_is_always_valid_json_after_many_writes(session):
    for i in range(1, 51):
        session.add_chunk("sys", ChunkRecord(i, f"sys_{i:04d}.wav", "t", 60.0))
    json.loads(session.manifest_path.read_text(encoding="utf-8"))


def test_concurrent_saves_from_both_streams_do_not_race(session):
    """Both capture threads write the manifest; a shared temp name raced.

    The original implementation used one temp filename, so one thread renamed
    it away while the other was still about to — the loser died with WinError
    2 and took its capture thread down mid-recording.
    """
    errors: list[BaseException] = []

    def writer(stream: str):
        try:
            for i in range(1, 41):
                session.add_chunk(
                    stream, ChunkRecord(i, f"{stream}_{i:04d}.wav", "t", 60.0)
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=("sys",)),
        threading.Thread(target=writer, args=("mic",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    data = json.loads(session.manifest_path.read_text(encoding="utf-8"))
    assert data["chunks"] == {"sys": 40, "mic": 40}
    assert list(session.dir.glob("*.tmp")) == []
