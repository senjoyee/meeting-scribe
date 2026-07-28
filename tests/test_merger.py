"""Merger tests: absolute-time interleaving, speaker labels, coalescing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from scribe.chunker import Segment
from scribe.merger import (
    SPEAKER_ME,
    SPEAKER_OTHERS,
    Utterance,
    merge,
    to_transcript_lines,
    utterances_from_results,
)

T0 = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)


def seg(stream: str, start_offset: float, index: int = 1, duration: float = 600.0):
    return Segment(
        index=index,
        stream=stream,
        path=Path(f"{stream}_seg_{index:04d}.wav"),
        start_abs=T0 + timedelta(seconds=start_offset),
        duration_s=duration,
        peak_rms=2000,
    )


def result(*items):
    return {"segments": [
        {"start": s, "end": e, "text": t} for s, e, t in items
    ]}


def utt(offset: float, speaker: str, text: str, length: float = 1.0):
    return Utterance(
        start=T0 + timedelta(seconds=offset),
        end=T0 + timedelta(seconds=offset + length),
        speaker=speaker,
        text=text,
    )


# -- speaker labelling ----------------------------------------------------


def test_sys_becomes_others_and_mic_becomes_me():
    segments = [seg("sys", 0), seg("mic", 0)]
    results = {
        "sys_seg_0001.wav": result((0, 1, "hello from them")),
        "mic_seg_0001.wav": result((2, 3, "hello from me")),
    }
    out = utterances_from_results(segments, results)
    assert {u.speaker for u in out} == {SPEAKER_OTHERS, SPEAKER_ME}
    assert next(u.text for u in out if u.speaker == SPEAKER_ME) == "hello from me"


# -- absolute timing ------------------------------------------------------


def test_offsets_are_added_to_the_segment_start():
    out = utterances_from_results(
        [seg("sys", 120)], {"sys_seg_0001.wav": result((30, 32, "spoken"))}
    )
    assert out[0].start == T0 + timedelta(seconds=150)


def test_streams_interleave_by_absolute_time_not_by_index():
    """The core guarantee: a late-starting sys stream must not be zipped to mic.

    sys segment 1 begins 100s after mic segment 1, so its content belongs
    later in the transcript despite sharing an index.
    """
    segments = [seg("mic", 0), seg("sys", 100)]
    results = {
        "mic_seg_0001.wav": result((0, 1, "first"), (200, 201, "third")),
        "sys_seg_0001.wav": result((0, 1, "second")),
    }
    merged = merge(utterances_from_results(segments, results))
    assert [u.text for u in merged] == ["first", "second", "third"]


def test_ordering_survives_segments_arriving_out_of_order():
    segments = [seg("sys", 600, index=2), seg("sys", 0, index=1)]
    results = {
        "sys_seg_0002.wav": result((0, 1, "later")),
        "sys_seg_0001.wav": result((0, 1, "earlier")),
    }
    merged = merge(utterances_from_results(segments, results))
    assert [u.text for u in merged] == ["earlier", "later"]


# -- coalescing -----------------------------------------------------------


def test_same_speaker_within_the_gap_is_joined():
    merged = merge([utt(0, SPEAKER_ME, "one"), utt(1.5, SPEAKER_ME, "two")])
    assert len(merged) == 1
    assert merged[0].text == "one two"


def test_same_speaker_beyond_the_gap_stays_separate():
    merged = merge([utt(0, SPEAKER_ME, "one"), utt(10, SPEAKER_ME, "two")])
    assert len(merged) == 2


def test_different_speakers_are_never_joined():
    merged = merge([utt(0, SPEAKER_ME, "one"), utt(1.1, SPEAKER_OTHERS, "two")])
    assert len(merged) == 2
    assert [u.speaker for u in merged] == [SPEAKER_ME, SPEAKER_OTHERS]


def test_merging_extends_the_end_time():
    merged = merge([utt(0, SPEAKER_ME, "a", length=1), utt(1.2, SPEAKER_ME, "b", length=2)])
    assert merged[0].end == T0 + timedelta(seconds=3.2)


def test_merge_does_not_mutate_its_input():
    original = [utt(0, SPEAKER_ME, "one"), utt(1.0, SPEAKER_ME, "two")]
    merge(original)
    assert original[0].text == "one"


# -- hallucination filtering (§8) ----------------------------------------


def test_empty_and_punctuation_only_segments_are_dropped():
    out = utterances_from_results(
        [seg("sys", 0)],
        {"sys_seg_0001.wav": result((0, 1, "   "), (1, 2, "..."), (2, 3, "real text"))},
    )
    assert [u.text for u in out] == ["real text"]


def test_repeated_single_token_is_dropped():
    out = utterances_from_results(
        [seg("sys", 0)], {"sys_seg_0001.wav": result((0, 5, "you you you you you you"))}
    )
    assert out == []


def test_thanks_for_watching_artifact_is_dropped():
    out = utterances_from_results(
        [seg("sys", 0)], {"sys_seg_0001.wav": result((0, 2, "Thank you"))}
    )
    assert out == []


# -- fallbacks and output -------------------------------------------------


def test_plain_text_response_without_timestamps_still_yields_text():
    """Not every deployment returns verbose_json segments (§5.4)."""
    out = utterances_from_results(
        [seg("sys", 60, duration=30)], {"sys_seg_0001.wav": {"text": "no timestamps"}}
    )
    assert len(out) == 1
    assert out[0].start == T0 + timedelta(seconds=60)
    assert out[0].end == T0 + timedelta(seconds=90)


def test_segments_without_results_are_skipped_not_fatal():
    """A failed segment leaves a gap; the rest of the transcript still builds."""
    segments = [seg("sys", 0, index=1), seg("sys", 600, index=2)]
    out = utterances_from_results(segments, {"sys_seg_0002.wav": result((0, 1, "kept"))})
    assert [u.text for u in out] == ["kept"]


def test_transcript_lines_are_formatted_per_the_spec_template():
    lines = to_transcript_lines([utt(0, SPEAKER_ME, "hello")])
    assert lines == ["**[09:40:00] Me:** hello"]
