"""Pipeline tests for the azure_speech engine.

Reuses the synthetic-session helpers from test_pipeline.py. Everything is
stubbed: no network, and LOCALAPPDATA is redirected away from real data.
"""

from __future__ import annotations

import json

import pytest

from scribe import speech_transcriber
from scribe.config import AzureSpeechConfig, DiarizationConfig, TranscriptionConfig
from scribe.pipeline import process_session
from scribe.transcriber import TranscriptionError
from test_pipeline import (  # noqa: F401  (env is a fixture used by one test)
    SUMMARY, cost_rows, env, make_cfg, make_session, status_of, wavs,
)


def speech_cfg(root, keep_audio=False):
    cfg = make_cfg(root, keep_audio=keep_audio)
    cfg.transcription = TranscriptionConfig(engine="azure_speech")
    cfg.azure_speech = AzureSpeechConfig(window_overlap_minutes=0)
    cfg.diarization = DiarizationConfig(enabled=False)
    return cfg


def speech_wavs(session):
    return list((session / "segments_speech").glob("*.wav"))


@pytest.fixture
def speech_env(tmp_path, monkeypatch):
    """Stub the Speech HTTP layer (transcribe_window) and the chat summary."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key-not-real")
    failing: set[str] = set()

    def fake_window(segment, cfg, api_key, force=False):
        hit = speech_transcriber._read_cache(segment, cfg)
        if hit is not None:
            return hit
        if segment.name in failing:
            raise TranscriptionError(f"{segment.name}: simulated failure")
        data = {"phrases": [{
            "text": f"hello from {segment.stream}",
            "offsetMilliseconds": 1000, "durationMilliseconds": 2000}]}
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
    # The whisper path must not be touched by these tests.
    monkeypatch.setattr(
        "scribe.transcriber.transcribe_segment",
        lambda *a, **k: pytest.fail("whisper path used"),
    )
    return failing


def test_speech_engine_processes_to_a_note(tmp_path, speech_env):
    session = make_session(tmp_path)
    result = process_session(session, speech_cfg(tmp_path, keep_audio=True))

    assert result.complete
    assert (result.failed_segments, result.total_segments) == (0, 2)
    assert status_of(session) == "done"
    assert "[!warning]" not in result.note_path.read_text(encoding="utf-8")
    manifest = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert manifest["transcription"] == {
        "engine": "azure_speech", "diarization": False}
    assert cost_rows(tmp_path) == 1
    assert len(speech_wavs(session)) == 2
    # Windows live in their own folder; whisper segments were not built.
    assert not (session / "segments").exists()
    transcript = (session / "transcript.md").read_text(encoding="utf-8")
    assert "Others:** hello from sys" in transcript
    assert "Me:** hello from mic" in transcript


def test_speech_engine_writes_utterances_json(tmp_path, speech_env):
    session = make_session(tmp_path)
    process_session(session, speech_cfg(tmp_path, keep_audio=True))
    rows = json.loads((session / "utterances.json").read_text(encoding="utf-8"))
    assert sorted(r["speaker"] for r in rows) == ["Me", "Others"]
    assert {"start", "end", "speaker", "text", "raw_speaker"} <= set(rows[0])
    assert not list(session.glob("utterances.json.*.tmp"))
    # Provenance keys: stream/window/offset_ms are set, speaker_key is null.
    assert {"stream", "window", "offset_ms", "speaker_key"} <= set(rows[0])
    by_stream = {r["stream"]: r for r in rows}
    assert set(by_stream) == {"sys", "mic"}
    assert by_stream["sys"]["offset_ms"] == 1000
    assert isinstance(by_stream["sys"]["window"], int)
    assert by_stream["sys"]["speaker_key"] is None
    assert by_stream["mic"]["raw_speaker"] is None


def test_one_failed_window_is_partial_and_keeps_audio(tmp_path, speech_env):
    session = make_session(tmp_path)
    speech_env.add("mic_win_0001.wav")

    result = process_session(session, speech_cfg(tmp_path, keep_audio=False))

    assert not result.complete
    assert (result.failed_segments, result.total_segments) == (1, 2)
    assert status_of(session) == "partial"
    assert (session / "mic_0001.wav").exists()
    assert (session / "segments_speech" / "mic_win_0001.wav").exists()
    assert "[!warning] Incomplete: 1 of 2" in result.note_path.read_text(
        encoding="utf-8")
    assert cost_rows(tmp_path) == 0
    assert (session / "utterances.json").exists()


def test_retry_finishes_and_retention_deletes_windows(tmp_path, speech_env):
    session = make_session(tmp_path)
    cfg = speech_cfg(tmp_path, keep_audio=False)
    speech_env.add("mic_win_0001.wav")
    first = process_session(session, cfg)
    assert not first.complete

    speech_env.clear()
    second = process_session(session, cfg)

    assert second.complete
    assert status_of(session) == "done"
    assert second.note_path == first.note_path
    assert wavs(session) == [] and speech_wavs(session) == []
    # The json caches stay, like the whisper ones.
    assert list((session / "segments_speech").glob("*.json"))


def test_pipeline_calls_transcribe_all_speech_with_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(
        "scribe.summariser.chat",
        lambda cfg, system, user: (SUMMARY, {"total_tokens": 1}),
    )
    seen = {}

    def fake_all(segments, cfg, parallel):
        seen["names"] = [s.name for s in segments]
        seen["parallel"] = parallel
        return {s.name: {"phrases": [{"text": f"x {s.stream}",
                                      "offsetMilliseconds": 0,
                                      "durationMilliseconds": 500}]}
                for s in segments}

    monkeypatch.setattr("scribe.speech_transcriber.transcribe_all_speech", fake_all)
    monkeypatch.setattr(
        "scribe.speech_transcriber.has_valid_cache", lambda s, c: True)

    session = make_session(tmp_path)
    result = process_session(session, speech_cfg(tmp_path, keep_audio=True))

    assert result.complete
    assert seen["names"] == ["sys_win_0001.wav", "mic_win_0001.wav"]
    assert seen["parallel"] == 1


def test_openai_engine_still_takes_the_whisper_path(tmp_path, env, monkeypatch):
    monkeypatch.setattr(
        "scribe.speech_transcriber.transcribe_all_speech",
        lambda *a, **k: pytest.fail("speech path used"),
    )
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path, keep_audio=True)

    result = process_session(session, cfg)

    assert result.complete
    assert (session / "segments" / "sys_seg_0001.wav").exists()
    assert not (session / "segments_speech").exists()
    assert not (session / "utterances.json").exists()
    manifest = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert "transcription" not in manifest
