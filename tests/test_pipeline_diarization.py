"""Pipeline tests for speaker labels (Phase 1b, step 6a).

Same stubbing approach as test_pipeline_speech.py: no network, LOCALAPPDATA
redirected away from real data. The fake Speech window here can attach a
`speaker` number to each phrase.
"""

from __future__ import annotations

import json

import pytest

from scribe import speech_transcriber
from scribe.config import DiarizationConfig
from scribe.pipeline import process_session
from scribe.transcriber import TranscriptionError
from test_pipeline import SUMMARY, make_session, status_of
from test_pipeline_speech import speech_cfg


@pytest.fixture
def diar_env(tmp_path, monkeypatch):
    """Stub Speech windows. `state["phrases"]` maps stream -> phrase list."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key-not-real")
    state = {"failing": set(), "phrases": {}}

    def fake_window(segment, cfg, api_key, force=False):
        hit = speech_transcriber._read_cache(segment, cfg)
        if hit is not None:
            return hit
        if segment.name in state["failing"]:
            raise TranscriptionError(f"{segment.name}: simulated failure")
        phrases = state["phrases"].get(segment.stream) or [{
            "text": f"hello from {segment.stream}",
            "offsetMilliseconds": 1000, "durationMilliseconds": 2000}]
        data = {"phrases": phrases}
        source = speech_transcriber.source_description(segment, cfg)
        speech_transcriber._t._write_cache_file(
            speech_transcriber.cache_path(segment),
            {**data, "_source": source,
             "_fingerprint": speech_transcriber.fingerprint(source)})
        return data

    monkeypatch.setattr("scribe.speech_transcriber.transcribe_window", fake_window)
    monkeypatch.setattr(
        "scribe.summariser.chat",
        lambda cfg, system, user: (SUMMARY, {"total_tokens": 1}),
    )
    monkeypatch.setattr(
        "scribe.transcriber.transcribe_segment",
        lambda *a, **k: pytest.fail("whisper path used"),
    )
    return state


def phrase(text, speaker, offset_ms, dur_ms=3000):
    p = {"text": text, "offsetMilliseconds": offset_ms,
         "durationMilliseconds": dur_ms}
    if speaker is not None:
        p["speaker"] = speaker
    return p


def two_speakers():
    """Two remote voices, both talking long enough to be kept (>= 5s).

    Offsets stay under 5s because the test audio is only 5 seconds long and
    phrases that start after the window ends are dropped.
    """
    return [
        phrase("Welcome everyone to the rollout meeting.", 1, 0, 6000),
        phrase("Thanks, glad to be here today.", 2, 1000, 6000),
        phrase("Let us start with the schedule.", 1, 2000, 1000),
    ]


def diar_cfg(tmp_path, enabled=True, keep_audio=True):
    cfg = speech_cfg(tmp_path, keep_audio=keep_audio)
    cfg.diarization = DiarizationConfig(enabled=enabled, min_speaker_seconds=5)
    return cfg


def manifest_of(session):
    return json.loads((session / "session.json").read_text(encoding="utf-8"))


def rows_of(session):
    return json.loads((session / "utterances.json").read_text(encoding="utf-8"))


def note_text(result):
    return result.note_path.read_text(encoding="utf-8")


def test_two_remote_speakers_get_labels_everywhere(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path))

    transcript = (session / "transcript.md").read_text(encoding="utf-8")
    assert "Speaker 1:**" in transcript and "Speaker 2:**" in transcript
    assert "Others:**" not in transcript
    note = note_text(result)
    assert "> [!info]" in note
    assert 'speakers: ["Speaker 1", "Speaker 2"]' in note

    m = manifest_of(session)
    assert m["diarization_status"] == "ok"
    assert m["folded_speakers"] == 0
    assert m["speaker_map"]["key_to_label"]
    assert set(m["speakers"]) == {"S1", "S2"}
    s1 = m["speakers"]["S1"]
    assert s1["talk_s"] == 7.0 and s1["sample"] == "speakers/S1.wav"
    assert s1["quote"] and s1["first_heard"]
    assert m["speaker_map_fp"]
    assert m["transcribed_segments"] == {"failed": 0, "total": 2}
    assert m["billable_minutes"] == round(m["billable_minutes"], 1)
    assert "note_speaker_names_fp" in m

    rows = rows_of(session)
    sys_rows = [r for r in rows if r["stream"] == "sys"]
    assert {r["speaker"] for r in sys_rows} == {"Speaker 1", "Speaker 2"}
    assert all(r["speaker_key"] for r in sys_rows)


def test_saved_names_with_matching_fp_are_used(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    process_session(session, cfg)

    m = manifest_of(session)
    m["speaker_names"] = {"S1": "Albert", "S2": "Beth"}
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")
    result = process_session(session, cfg)

    transcript = (session / "transcript.md").read_text(encoding="utf-8")
    assert "Albert:**" in transcript and "Beth:**" in transcript
    assert "Speaker 1" not in transcript
    note = note_text(result)
    assert 'speakers: ["Albert", "Beth"]' in note
    assert "[!info]" not in note  # everyone is named
    # The un-merged lines keep the default labels, never user names.
    assert {r["speaker"] for r in rows_of(session) if r["stream"] == "sys"} == {
        "Speaker 1", "Speaker 2"}
    assert manifest_of(session)["speaker_names"] == {"S1": "Albert", "S2": "Beth"}


def test_saved_names_with_different_fp_are_parked(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    process_session(session, cfg)

    m = manifest_of(session)
    m["speaker_names"] = {"S1": "Albert"}
    m["speakers_named_at"] = "2026-01-01T00:00:00"
    m["speaker_map_fp"] = "not-the-real-fingerprint"
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")
    result = process_session(session, cfg)

    m = manifest_of(session)
    assert "speaker_names" not in m
    assert m["speaker_names_stale"] == {"S1": "Albert"}
    assert m["speakers_named_at"] is None
    transcript = (session / "transcript.md").read_text(encoding="utf-8")
    assert "Albert" not in transcript and "Speaker 1:**" in transcript
    assert "Albert" not in note_text(result)


def test_no_speaker_numbers_means_failed_status(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = [
        phrase("Welcome everyone to the rollout meeting.", None, 0)]
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path))

    m = manifest_of(session)
    assert m["diarization_status"] == "failed"
    assert m["speakers"] == {}
    assert "Others:** Welcome" in (session / "transcript.md").read_text(
        encoding="utf-8")
    note = note_text(result)
    assert "[!info] Speaker labels were not available" in note
    assert "speakers:" not in note
    assert status_of(session) == "done"


def test_diarization_off_output_is_unchanged(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()  # numbers present but ignored
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path, enabled=False))

    transcript = (session / "transcript.md").read_text(encoding="utf-8")
    assert "Others:**" in transcript and "Speaker 1" not in transcript
    note = note_text(result)
    assert "[!info]" not in note and "speakers:" not in note
    m = manifest_of(session)
    assert m["diarization_status"] == "off"
    assert m["speakers"] == {} and m["folded_speakers"] == 0
    assert m["speaker_map"]["speakers"] == []
    assert m["transcribed_segments"] == {"failed": 0, "total": 2}
    assert all(r["speaker_key"] is None for r in rows_of(session))


def test_partial_run_records_segments_and_keeps_warning(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    diar_env["failing"].add("mic_win_0001.wav")
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path))

    assert not result.complete
    assert manifest_of(session)["transcribed_segments"] == {
        "failed": 1, "total": 2}
    assert "[!warning] Incomplete: 1 of 2" in note_text(result)
    assert status_of(session) == "partial"


def test_speaker_number_zero_is_a_real_speaker(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = [
        phrase("Welcome everyone to the rollout meeting.", 0, 0, 6000)]
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path))

    assert manifest_of(session)["diarization_status"] == "ok"
    assert "Speaker 1:**" in (session / "transcript.md").read_text(
        encoding="utf-8")
    assert "[!info]" in note_text(result)


# -- voice clips (Phase 1b, step 6b) ---------------------------------------

def clip_files(session):
    folder = session / "speakers"
    return sorted(f.name for f in folder.glob("*")) if folder.is_dir() else []


def test_clips_are_cut_for_each_speaker(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    process_session(session, diar_cfg(tmp_path))

    assert clip_files(session) == ["S1.wav", "S2.wav"]
    speakers = manifest_of(session)["speakers"]
    assert speakers["S1"]["sample"] == "speakers/S1.wav"
    assert speakers["S2"]["sample"] == "speakers/S2.wav"


def test_phrase_too_short_gives_no_sample(tmp_path, diar_env):
    # Speaker 1 talks 5.2s in total but only in 0.4s bursts: enough to be a
    # speaker, too short for a clip.
    diar_env["phrases"]["sys"] = [
        phrase(f"Okay {i}", 1, i * 380, 400) for i in range(13)]
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path))

    m = manifest_of(session)
    assert m["diarization_status"] == "ok"
    assert m["speakers"]["S1"]["sample"] is None
    assert clip_files(session) == []
    assert result.complete and status_of(session) == "done"


def test_clip_failure_for_one_speaker_never_fails_processing(
        tmp_path, diar_env, monkeypatch):
    diar_env["phrases"]["sys"] = two_speakers()
    real = __import__("scribe.pipeline", fromlist=["write_clip"]).write_clip

    def flaky(session_dir, utt, label):
        if label == "S1":
            raise RuntimeError("boom")
        return real(session_dir, utt, label)

    monkeypatch.setattr("scribe.pipeline.write_clip", flaky)
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path))

    speakers = manifest_of(session)["speakers"]
    assert speakers["S1"]["sample"] is None
    assert speakers["S2"]["sample"] == "speakers/S2.wav"
    assert result.complete and status_of(session) == "done"


def test_already_named_session_gets_no_new_clips(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    process_session(session, cfg)

    # Simulate `name-speakers`: names saved, clips already deleted.
    m = manifest_of(session)
    m["speaker_names"] = {"S1": "Albert", "S2": "Beth"}
    m["speakers_named_at"] = "2026-01-01T00:00:00"
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")
    for f in (session / "speakers").glob("*"):
        f.unlink()
    (session / "speakers").rmdir()

    process_session(session, cfg)
    assert clip_files(session) == []

    # And a clips folder that is there is left exactly as it is.
    (session / "speakers").mkdir()
    (session / "speakers" / "keep.wav").write_bytes(b"x")
    process_session(session, cfg)
    assert clip_files(session) == ["keep.wav"]


def test_rerun_with_different_map_recuts_clips(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    process_session(session, cfg)
    (session / "speakers" / "S9.wav").write_bytes(b"stale")

    m = manifest_of(session)
    m["speaker_map_fp"] = "not-the-real-fingerprint"
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")
    process_session(session, cfg)

    assert clip_files(session) == ["S1.wav", "S2.wav"]
    assert manifest_of(session)["speakers"]["S1"]["sample"] == "speakers/S1.wav"


def test_diarization_off_deletes_stale_clips(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    process_session(session, diar_cfg(tmp_path))
    assert clip_files(session) == ["S1.wav", "S2.wav"]

    process_session(session, diar_cfg(tmp_path, enabled=False))
    assert clip_files(session) == []
    assert manifest_of(session)["speakers"] == {}


def test_failed_diarization_deletes_stale_clips(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    process_session(session, cfg)
    assert clip_files(session) == ["S1.wav", "S2.wav"]

    # Same audio, but now the service returns no speaker numbers.
    diar_env["phrases"]["sys"] = [
        phrase("Welcome everyone to the rollout meeting.", None, 0)]
    for f in (session / "segments_speech").glob("*.json"):
        f.unlink()
    process_session(session, cfg)
    assert manifest_of(session)["diarization_status"] == "failed"
    assert clip_files(session) == []


def test_sweep_runs_on_session_parent_before_the_lock(
        tmp_path, diar_env, monkeypatch):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    seen = []

    def fake_sweep(root, *a, **k):
        seen.append((root, (session / "processing.lock").exists()))
        return 0

    monkeypatch.setattr("scribe.pipeline.sweep_old_clips", fake_sweep)
    process_session(session, diar_cfg(tmp_path))
    assert seen == [(session.parent, False)]


def test_sweep_failure_does_not_break_processing(
        tmp_path, diar_env, monkeypatch):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)

    def broken(*a, **k):
        raise OSError("disk on fire")

    monkeypatch.setattr("scribe.pipeline.sweep_old_clips", broken)
    result = process_session(session, diar_cfg(tmp_path))
    assert result.complete and status_of(session) == "done"


def test_retention_leaves_voice_clips_alone(tmp_path, diar_env):
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    result = process_session(session, diar_cfg(tmp_path, keep_audio=False))

    assert result.complete
    assert list(session.glob("*.wav")) == []             # raw audio gone
    assert list((session / "segments_speech").glob("*.wav")) == []
    assert clip_files(session) == ["S1.wav", "S2.wav"]   # clips stay


def test_save_with_all_labels_kept_gets_no_new_clips(tmp_path, diar_env):
    """Pressing Save without naming anyone still counts as "named", so a
    reprocess must not cut the (deleted) voice clips again."""
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    process_session(session, cfg)

    m = manifest_of(session)
    m["speaker_names"] = {}
    m["speakers_named_at"] = "2026-01-01T00:00:00"
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")
    for f in (session / "speakers").glob("*"):
        f.unlink()
    (session / "speakers").rmdir()

    process_session(session, cfg)
    assert clip_files(session) == []
    assert manifest_of(session)["speakers_named_at"] == "2026-01-01T00:00:00"


def test_named_stamp_without_names_is_cleared_when_the_map_changes(
        tmp_path, diar_env):
    """A Save with every label kept belongs to the OLD numbering. If the map
    changes, the session must ask again and get fresh clips."""
    diar_env["phrases"]["sys"] = two_speakers()
    session = make_session(tmp_path)
    cfg = diar_cfg(tmp_path)
    process_session(session, cfg)

    m = manifest_of(session)
    m["speaker_names"] = {}
    m["speakers_named_at"] = "2026-01-01T00:00:00"
    m["speaker_map_fp"] = "not-the-real-fingerprint"
    (session / "session.json").write_text(json.dumps(m), encoding="utf-8")
    process_session(session, cfg)

    m = manifest_of(session)
    assert m["speakers_named_at"] is None
    assert "speaker_names_stale" not in m
    assert clip_files(session) == ["S1.wav", "S2.wav"]
