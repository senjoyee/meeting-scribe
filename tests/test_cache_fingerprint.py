"""Transcription cache fingerprints: a cached result is reused only if it
was made from the same audio and settings.

Segment files are rebuilt and renamed on every run, so "sys_seg_0002" can
cover different audio next time. All offline: the HTTP call is stubbed.
"""

from __future__ import annotations

import array
import json
import math
import wave
from datetime import datetime, timedelta, timezone

import pytest

from scribe.chunker import Segment, build_segments
from scribe.transcriber import (
    AzureConfig,
    cache_path,
    has_valid_cache,
    transcribe_all,
    transcribe_segment,
)

RATE = 16000
T0 = datetime(2026, 11, 25, 9, 0, 0, tzinfo=timezone.utc)


def az(**kw):
    base = dict(endpoint="https://example.openai.azure.com",
                api_version="2024-06-01", deployment="whisper", language="en")
    base.update(kw)
    return AzureConfig(**base)


def make_segment(tmp_path, chunks=("sys_0001.wav",), name="sys_seg_0001.wav"):
    path = tmp_path / name
    path.write_bytes(b"RIFF fake wav payload")
    return Segment(index=1, stream="sys", path=path, start_abs=T0,
                   duration_s=60.0, peak_rms=2000, sources=list(chunks))


@pytest.fixture
def uploads(monkeypatch):
    """Stub the HTTP call; returns the list of uploaded file names."""
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key-not-real")
    seen: list[str] = []

    class Resp:
        status_code = 200
        ok = True
        headers: dict = {}

        def json(self):
            return {"text": "fresh",
                    "segments": [{"start": 0, "end": 1, "text": "fresh"}]}

    def fake_post(url, **kwargs):
        seen.append(kwargs["files"]["file"][0])
        return Resp()

    monkeypatch.setattr("scribe.transcriber.requests.post", fake_post)
    return seen


def test_cache_is_written_with_source_and_fingerprint(tmp_path, uploads):
    s = make_segment(tmp_path)
    transcribe_segment(s, az(vocabulary_hint="Kubernetes"), "k")
    data = json.loads(cache_path(s).read_text(encoding="utf-8"))
    assert data["_source"]["chunks"] == ["sys_0001.wav"]
    assert data["_source"]["language"] == "en"
    assert data["_source"]["deployment"] == "whisper"
    assert data["_source"]["prompt"] == "Kubernetes"
    assert data["_source"]["start"] == T0.isoformat()
    assert len(data["_fingerprint"]) == 64


def test_same_inputs_reuse_the_cache_and_hide_the_metadata(tmp_path, uploads):
    s = make_segment(tmp_path)
    transcribe_segment(s, az(), "k")
    result = transcribe_segment(s, az(), "k")
    assert uploads == ["sys_seg_0001.wav"]  # only the first call uploaded
    assert "_source" not in result and "_fingerprint" not in result


def test_changed_language_re_uploads(tmp_path, uploads, caplog):
    s = make_segment(tmp_path)
    transcribe_segment(s, az(language="en"), "k")
    with caplog.at_level("INFO"):
        transcribe_segment(s, az(language="fr"), "k")
    assert len(uploads) == 2
    assert "cache stale for sys_seg_0001.wav, re-transcribing" in caplog.text


@pytest.mark.parametrize("change", [
    dict(vocabulary_hint="new jargon"), dict(deployment="whisper-2"),
])
def test_changed_prompt_or_deployment_re_uploads(tmp_path, uploads, change):
    s = make_segment(tmp_path)
    transcribe_segment(s, az(), "k")
    transcribe_segment(s, az(**change), "k")
    assert len(uploads) == 2


def test_changed_chunk_list_re_uploads(tmp_path, uploads):
    transcribe_segment(make_segment(tmp_path), az(), "k")
    other = make_segment(tmp_path, chunks=("sys_0001.wav", "sys_0002.wav"))
    transcribe_segment(other, az(), "k")
    assert len(uploads) == 2


def test_legacy_cache_is_trusted_once_and_stamped(tmp_path, uploads):
    s = make_segment(tmp_path)
    cache_path(s).write_text(json.dumps(
        {"text": "old", "segments": [{"start": 0, "end": 1, "text": "old"}]}),
        encoding="utf-8")
    assert has_valid_cache(s, az())
    assert transcribe_segment(s, az(), "k")["text"] == "old"
    assert uploads == []  # not re-billed
    stamped = json.loads(cache_path(s).read_text(encoding="utf-8"))
    assert "_source" in stamped and "_fingerprint" in stamped
    # Once stamped, it is protected: a changed config now counts as stale.
    assert not has_valid_cache(s, az(language="de"))


def test_has_valid_cache_is_false_for_missing_stale_or_corrupt(tmp_path, uploads):
    s = make_segment(tmp_path)
    assert not has_valid_cache(s, az())
    transcribe_segment(s, az(), "k")
    assert has_valid_cache(s, az())
    assert not has_valid_cache(s, az(language="fr"))
    cache_path(s).write_text("{not json", encoding="utf-8")
    assert not has_valid_cache(s, az())


# -- the cache_demo scenario: same names, different audio ------------------


def _tone(seconds):
    n = int(seconds * RATE)
    return array.array(
        "h", [int(8000 * math.sin(i * 2 * math.pi * 440 / RATE)) for i in range(n)]
    ).tobytes()


def _session(tmp_path, chunk_count=6):
    chunks = []
    for i in range(1, chunk_count + 1):
        name = f"sys_{i:04d}.wav"
        with wave.open(str(tmp_path / name), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(_tone(20))
        chunks.append({"index": i, "file": name, "duration_s": 20.0,
                       "start": (T0 + timedelta(seconds=20 * (i - 1))).isoformat()})
    return {"session_id": "t", "started": T0.isoformat(), "sample_rate_out": RATE,
            "streams": {"sys": {"chunks": chunks}}}


def test_rebuilding_segments_with_new_limits_re_transcribes_changed_ones(
        tmp_path, uploads):
    manifest = _session(tmp_path)

    def build(minutes):
        return build_segments(tmp_path, manifest, "sys", tmp_path / "segments",
                              max_minutes=minutes, max_mb=20.0)

    first = build(1.0)
    transcribe_all(first, az(), workers=1)
    n_first = len(uploads)
    assert n_first == len(first) >= 2

    # Same limits again: everything is cached.
    transcribe_all(build(1.0), az(), workers=1)
    assert len(uploads) == n_first

    # New limits: "sys_seg_0001" now covers different audio, so it must be
    # re-uploaded even though a file with that name was already cached.
    second = build(2.0)
    assert second[0].duration_s != first[0].duration_s
    transcribe_all(second, az(), workers=1)
    assert "sys_seg_0001.wav" in uploads[n_first:]
    assert all(has_valid_cache(s, az()) for s in second)
