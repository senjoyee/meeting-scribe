"""Chunker tests: segmentation limits, silence-aligned cuts, absolute timing."""

from __future__ import annotations

import array
import json
import math
import wave
from datetime import datetime, timedelta, timezone

import pytest

from scribe.chunker import DEFAULT_SILENCE_RMS, build_segments

RATE = 16000
START = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)


def tone(seconds: float, amplitude: int = 8000, rate: int = RATE) -> bytes:
    n = int(seconds * rate)
    return array.array(
        "h", [int(amplitude * math.sin(i * 2 * math.pi * 440 / rate)) for i in range(n)]
    ).tobytes()


def quiet(seconds: float, rate: int = RATE) -> bytes:
    return bytes(int(seconds * rate) * 2)


def write_session(tmp_path, stream: str, chunk_audio: list[bytes], rate: int = RATE):
    """Build a fake session folder with the given per-chunk audio."""
    chunks = []
    offset = 0.0
    for i, audio in enumerate(chunk_audio, start=1):
        name = f"{stream}_{i:04d}.wav"
        with wave.open(str(tmp_path / name), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(audio)
        duration = len(audio) / 2 / rate
        chunks.append({
            "index": i,
            "file": name,
            "start": (START + timedelta(seconds=offset)).isoformat(),
            "duration_s": duration,
        })
        offset += duration

    manifest = {
        "session_id": "test",
        "started": START.isoformat(),
        "sample_rate_out": rate,
        "streams": {stream: {"chunks": chunks}},
    }
    (tmp_path / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def build(tmp_path, manifest, stream, max_minutes=10.0, max_mb=20.0):
    return build_segments(
        tmp_path, manifest, stream, tmp_path / "segments",
        max_minutes=max_minutes, max_mb=max_mb,
    )


def test_short_stream_produces_one_segment(tmp_path):
    m = write_session(tmp_path, "sys", [tone(5)])
    segs = build(tmp_path, m, "sys")
    assert len(segs) == 1
    assert segs[0].duration_s == pytest.approx(5.0, abs=0.2)


def test_missing_stream_yields_nothing(tmp_path):
    m = write_session(tmp_path, "sys", [tone(1)])
    assert build(tmp_path, m, "mic") == []


def test_segments_respect_the_time_limit(tmp_path):
    """30s of audio with a 0.1-minute (6s) cap must split into several parts."""
    m = write_session(tmp_path, "sys", [tone(30)])
    segs = build(tmp_path, m, "sys", max_minutes=0.1)
    assert len(segs) >= 4
    for s in segs:
        # Soft cutting can land a little under; nothing may exceed the cap.
        assert s.duration_s <= 6.0 + 0.5


def test_no_audio_is_lost_across_segment_boundaries(tmp_path):
    """Total segment duration must equal the input duration."""
    m = write_session(tmp_path, "sys", [tone(30)])
    segs = build(tmp_path, m, "sys", max_minutes=0.1)
    assert sum(s.duration_s for s in segs) == pytest.approx(30.0, abs=0.3)


def test_segments_span_multiple_capture_chunks(tmp_path):
    """Capture chunks are 60s; segments regroup them, not mirror them."""
    m = write_session(tmp_path, "sys", [tone(10), tone(10), tone(10)])
    segs = build(tmp_path, m, "sys", max_minutes=10)
    assert len(segs) == 1
    assert segs[0].duration_s == pytest.approx(30.0, abs=0.3)


def test_first_segment_starts_at_the_recorded_wall_clock(tmp_path):
    """Absolute timing comes from the manifest, not from a counter."""
    m = write_session(tmp_path, "sys", [tone(5)])
    assert build(tmp_path, m, "sys")[0].start_abs == START


def test_later_segments_carry_forward_absolute_time(tmp_path):
    m = write_session(tmp_path, "sys", [tone(30)])
    segs = build(tmp_path, m, "sys", max_minutes=0.1)
    for prev, nxt in zip(segs, segs[1:]):
        gap = (nxt.start_abs - prev.start_abs).total_seconds()
        assert gap == pytest.approx(prev.duration_s, abs=0.3)


def test_absolute_time_survives_a_late_starting_stream(tmp_path):
    """The sys stream may begin seconds after mic; its times must reflect that."""
    late = START + timedelta(seconds=42)
    m = {
        "sample_rate_out": RATE,
        "streams": {"sys": {"chunks": [
            {"index": 1, "file": "sys_0001.wav",
             "start": late.isoformat(), "duration_s": 5.0}
        ]}},
    }
    with wave.open(str(tmp_path / "sys_0001.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes(tone(5))
    assert build(tmp_path, m, "sys")[0].start_abs == late


# -- silence handling -----------------------------------------------------


def test_pure_silence_is_flagged_silent(tmp_path):
    m = write_session(tmp_path, "sys", [quiet(5)])
    seg = build(tmp_path, m, "sys")[0]
    assert seg.is_silent
    assert seg.peak_rms < DEFAULT_SILENCE_RMS


def test_speech_is_not_flagged_silent(tmp_path):
    m = write_session(tmp_path, "mic", [tone(5)])
    assert not build(tmp_path, m, "mic")[0].is_silent


def test_a_single_sentence_in_a_long_silence_is_kept(tmp_path):
    """The failure this guards against is silent data loss.

    Judging a segment by its *average* loudness would drop this one: 28
    seconds of silence around 2 seconds of speech averages down to nothing.
    Peak-of-one-second keeps it.
    """
    audio = quiet(14) + tone(2) + quiet(14)
    m = write_session(tmp_path, "mic", [audio])
    segs = build(tmp_path, m, "mic", max_minutes=10)
    assert len(segs) == 1
    assert not segs[0].is_silent, "segment containing real speech was dropped"


def test_quiet_speech_above_the_floor_is_kept(tmp_path):
    """Measured mic speech ran RMS 500+; the floor is 50. Check the margin."""
    m = write_session(tmp_path, "mic", [tone(3, amplitude=300)])
    seg = build(tmp_path, m, "mic")[0]
    assert seg.peak_rms > DEFAULT_SILENCE_RMS
    assert not seg.is_silent


def test_microphone_noise_floor_is_treated_as_silence(tmp_path):
    """The Intel mic array idles around RMS 8; that must not be uploaded."""
    m = write_session(tmp_path, "mic", [tone(3, amplitude=11)])
    assert build(tmp_path, m, "mic")[0].is_silent


def test_cut_prefers_a_quiet_moment(tmp_path):
    """With a silent trough available, the cut should land in it, not mid-tone."""
    # 6s tone, 2s silence, 6s tone; cap forces a cut around the middle.
    audio = tone(6) + quiet(2) + tone(6)
    m = write_session(tmp_path, "sys", [audio])
    segs = build(tmp_path, m, "sys", max_minutes=0.15)  # 9s cap
    assert len(segs) >= 2
    # The first cut should fall inside the 6-8s silent trough, not at the 7.2s
    # soft limit by default. Allow tolerance for frame granularity.
    assert 5.5 <= segs[0].duration_s <= 8.5


def test_segment_files_are_written_as_16k_mono(tmp_path):
    m = write_session(tmp_path, "sys", [tone(3)])
    seg = build(tmp_path, m, "sys")[0]
    assert seg.path.exists()
    with wave.open(str(seg.path)) as w:
        assert (w.getnchannels(), w.getframerate(), w.getsampwidth()) == (1, RATE, 2)
