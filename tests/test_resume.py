"""Resume tests (ground rule 4, FR-11).

Re-running `scribe process` on a half-finished session must not re-upload what
already succeeded. Every test here pre-seeds the on-disk cache and asserts that
no network call is attempted for those segments — so the whole file runs
offline.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scribe.chunker import Segment
from scribe.transcriber import (
    AuthError,
    AzureConfig,
    TranscriptionError,
    cache_path,
    estimate_minutes,
    transcribe_all,
    transcribe_segment,
)

T0 = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)

AZ = AzureConfig(
    endpoint="https://example.openai.azure.com",
    api_version="2024-06-01",
    deployment="whisper",
    language="en",
)


def make_segment(tmp_path, name="sys_seg_0001.wav", peak_rms=2000, duration=60.0):
    path = tmp_path / name
    path.write_bytes(b"RIFF fake wav payload")
    return Segment(
        index=1, stream="sys", path=path, start_abs=T0,
        duration_s=duration, peak_rms=peak_rms,
    )


def seed_cache(segment: Segment, text="cached text"):
    cache_path(segment).write_text(
        json.dumps({"text": text, "segments": [{"start": 0, "end": 1, "text": text}]}),
        encoding="utf-8",
    )


class Boom(AssertionError):
    """Raised if code attempts a network call it should have skipped."""


@pytest.fixture
def no_network(monkeypatch):
    def explode(*a, **k):
        raise Boom("network call attempted when cache should have been used")
    monkeypatch.setattr("scribe.transcriber.requests.post", explode)


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key-not-real")


# -- the core resume guarantee -------------------------------------------


def test_cached_segment_is_not_re_uploaded(tmp_path, no_network, api_key):
    s = make_segment(tmp_path)
    seed_cache(s)
    assert transcribe_segment(s, AZ, "test-key")["text"] == "cached text"


def test_transcribe_all_skips_every_cached_segment(tmp_path, no_network, api_key):
    segs = [make_segment(tmp_path, f"sys_seg_{i:04d}.wav") for i in range(1, 4)]
    for s in segs:
        seed_cache(s, f"text {s.name}")
    results = transcribe_all(segs, AZ, workers=2)
    assert len(results) == 3
    assert results["sys_seg_0002.wav"]["text"] == "text sys_seg_0002.wav"


def test_partial_resume_only_uploads_the_missing_segment(tmp_path, monkeypatch, api_key):
    segs = [make_segment(tmp_path, f"sys_seg_{i:04d}.wav") for i in range(1, 4)]
    seed_cache(segs[0])
    seed_cache(segs[2])

    uploaded = []

    class FakeResponse:
        status_code = 200
        ok = True
        headers: dict = {}

        def json(self):
            return {"text": "fresh", "segments": [{"start": 0, "end": 1, "text": "fresh"}]}

    def fake_post(url, **kwargs):
        uploaded.append(kwargs["files"]["file"][0])
        return FakeResponse()

    monkeypatch.setattr("scribe.transcriber.requests.post", fake_post)
    results = transcribe_all(segs, AZ, workers=1)

    assert uploaded == ["sys_seg_0002.wav"], "re-uploaded already-cached segments"
    assert len(results) == 3


def test_a_fresh_upload_is_written_to_the_cache(tmp_path, monkeypatch, api_key):
    """The cache write must happen before returning, or a crash costs money."""
    s = make_segment(tmp_path)

    class FakeResponse:
        status_code = 200
        ok = True
        headers: dict = {}

        def json(self):
            return {"text": "fresh"}

    monkeypatch.setattr("scribe.transcriber.requests.post", lambda *a, **k: FakeResponse())
    transcribe_segment(s, AZ, "test-key")

    assert cache_path(s).exists()
    assert json.loads(cache_path(s).read_text())["text"] == "fresh"
    assert list(tmp_path.glob("*.tmp")) == []


def test_force_bypasses_the_cache(tmp_path, monkeypatch, api_key):
    s = make_segment(tmp_path)
    seed_cache(s, "old")

    class FakeResponse:
        status_code = 200
        ok = True
        headers: dict = {}

        def json(self):
            return {"text": "new"}

    monkeypatch.setattr("scribe.transcriber.requests.post", lambda *a, **k: FakeResponse())
    assert transcribe_segment(s, AZ, "k", force=True)["text"] == "new"


# -- silent segments never cost money ------------------------------------


def test_silent_segments_are_never_uploaded(tmp_path, no_network, api_key):
    silent = make_segment(tmp_path, "sys_seg_0001.wav", peak_rms=5)
    assert transcribe_all([silent], AZ) == {}


def test_billable_minutes_exclude_silent_segments(tmp_path):
    loud = make_segment(tmp_path, "a.wav", peak_rms=2000, duration=120)
    silent = make_segment(tmp_path, "b.wav", peak_rms=3, duration=600)
    assert estimate_minutes([loud, silent]) == pytest.approx(2.0)


# -- credentials and configuration ---------------------------------------


def test_missing_api_key_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    with pytest.raises(AuthError, match="AZURE_OPENAI_API_KEY"):
        transcribe_all([make_segment(tmp_path)], AZ)


def test_placeholder_endpoint_is_rejected_before_any_upload():
    class FakeCfg:
        azure_openai = {"endpoint": "https://<resource>.openai.azure.com"}
        pipeline: dict = {}

    with pytest.raises(TranscriptionError, match="endpoint is not set"):
        AzureConfig.from_config(FakeCfg())


def test_url_is_built_to_the_azure_transcriptions_route():
    assert AZ.url == (
        "https://example.openai.azure.com/openai/deployments/whisper"
        "/audio/transcriptions?api-version=2024-06-01"
    )


def test_auth_failure_is_not_retried(tmp_path, monkeypatch, api_key):
    """401 means the key is wrong; retrying six times just wastes time."""
    s = make_segment(tmp_path)
    calls = []

    class FakeResponse:
        status_code = 401
        ok = False
        headers: dict = {}
        text = "unauthorized"

    def fake_post(*a, **k):
        calls.append(1)
        return FakeResponse()

    monkeypatch.setattr("scribe.transcriber.requests.post", fake_post)
    with pytest.raises(AuthError):
        transcribe_segment(s, AZ, "bad-key")
    assert len(calls) == 1


def test_rate_limiting_is_retried_then_succeeds(tmp_path, monkeypatch, api_key):
    s = make_segment(tmp_path)
    monkeypatch.setattr("scribe.transcriber.time.sleep", lambda *_: None)
    calls = []

    class Rate:
        status_code = 429
        ok = False
        headers = {"Retry-After": "0"}
        text = "slow down"

    class Good:
        status_code = 200
        ok = True
        headers: dict = {}

        def json(self):
            return {"text": "eventually"}

    def fake_post(*a, **k):
        calls.append(1)
        return Rate() if len(calls) < 3 else Good()

    monkeypatch.setattr("scribe.transcriber.requests.post", fake_post)
    assert transcribe_segment(s, AZ, "k")["text"] == "eventually"
    assert len(calls) == 3
