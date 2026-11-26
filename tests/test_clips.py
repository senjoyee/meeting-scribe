"""Tests for scribe.clips. Only synthetic WAVs in tmp_path are used."""

from __future__ import annotations

import os
import struct
import wave
from datetime import datetime, timedelta, timezone

from scribe import clips
from scribe.clips import (
    CLIP_MAX_S,
    clip_path,
    delete_clips,
    pick_clip,
    sweep_old_clips,
    write_clip,
)
from scribe.merger import SPEAKER_OTHERS, Utterance
from scribe.proclock import LOCK_NAME

T0 = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)
RATE = 16000


def utt(sec, dur, raw=1, window=1, offset_ms=0, stream="sys"):
    return Utterance(
        start=T0 + timedelta(seconds=sec),
        end=T0 + timedelta(seconds=sec + dur),
        speaker=SPEAKER_OTHERS, text="hello there", raw_speaker=raw,
        stream=stream, window=window, offset_ms=offset_ms,
    )


def make_wav(session, seconds, window=1):
    d = session / "segments_speech"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"sys_win_{window:04d}.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(struct.pack("<h", 100) * int(seconds * RATE))
    return p


def frames_of(path):
    with wave.open(str(path), "rb") as w:
        return w.getnframes()


def leftovers(session):
    folder = session / "speakers"
    return list(folder.iterdir()) if folder.exists() else []


# ---- pick_clip ----

def test_longest_wins():
    a, b = utt(0, 2), utt(10, 5)
    assert pick_clip([a, b], ["w1:1"]) is b


def test_too_short_ignored():
    assert pick_clip([utt(0, 0.3)], ["w1:1"]) is None


def test_mic_and_other_keys_ignored():
    mic = utt(0, 5, stream="mic")
    other = utt(0, 5, raw=2)
    assert pick_clip([mic, other], ["w1:1"]) is None


def test_missing_window_or_offset_ignored():
    no_win = utt(0, 5)
    no_win.window = None
    no_off = utt(0, 5)
    no_off.offset_ms = None
    assert pick_clip([no_win, no_off], ["w1:1"]) is None


def test_tie_picks_earliest():
    late, early = utt(20, 3), utt(5, 3)
    assert pick_clip([late, early], ["w1:1"]) is early


def test_raw_speaker_zero_works():
    u = utt(0, 3, raw=0)
    assert pick_clip([u], ["w1:0"]) is u


# ---- write_clip ----

def test_write_normal_clip(tmp_path):
    make_wav(tmp_path, 20)
    out = write_clip(tmp_path, utt(0, 3, offset_ms=1000), "S1")
    assert out == clip_path(tmp_path, "S1")
    assert frames_of(out) == 3 * RATE


def test_clip_capped_at_max(tmp_path):
    make_wav(tmp_path, 30)
    out = write_clip(tmp_path, utt(0, 20), "S1")
    assert frames_of(out) == int(CLIP_MAX_S * RATE)


def test_clip_clamped_at_end_of_file(tmp_path):
    make_wav(tmp_path, 5)
    out = write_clip(tmp_path, utt(0, 4, offset_ms=3000), "S1")
    assert frames_of(out) == 2 * RATE


def test_offset_beyond_eof_returns_none(tmp_path):
    make_wav(tmp_path, 5)
    assert write_clip(tmp_path, utt(0, 3, offset_ms=60000), "S1") is None
    assert leftovers(tmp_path) == []


def test_missing_wav_returns_none_no_temp(tmp_path):
    assert write_clip(tmp_path, utt(0, 3), "S1") is None
    assert leftovers(tmp_path) == []


def test_output_params_match_source(tmp_path):
    src = make_wav(tmp_path, 10)
    out = write_clip(tmp_path, utt(0, 2), "S1")
    with wave.open(str(src)) as a, wave.open(str(out)) as b:
        assert (a.getnchannels(), a.getsampwidth(), a.getframerate()) == (
            b.getnchannels(), b.getsampwidth(), b.getframerate())


def test_overwrite_existing_clip(tmp_path):
    make_wav(tmp_path, 20)
    write_clip(tmp_path, utt(0, 2), "S1")
    out = write_clip(tmp_path, utt(0, 4), "S1")
    assert frames_of(out) == 4 * RATE
    assert [p.name for p in leftovers(tmp_path)] == ["S1.wav"]


# ---- delete_clips ----

def test_delete_clips_counts_and_removes_folder(tmp_path):
    make_wav(tmp_path, 20)
    write_clip(tmp_path, utt(0, 2), "S1")
    write_clip(tmp_path, utt(0, 2), "S2")
    (tmp_path / "speakers" / "S3.wav.1.2.tmp").write_bytes(b"x")
    assert delete_clips(tmp_path) == 2
    assert not (tmp_path / "speakers").exists()


def test_delete_clips_missing_folder(tmp_path):
    assert delete_clips(tmp_path) == 0


# ---- sweep_old_clips ----

def session_with_clip(root, name, age_days, now):
    s = root / name
    make_wav(s, 10)
    out = write_clip(s, utt(0, 2), "S1")
    t = now - age_days * 86400
    os.utime(out, (t, t))
    return s


def test_sweep_old_recent_locked_and_no_folder(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    old = session_with_clip(tmp_path, "old", 20, now)
    recent = session_with_clip(tmp_path, "recent", 3, now)
    locked = session_with_clip(tmp_path, "locked", 20, now)
    (locked / LOCK_NAME).write_bytes(b"")
    (tmp_path / "plain").mkdir()
    # Pretend "locked" is being processed (holding a real lock here would be
    # Windows-only and fragile).
    monkeypatch.setattr(clips, "is_locked", lambda s: s.name == "locked")
    assert sweep_old_clips(tmp_path, now=now) == 1
    assert not (old / "speakers").exists()
    assert (recent / "speakers" / "S1.wav").exists()
    assert (locked / "speakers" / "S1.wav").exists()
    assert (tmp_path / "plain").exists()
