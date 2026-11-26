"""Merger tests for Azure Speech phrases (utterances_from_speech)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from scribe.chunker import Segment
from scribe.merger import (
    SPEAKER_ME,
    SPEAKER_OTHERS,
    merge,
    to_transcript_lines,
    utterances_from_speech,
)

T0 = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)


def win(stream, time_map, own=None, index=1):
    s = Segment(
        index=index, stream=stream, path=Path(f"{stream}_win_{index:04d}.wav"),
        start_abs=time_map[0][1], duration_s=600.0, peak_rms=2000,
        time_map=time_map,
    )
    if own:
        s.own_start, s.own_end = own
    return s


def phrase(text, offset_ms, dur_ms=1000, **extra):
    return {"text": text, "offsetMilliseconds": offset_ms,
            "durationMilliseconds": dur_ms, **extra}


def test_ms_offsets_go_through_the_time_map_across_a_gap():
    # The second chunk starts 30 s later than a back-to-back layout would put it.
    tmap = [(0.0, T0), (60.0, T0 + timedelta(seconds=90))]
    w = win("sys", tmap)
    out = utterances_from_speech([w], {w.name: {"phrases": [
        phrase("before the gap", 10_000, 2500),
        phrase("after the gap", 65_000, 2000),
    ]}})
    assert out[0].start == T0 + timedelta(seconds=10)
    assert out[0].end == T0 + timedelta(seconds=12.5)
    assert out[1].start == T0 + timedelta(seconds=95)   # not +65
    assert out[1].end == T0 + timedelta(seconds=97)


def test_phrases_outside_the_own_range_are_dropped():
    own = (T0 + timedelta(seconds=10), T0 + timedelta(seconds=20))
    w = win("sys", [(0.0, T0)], own=own)
    out = utterances_from_speech([w], {w.name: {"phrases": [
        phrase("too early", 9_999),
        phrase("first kept", 10_000),
        phrase("last kept", 19_999),
        phrase("too late", 20_000),
    ]}})
    assert [u.text for u in out] == ["first kept", "last kept"]


def test_noise_is_filtered():
    w = win("mic", [(0.0, T0)])
    out = utterances_from_speech([w], {w.name: {"phrases": [
        phrase("...", 0), phrase("  ", 1000), phrase("real words", 2000)]}})
    assert [u.text for u in out] == ["real words"]


def test_speaker_labels_and_raw_speaker():
    sys_w = win("sys", [(0.0, T0)])
    mic_w = win("mic", [(0.0, T0)])
    out = utterances_from_speech(
        [sys_w, mic_w],
        {sys_w.name: {"phrases": [phrase("remote", 0, speaker=2)]},
         mic_w.name: {"phrases": [phrase("local", 500)]}},
    )
    by_text = {u.text: u for u in out}
    assert by_text["remote"].speaker == SPEAKER_OTHERS
    assert by_text["remote"].raw_speaker == 2
    assert by_text["local"].speaker == SPEAKER_ME
    assert by_text["local"].raw_speaker is None


def test_sys_phrases_carry_provenance_and_keep_speaker_zero():
    w = win("sys", [(0.0, T0)], index=3)
    out = utterances_from_speech([w], {w.name: {"phrases": [
        phrase("zero", 1500, speaker=0), phrase("one", 4000, speaker=1)]}})
    assert [(u.stream, u.window, u.offset_ms, u.raw_speaker) for u in out] == [
        ("sys", 3, 1500, 0), ("sys", 3, 4000, 1)]
    assert all(u.speaker_key is None for u in out)


def test_mic_phrases_never_get_a_raw_speaker():
    w = win("mic", [(0.0, T0)], index=2)
    out = utterances_from_speech([w], {w.name: {"phrases": [
        phrase("me talking", 700, speaker=1)]}})
    assert (out[0].stream, out[0].window, out[0].offset_ms) == ("mic", 2, 700)
    assert out[0].raw_speaker is None


def test_offset_ms_is_the_raw_file_offset_not_the_mapped_time():
    tmap = [(0.0, T0), (60.0, T0 + timedelta(seconds=90))]
    w = win("sys", tmap)
    out = utterances_from_speech([w], {w.name: {"phrases": [
        phrase("after the gap", 65_000)]}})
    assert out[0].start == T0 + timedelta(seconds=95)
    assert out[0].offset_ms == 65_000


def test_real_diarized_reply_gives_two_speakers():
    import json
    data = json.loads((Path(__file__).parent / "fixtures"
                       / "speech_diarized_tts.json").read_text(encoding="utf-8"))
    w = win("sys", [(0.0, T0)])
    out = utterances_from_speech([w], {w.name: data})
    assert len(out) == 23
    assert {u.raw_speaker for u in out} == {1, 2}


def test_output_feeds_merge_and_transcript_lines_unchanged():
    sys_w = win("sys", [(0.0, T0)])
    mic_w = win("mic", [(0.0, T0)])
    out = utterances_from_speech(
        [sys_w, mic_w],
        {sys_w.name: {"phrases": [phrase("hello", 1000), phrase("there", 2500)]},
         mic_w.name: {"phrases": [phrase("hi", 5000)]}},
    )
    assert to_transcript_lines(merge(out)) == [
        "**[09:40:01] Others:** hello there",
        "**[09:40:05] Me:** hi",
    ]


def test_missing_or_empty_results_are_skipped():
    w = win("sys", [(0.0, T0)])
    assert utterances_from_speech([w], {}) == []
    assert utterances_from_speech([w], {w.name: {}}) == []
