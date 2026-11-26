"""Window planning and writing for the Speech engine (Phase 1a, part A)."""

from __future__ import annotations

import array
import math
import wave
from datetime import datetime, timedelta, timezone

import pytest

from scribe.chunker import DEFAULT_SILENCE_RMS
from scribe.windows import offset_to_abs, plan_windows, write_window

RATE = 16000
START = datetime(2026, 11, 26, 9, 0, 0, tzinfo=timezone.utc)


def fake_chunks(count, dur=60.0, gap_before=None, stream="sys"):
    """Manifest-style chunk records, back to back unless a gap is requested.

    gap_before: {chunk_number: seconds_of_gap_before_it}
    """
    gap_before = gap_before or {}
    out, t = [], 0.0
    for i in range(1, count + 1):
        t += gap_before.get(i, 0)
        out.append({
            "index": i,
            "file": f"{stream}_{i:04d}.wav",
            "start": (START + timedelta(seconds=t)).isoformat(),
            "duration_s": dur,
        })
        t += dur
    return out


def tone(seconds, amplitude=8000):
    n = int(seconds * RATE)
    return array.array(
        "h", [int(amplitude * math.sin(i * 2 * math.pi * 440 / RATE)) for i in range(n)]
    ).tobytes()


def quiet(seconds):
    return bytes(int(seconds * RATE) * 2)


def write_real_chunks(tmp_path, audio, gap_before=None, stream="sys"):
    """Write real WAVs for `audio` (list of PCM byte strings) and return records."""
    gap_before = gap_before or {}
    records, t = [], 0.0
    for i, pcm in enumerate(audio, start=1):
        t += gap_before.get(i, 0)
        name = f"{stream}_{i:04d}.wav"
        with wave.open(str(tmp_path / name), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        dur = len(pcm) / 2 / RATE
        records.append({
            "index": i, "file": name,
            "start": (START + timedelta(seconds=t)).isoformat(),
            "duration_s": dur,
        })
        t += dur
    return records


# ---------------------------------------------------------------- planning

def test_130_minute_chunks_make_two_windows_of_120_minutes():
    plans = plan_windows(fake_chunks(130), window_s=120 * 60)
    assert len(plans) == 2
    assert len(plans[0].chunks) == 120 and plans[0].duration_s == 7200
    assert len(plans[1].chunks) == 10
    assert [p.index for p in plans] == [1, 2]


def test_short_meeting_is_a_single_window():
    plans = plan_windows(fake_chunks(35), window_s=120 * 60)
    assert len(plans) == 1
    assert plans[0].duration_s == 35 * 60


def test_no_chunks_gives_no_windows():
    assert plan_windows([], window_s=7200) == []


def test_chunks_are_never_split_and_never_exceed_the_window():
    plans = plan_windows(fake_chunks(10, dur=60), window_s=250)
    assert [len(p.chunks) for p in plans] == [4, 4, 2]
    assert all(p.duration_s <= 250 for p in plans)


def test_an_oversized_chunk_still_gets_a_window():
    plans = plan_windows(fake_chunks(2, dur=500), window_s=100)
    assert len(plans) == 2


def test_chunks_are_ordered_by_start_time_not_list_order():
    chunks = fake_chunks(3)
    plans = plan_windows(list(reversed(chunks)), window_s=7200)
    assert [c["index"] for c in plans[0].chunks] == [1, 2, 3]


def test_bad_arguments_are_rejected():
    with pytest.raises(ValueError):
        plan_windows(fake_chunks(2), window_s=0)
    with pytest.raises(ValueError):
        plan_windows(fake_chunks(2), window_s=100, overlap_s=100)
    with pytest.raises(ValueError):
        plan_windows(fake_chunks(2), window_s=100, overlap_s=-1)


def test_without_overlap_own_range_is_the_window_span():
    plans = plan_windows(fake_chunks(130), window_s=7200)
    for p in plans:
        assert p.own_start == p.start_abs
        assert p.own_end == p.end_abs
    assert plans[0].own_end == plans[1].own_start


# ----------------------------------------------------------------- overlap

def test_overlap_shares_chunks_and_splits_the_shared_part_in_the_middle():
    # 10 one-minute chunks, windows of 6 min, overlap 2 min.
    plans = plan_windows(fake_chunks(10), window_s=360, overlap_s=120)
    assert [(p.chunks[0]["index"], p.chunks[-1]["index"]) for p in plans] == [
        (1, 6), (5, 10),
    ]
    # Shared stretch is minutes 4..6 -> window 1 keeps up to minute 5.
    assert plans[0].own_end == START + timedelta(minutes=5)
    assert plans[1].own_start == START + timedelta(minutes=5)
    assert plans[0].own_start == plans[0].start_abs
    assert plans[1].own_end == plans[1].end_abs


def test_overlap_always_moves_forward():
    # Overlap bigger than one chunk but windows only fit two chunks.
    plans = plan_windows(fake_chunks(6), window_s=120, overlap_s=110)
    starts = [p.chunks[0]["index"] for p in plans]
    assert starts == sorted(set(starts))
    assert plans[-1].chunks[-1]["index"] == 6


# ------------------------------------------------------------ offset_to_abs

def test_offset_maps_linearly_when_there_is_no_gap():
    plan = plan_windows(fake_chunks(3), window_s=7200)[0]
    assert offset_to_abs(plan.time_map, 0) == START
    assert offset_to_abs(plan.time_map, 90) == START + timedelta(seconds=90)


def test_offset_is_correct_after_a_gap_between_chunks():
    # 5-minute gap before chunk 3 (e.g. headset swapped).
    chunks = fake_chunks(3, gap_before={3: 300})
    plan = plan_windows(chunks, window_s=7200)[0]
    # 130 s into the window file = 10 s into chunk 3, which began at 120+300 s.
    got = offset_to_abs(plan.time_map, 130)
    assert got == START + timedelta(seconds=430)
    # The naive "window start + offset" would be 300 s too early.
    assert got != plan.start_abs + timedelta(seconds=130)


def test_offset_exactly_on_a_chunk_boundary_uses_the_new_chunk():
    plan = plan_windows(fake_chunks(2, gap_before={2: 30}), window_s=7200)[0]
    assert offset_to_abs(plan.time_map, 60) == START + timedelta(seconds=90)


def test_offset_past_the_end_extends_the_last_chunk():
    plan = plan_windows(fake_chunks(2), window_s=7200)[0]
    assert offset_to_abs(plan.time_map, 125) == START + timedelta(seconds=125)


def test_empty_time_map_is_an_error():
    with pytest.raises(ValueError):
        offset_to_abs([], 1.0)


# ------------------------------------------------------------- write_window

def test_write_window_joins_chunks_into_one_16k_mono_file(tmp_path):
    records = write_real_chunks(tmp_path, [tone(3), tone(2), tone(4)])
    plan = plan_windows(records, window_s=600, stream="sys")[0]
    out = tmp_path / "win" / "sys_win_0001.wav"
    seg = write_window(tmp_path, plan, out)

    with wave.open(str(out), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, RATE)
        assert w.getnframes() == 9 * RATE
    assert seg.duration_s == 9.0
    assert seg.stream == "sys" and seg.index == 1
    assert seg.sources == [r["file"] for r in records]
    assert seg.start_abs == START
    assert not seg.is_silent
    assert seg.own_start == plan.own_start and seg.own_end == plan.own_end


def test_write_window_time_map_follows_the_gap(tmp_path):
    records = write_real_chunks(tmp_path, [tone(3), tone(2)], gap_before={2: 60})
    plan = plan_windows(records, window_s=600)[0]
    seg = write_window(tmp_path, plan, tmp_path / "w.wav")

    assert [round(o, 3) for o, _ in seg.time_map] == [0.0, 3.0]
    # 1 s into the second chunk = 4 s into the file = 3 + 60 + 1 s after START.
    assert offset_to_abs(seg.time_map, 4.0) == START + timedelta(seconds=64)


def test_all_silent_window_is_flagged_silent(tmp_path):
    records = write_real_chunks(tmp_path, [quiet(5), quiet(5)])
    plan = plan_windows(records, window_s=600)[0]
    seg = write_window(tmp_path, plan, tmp_path / "w.wav")
    assert seg.peak_rms < DEFAULT_SILENCE_RMS
    assert seg.is_silent


def test_one_loud_second_in_a_long_silence_keeps_the_window(tmp_path):
    records = write_real_chunks(tmp_path, [quiet(20), tone(2), quiet(20)])
    plan = plan_windows(records, window_s=600)[0]
    seg = write_window(tmp_path, plan, tmp_path / "w.wav")
    assert not seg.is_silent


def test_missing_chunk_is_skipped_and_the_time_map_stays_honest(tmp_path):
    records = write_real_chunks(tmp_path, [tone(2), tone(2), tone(2)])
    (tmp_path / records[1]["file"]).unlink()
    plan = plan_windows(records, window_s=600)[0]
    seg = write_window(tmp_path, plan, tmp_path / "w.wav")

    assert seg.duration_s == 4.0
    assert [o for o, _ in seg.time_map] == [0.0, 2.0]
    # Position 2 s in the file is the start of chunk 3, which began at 4 s.
    assert offset_to_abs(seg.time_map, 2.0) == START + timedelta(seconds=4)


def test_write_window_does_not_load_the_whole_window(tmp_path, monkeypatch):
    """Frames are streamed: no single wave read may be larger than one frame."""
    records = write_real_chunks(tmp_path, [tone(3), tone(3)])
    plan = plan_windows(records, window_s=600)[0]

    sizes = []
    real_read = wave.Wave_read.readframes

    def spy(self, n):
        data = real_read(self, n)
        sizes.append(len(data))
        return data

    monkeypatch.setattr(wave.Wave_read, "readframes", spy)
    write_window(tmp_path, plan, tmp_path / "w.wav")
    assert max(sizes) <= int(RATE * 2 * 0.1)
