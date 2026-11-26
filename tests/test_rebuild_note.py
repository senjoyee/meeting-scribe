"""Tests for rebuilding the note after speakers are named (Phase 1b, step 7).

The session is produced by the real pipeline (Speech stubbed, as in
test_pipeline_diarization.py). The rebuild itself must need no audio and no
Speech call, so most tests block the transcriber and some delete the WAVs.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime

import pytest

from scribe import pipeline
from scribe.pipeline import (
    PipelineError, load_utterances, process_session, rebuild_note,
)
from scribe.proclock import session_lock
from test_pipeline import make_session, status_of
from test_pipeline_diarization import (  # noqa: F401 - diar_env is a fixture
    diar_cfg, diar_env, manifest_of, two_speakers,
)


def save_manifest(session, **changes):
    m = manifest_of(session)
    m.update(changes)
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")


def cost_rows(tmp_path):
    path = tmp_path / "appdata" / "MeetingScribe" / "costs.csv"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.fixture
def processed(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    result = process_session(session, cfg)
    return session, cfg, result


@pytest.fixture
def no_speech(monkeypatch):
    """Any Speech or Whisper call during a rebuild is a bug."""
    def boom(*a, **k):
        pytest.fail("transcriber was called during rebuild")
    monkeypatch.setattr("scribe.speech_transcriber.transcribe_window", boom)
    monkeypatch.setattr("scribe.transcriber.transcribe_segment", boom)


def test_rebuild_applies_names(tmp_path, processed, no_speech):
    session, cfg, first = processed
    rows_before = cost_rows(tmp_path)
    status_before = status_of(session)
    save_manifest(session, speaker_names={"S1": "Albert"})

    result = rebuild_note(session, cfg)

    transcript = (session / "transcript.md").read_text(encoding="utf-8")
    assert "Albert:**" in transcript and "Speaker 2:**" in transcript
    note = result.note_path.read_text(encoding="utf-8")
    assert "Albert" in note and "Speaker 2" in note
    assert 'speakers: ["Albert", "Speaker 2"]' in note
    assert "Speaker 1" not in note
    # The callout now says only Speaker 2 still needs a name.
    callout = note.split("> [!info]")[1].split("\n\n")[0]
    assert "Speaker 2" in callout and "Speaker 1" not in callout
    assert result.replaced_in_place is True
    assert result.note_path == first.note_path
    m = manifest_of(session)
    assert m["note_speaker_names_fp"] == pipeline.names_fp({"S1": "Albert"})
    assert status_of(session) == status_before == "done"
    assert cost_rows(tmp_path) == rows_before


def test_rebuild_works_without_any_audio(tmp_path, processed, no_speech):
    session, cfg, _ = processed
    for wav in session.rglob("*.wav"):
        wav.unlink()
    save_manifest(session, speaker_names={"S1": "Albert"})

    result = rebuild_note(session, cfg)

    assert "Albert" in result.note_path.read_text(encoding="utf-8")


def test_user_edited_note_gets_a_new_copy(tmp_path, processed, no_speech):
    session, cfg, first = processed
    edited = first.note_path.read_text(encoding="utf-8") + "\nMy own notes.\n"
    first.note_path.write_text(edited, encoding="utf-8")
    save_manifest(session, speaker_names={"S1": "Albert"})

    result = rebuild_note(session, cfg)

    assert result.replaced_in_place is False
    assert result.note_path != first.note_path
    assert "(2)" in result.note_path.name
    assert first.note_path.read_text(encoding="utf-8") == edited
    assert "Albert" in result.note_path.read_text(encoding="utf-8")


def test_missing_utterances_file_is_a_plain_error(tmp_path, processed):
    session, cfg, _ = processed
    (session / "utterances.json").unlink()
    with pytest.raises(PipelineError, match="re-run `scribe process`"):
        rebuild_note(session, cfg)


def test_missing_speaker_map_is_a_plain_error(tmp_path, processed):
    session, cfg, _ = processed
    m = manifest_of(session)
    del m["speaker_map"]
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(PipelineError, match="re-run `scribe process`"):
        rebuild_note(session, cfg)


def test_partial_session_keeps_warning_and_status(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    # Fail only the mic window so the run is partial but not empty.
    diar_env["failing"].add("mic_win_0001.wav")
    result = process_session(session, cfg)
    assert status_of(session) == "partial" and not result.complete
    save_manifest(session, speaker_names={"S1": "Albert"})

    rebuilt = rebuild_note(session, cfg)

    note = rebuilt.note_path.read_text(encoding="utf-8")
    assert "Incomplete:" in note and "Albert" in note
    assert status_of(session) == "partial"


def test_locked_session_raises_pipeline_error(tmp_path, processed):
    session, cfg, _ = processed
    with session_lock(session):
        with pytest.raises(PipelineError, match="already being processed"):
            rebuild_note(session, cfg)


def test_load_utterances_reads_old_format(tmp_path):
    rows = [{
        "start": "2026-01-01T10:00:00", "end": "2026-01-01T10:00:05",
        "speaker": "Others", "text": "hi", "raw_speaker": None,
    }]
    (tmp_path / "utterances.json").write_text(json.dumps(rows), encoding="utf-8")

    (u,) = load_utterances(tmp_path)

    assert u.start == datetime(2026, 1, 1, 10, 0, 0)
    assert u.text == "hi" and u.speaker == "Others"
    assert u.stream is None and u.window is None
    assert u.offset_ms is None and u.speaker_key is None
