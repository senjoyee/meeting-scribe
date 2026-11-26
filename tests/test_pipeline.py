"""Pipeline tests: partial transcription must never look like success.

A session where some audio segments fail to transcribe used to be marked
"done", written up as if complete, and (with keep_audio false) have its audio
deleted. These tests pin the safe behaviour. Everything is stubbed, so no
network is used, and LOCALAPPDATA is redirected so the real costs.csv is never
touched.
"""

from __future__ import annotations

import array
import json
import math
import wave
from datetime import datetime, timedelta, timezone

import pytest

from scribe.config import Config, TranscriptionConfig
from scribe.pipeline import process_session
from scribe.transcriber import TranscriptionError, cache_path

RATE = 16000
START = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)

SUMMARY = """## Summary

We discussed the rollout.

## Key points

- One

## Decisions

- None

## Action items

- [ ] Someone - do a thing

## Open questions

- None
"""


def _tone(seconds: float) -> bytes:
    n = int(seconds * RATE)
    return array.array(
        "h", [int(8000 * math.sin(i * 2 * math.pi * 440 / RATE)) for i in range(n)]
    ).tobytes()


def make_session(root):
    """One loud 5-second chunk per stream -> two non-silent segments."""
    session = root / "raw" / "sess"
    session.mkdir(parents=True)
    streams = {}
    for stream in ("sys", "mic"):
        name = f"{stream}_0001.wav"
        with wave.open(str(session / name), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(_tone(5))
        streams[stream] = {"chunks": [{
            "index": 1, "file": name,
            "start": START.isoformat(), "duration_s": 5.0,
        }]}
    manifest = {
        "session_id": "sess",
        "started": START.isoformat(),
        "stopped": (START + timedelta(seconds=5)).isoformat(),
        "title": "Rollout",
        "status": "recorded",
        "sample_rate_out": RATE,
        "streams": streams,
        "gaps": [],
    }
    (session / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    return session


def make_cfg(root, keep_audio=False):
    return Config(
        # These tests cover the whisper path; the Speech engine has its own
        # tests in test_pipeline_speech.py.
        transcription=TranscriptionConfig(engine="azure_openai"),
        azure_openai={
            "endpoint": "https://example.openai.azure.com",
            "api_version": "2024-06-01",
            "chat_deployment": "chat",
        },
        pipeline={"parallel_uploads": 1},
        output={"folder": str(root / "vault"), "keep_audio": keep_audio},
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key-not-real")
    # Which segment names should fail; tests change this between runs.
    failing: set[str] = set()

    def fake_transcribe(segment, az, api_key, force=False):
        cached = cache_path(segment)
        if cached.exists():
            return json.loads(cached.read_text(encoding="utf-8"))
        if segment.name in failing:
            raise TranscriptionError(f"{segment.name}: simulated failure")
        data = {"text": "hello", "segments": [
            {"start": 0, "end": 2, "text": f"hello from {segment.stream}"}]}
        cached.write_text(json.dumps(data), encoding="utf-8")
        return data

    monkeypatch.setattr("scribe.transcriber.transcribe_segment", fake_transcribe)
    monkeypatch.setattr(
        "scribe.summariser.chat",
        lambda cfg, system, user: (SUMMARY, {"total_tokens": 1}),
    )
    return failing


def status_of(session):
    return json.loads((session / "session.json").read_text(encoding="utf-8"))["status"]


def wavs(session):
    return list(session.glob("*.wav")) + list((session / "segments").glob("*.wav"))


def cost_rows(tmp_path):
    path = tmp_path / "appdata" / "MeetingScribe" / "costs.csv"
    if not path.exists():
        return 0
    return len(path.read_text(encoding="utf-8").strip().splitlines()) - 1


# -- the bug ---------------------------------------------------------------


def test_one_failed_segment_gives_partial_and_keeps_audio(tmp_path, env):
    session = make_session(tmp_path)
    before = len(wavs(session))
    env.add("mic_seg_0001.wav")

    result = process_session(session, make_cfg(tmp_path, keep_audio=False))

    assert not result.complete
    assert (result.failed_segments, result.total_segments) == (1, 2)
    assert status_of(session) == "partial"
    # keep_audio is false, but audio must survive an incomplete transcription.
    assert len(wavs(session)) >= before
    assert (session / "mic_0001.wav").exists()
    assert (session / "segments" / "mic_seg_0001.wav").exists()
    text = result.note_path.read_text(encoding="utf-8")
    assert "> [!warning] Incomplete: 1 of 2 audio segments" in text
    assert cost_rows(tmp_path) == 0


def test_partial_session_is_offered_for_retry(tmp_path, env):
    from scribe.orphans import find_orphans

    session = make_session(tmp_path)
    env.add("mic_seg_0001.wav")
    process_session(session, make_cfg(tmp_path))

    found = find_orphans(tmp_path / "raw")
    assert [o.status for o in found] == ["partial"]


def test_retry_replaces_the_note_and_finishes_cleanly(tmp_path, env):
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path, keep_audio=False)
    env.add("mic_seg_0001.wav")
    first = process_session(session, cfg)
    assert not first.complete

    env.clear()  # the problem went away
    second = process_session(session, cfg)

    assert second.complete
    assert status_of(session) == "done"
    assert second.note_path == first.note_path
    notes = list((tmp_path / "vault").glob("*.md"))
    assert notes == [first.note_path]  # no "(2)" duplicate
    assert "[!warning]" not in first.note_path.read_text(encoding="utf-8")
    assert cost_rows(tmp_path) == 1
    # Retention ran: keep_audio is false and everything is now transcribed.
    assert wavs(session) == []


def test_still_failing_retry_stays_partial_without_duplicate_note(tmp_path, env):
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path)
    env.add("mic_seg_0001.wav")
    first = process_session(session, cfg)
    second = process_session(session, cfg)

    assert not second.complete
    assert second.note_path == first.note_path
    assert len(list((tmp_path / "vault").glob("*.md"))) == 1
    assert status_of(session) == "partial"
    assert cost_rows(tmp_path) == 0


# -- unchanged behaviour ---------------------------------------------------


def test_full_success_is_done_with_cost_row_and_retention(tmp_path, env):
    session = make_session(tmp_path)

    result = process_session(session, make_cfg(tmp_path, keep_audio=False))

    assert result.complete
    assert status_of(session) == "done"
    assert "[!warning]" not in result.note_path.read_text(encoding="utf-8")
    assert cost_rows(tmp_path) == 1
    assert wavs(session) == []


def test_full_success_with_keep_audio_leaves_wavs(tmp_path, env):
    session = make_session(tmp_path)
    result = process_session(session, make_cfg(tmp_path, keep_audio=True))
    assert result.complete
    assert len(wavs(session)) > 0


def test_failed_segment_counting_uses_validity_not_existence(
        tmp_path, env, monkeypatch):
    """A cache file made from other audio exists but must not count as done."""
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path, keep_audio=True)
    process_session(session, cfg)  # everything transcribed and cached

    # Make mic's cache look like it came from different audio.
    mic_cache = session / "segments" / "mic_seg_0001.json"
    data = json.loads(mic_cache.read_text(encoding="utf-8"))
    data["_source"] = {"chunks": ["something_else.wav"]}
    data["_fingerprint"] = "0" * 64
    mic_cache.write_text(json.dumps(data), encoding="utf-8")

    from scribe import transcriber

    real = transcriber._read_cache

    def only_valid_cache_or_fail(segment, az, api_key, force=False):
        hit = real(segment, az, stamp=False)
        if hit is None:
            raise TranscriptionError("simulated failure")
        return hit

    monkeypatch.setattr("scribe.transcriber.transcribe_segment",
                        only_valid_cache_or_fail)
    result = process_session(session, cfg)

    assert (result.failed_segments, result.total_segments) == (1, 2)
    assert status_of(session) == "partial"


# -- review fixes: archive under the lock, user edits, early note_path -------

def test_archive_folder_moves_the_session_without_error(tmp_path, env):
    session = make_session(tmp_path)
    archive = tmp_path / "archive"
    cfg = make_cfg(tmp_path, keep_audio=True)
    cfg.output["archive_folder"] = str(archive)

    result = process_session(session, cfg)

    assert result.complete
    target = archive / session.name
    assert target.is_dir()
    assert (target / "session.json").exists()
    assert not session.exists()
    assert not (target / "processing.lock").exists()
    assert wavs(target)  # audio kept, just relocated


def test_partial_run_is_not_archived(tmp_path, env):
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path, keep_audio=True)
    cfg.output["archive_folder"] = str(tmp_path / "archive")
    env.add("mic_seg_0001.wav")
    result = process_session(session, cfg)
    assert not result.complete
    assert session.exists()
    assert not (tmp_path / "archive").exists()


def test_edited_note_survives_a_retry(tmp_path, env):
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path, keep_audio=False)
    env.add("mic_seg_0001.wav")
    first = process_session(session, cfg)
    first.note_path.write_text("MY EDITS", encoding="utf-8")

    env.clear()
    second = process_session(session, cfg)

    assert second.note_path != first.note_path
    assert first.note_path.read_text(encoding="utf-8") == "MY EDITS"
    assert len(list((tmp_path / "vault").glob("*.md"))) == 2


def test_note_path_and_hash_saved_before_status_done(tmp_path, env, monkeypatch):
    """A crash right after the note is written must not lose its path."""
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path, keep_audio=False)

    import scribe.pipeline as pl
    real = pl._set_status
    def flaky(sd, manifest, status):
        if status == "done":
            raise RuntimeError("crash before done")
        real(sd, manifest, status)

    monkeypatch.setattr(pl, "_set_status", flaky)
    with pytest.raises(RuntimeError):
        process_session(session, cfg)
    saved = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert saved["note_path"]
    assert saved["note_sha256"]
