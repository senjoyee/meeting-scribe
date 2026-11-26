"""Tests for the pure speaker-labelling logic (scribe.speakers)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scribe.chunker import Segment
from scribe.merger import (
    SPEAKER_ME,
    SPEAKER_OTHERS,
    Utterance,
    utterances_from_speech,
)
from scribe.speakers import (
    CALLOUT_FAILED,
    CALLOUT_MANY,
    CALLOUT_ONE,
    SpeakerMap,
    apply_names,
    assign_labels,
    callout_text,
    clean_name,
    label_utterances,
    map_fp,
    names_fp,
    parse_set,
)

T0 = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)


def sys_u(sec, dur, raw, text="hello there everyone today", window=1):
    return Utterance(
        start=T0 + timedelta(seconds=sec),
        end=T0 + timedelta(seconds=sec + dur),
        speaker=SPEAKER_OTHERS, text=text, raw_speaker=raw,
        stream="sys", window=window, offset_ms=int(sec * 1000),
    )


def mic_u(sec, dur, text="my own words here"):
    return Utterance(
        start=T0 + timedelta(seconds=sec),
        end=T0 + timedelta(seconds=sec + dur),
        speaker=SPEAKER_ME, text=text, stream="mic", window=1,
    )


def test_speaker_zero_is_a_real_speaker():
    smap = assign_labels([sys_u(0, 10, 0)], 5)
    assert smap.status == "ok"
    assert [s.label for s in smap.speakers] == ["S1"]
    assert smap.key_to_label == {"w1:0": "S1"}


def test_same_raw_number_in_two_windows_gives_two_speakers():
    utts = [sys_u(0, 10, 1, window=1), sys_u(700, 10, 1, window=2)]
    smap = assign_labels(utts, 5)
    assert smap.key_to_label == {"w1:1": "S1", "w2:1": "S2"}
    out = label_utterances(utts, smap)
    assert [u.speaker_key for u in out] == ["w1:1", "w2:1"]


def test_numbering_is_by_first_heard_not_by_raw_number():
    utts = [sys_u(0, 10, 7), sys_u(20, 10, 3)]
    smap = assign_labels(utts, 5)
    assert smap.key_to_label == {"w1:7": "S1", "w1:3": "S2"}
    assert smap.speakers[0].first_heard == T0


def test_tie_on_start_is_broken_by_key_string():
    utts = [sys_u(0, 10, 2), sys_u(0, 10, 1)]
    smap = assign_labels(utts, 5)
    assert smap.key_to_label == {"w1:1": "S1", "w1:2": "S2"}


def test_quiet_speakers_fold_into_others():
    utts = [sys_u(0, 10, 1), sys_u(12, 2, 2), sys_u(15, 1.5, 3)]
    smap = assign_labels(utts, 5)
    assert [s.label for s in smap.speakers] == ["S1"]
    assert smap.folded == 2
    assert smap.key_to_label["w1:2"] == SPEAKER_OTHERS
    out = label_utterances(utts, smap)
    assert [u.speaker for u in out] == ["Speaker 1", "Others", "Others"]


def test_talk_time_adds_up_across_phrases():
    utts = [sys_u(0, 3, 1), sys_u(10, 3, 1)]
    smap = assign_labels(utts, 5)
    assert smap.speakers[0].talk_s == 6.0


def test_status_failed_when_sys_speech_has_no_numbers():
    smap = assign_labels([sys_u(0, 10, None), mic_u(20, 5)], 5)
    assert smap.status == "failed"
    assert smap.speakers == []


def test_status_ok_when_only_some_sys_phrases_lack_a_number():
    smap = assign_labels([sys_u(0, 10, 1), sys_u(20, 5, None)], 5)
    assert smap.status == "ok"


def test_status_ok_and_empty_when_no_sys_utterances():
    smap = assign_labels([mic_u(0, 10)], 5)
    assert smap.status == "ok"
    assert smap.speakers == []
    assert assign_labels([], 5).status == "ok"


def quote_of(text):
    return assign_labels([sys_u(0, 10, 1, text=text)], 5).speakers[0].quote


def test_quote_skips_short_utterances():
    utts = [sys_u(0, 5, 1, text="Yes."),
            sys_u(6, 5, 1, text="We should start with the budget. Then more.")]
    assert assign_labels(utts, 5).speakers[0].quote == \
        "We should start with the budget."


def test_quote_falls_back_to_first_utterance_if_all_short():
    utts = [sys_u(0, 6, 1, text="Good morning."), sys_u(7, 6, 1, text="Yes.")]
    assert assign_labels(utts, 5).speakers[0].quote == "Good morning."


def test_quote_cuts_at_sentence_end_within_100_chars():
    assert quote_of("Is this the right plan? I think so and more words") == \
        "Is this the right plan?"


def test_quote_without_sentence_end_cuts_at_word_boundary_with_ellipsis():
    text = " ".join(["word"] * 40)          # 199 chars, no punctuation
    q = quote_of(text)
    assert q.endswith("…")
    assert len(q) <= 101
    assert q[:-1].endswith("word")


def test_quote_sentence_end_beyond_100_chars_is_not_used():
    text = ("alpha " * 20) + "end. tail"   # first full stop is past 100 chars
    q = quote_of(text)
    assert q.endswith("…")


def test_quote_short_text_without_punctuation_is_kept_whole():
    assert quote_of("just a short remark here") == "just a short remark here"


def test_label_and_apply_names_do_not_mutate_and_keep_mic():
    utts = [sys_u(0, 10, 1), mic_u(11, 5)]
    smap = assign_labels(utts, 5)
    labelled = label_utterances(utts, smap)
    assert utts[0].speaker == SPEAKER_OTHERS and utts[0].speaker_key is None
    assert labelled[0].speaker == "Speaker 1"
    assert labelled[1].speaker == SPEAKER_ME
    assert labelled[1].speaker_key is None

    named = apply_names(labelled, smap, {"S1": "Albert"})
    assert labelled[0].speaker == "Speaker 1"       # input untouched
    assert named[0].speaker == "Albert"
    assert named[1].speaker == SPEAKER_ME


def test_apply_names_leaves_unnamed_speakers():
    utts = [sys_u(0, 10, 1), sys_u(12, 10, 2)]
    smap = assign_labels(utts, 5)
    named = apply_names(label_utterances(utts, smap), smap, {"S2": "Bea"})
    assert [u.speaker for u in named] == ["Speaker 1", "Bea"]


def test_keyless_sys_stays_others():
    utts = [sys_u(0, 10, 1), sys_u(12, 3, None)]
    out = label_utterances(utts, assign_labels(utts, 5))
    assert out[1].speaker == SPEAKER_OTHERS and out[1].speaker_key is None


def test_map_fp_ignores_talk_and_quote_but_not_keys():
    a = assign_labels([sys_u(0, 10, 1, text="one two three four five")], 5)
    b = assign_labels([sys_u(0, 11, 1, text="other words entirely here")], 5)
    assert a.speakers[0].talk_s != b.speakers[0].talk_s
    assert map_fp(a) == map_fp(b)
    assert len(map_fp(a)) == 16
    c = assign_labels([sys_u(0, 10, 2)], 5)
    assert map_fp(c) != map_fp(a)


def test_names_fp_is_order_insensitive():
    assert names_fp({"S1": "A", "S2": "B"}) == names_fp({"S2": "B", "S1": "A"})
    assert names_fp({"S1": "A"}) != names_fp({"S1": "B"})
    assert len(names_fp({})) == 16


@pytest.mark.parametrize("raw,expected", [
    ("Albert", "Albert"),
    ("  Albert   Smith ", "Albert Smith"),
    ("x" * 40, "x" * 40),
    ("José", "José"),
    ("﻿Alex Test", "Alex Test"),   # BOM from piped PowerShell input
    ("Al​ex", "Alex"),             # zero-width space from pasted text
])
def test_clean_name_accepts(raw, expected):
    assert clean_name(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "   ", "x" * 41, "Al*bert", "[Albert]", "#1", "a`b", "Al\nbert",
    "Al\tbert", "Al\x00bert", "me", "ME", " Others ",
    "‎﻿",   # only invisible characters -> empty
    "﻿me",        # reserved name still caught
])
def test_clean_name_rejects(raw):
    assert clean_name(raw) is None


def test_parse_set_accepts_all_forms():
    smap = assign_labels([sys_u(0, 10, 1), sys_u(12, 10, 2)], 5)
    got = parse_set(["S1=Albert", "s2= Bea ", ], smap)
    assert got == {"S1": "Albert", "S2": "Bea"}
    assert parse_set(["1=Albert", "2=Albert"], smap) == \
        {"S1": "Albert", "S2": "Albert"}


def test_parse_set_errors():
    smap = assign_labels([sys_u(0, 10, 1)], 5)
    with pytest.raises(ValueError, match="LABEL=NAME"):
        parse_set(["S1"], smap)
    with pytest.raises(ValueError, match="Unknown speaker"):
        parse_set(["S9=Albert"], smap)
    with pytest.raises(ValueError, match="Invalid name"):
        parse_set(["S1=me"], smap)
    with pytest.raises(ValueError, match="Invalid name"):
        parse_set(["S1="], smap)


def smap_of(n, status="ok"):
    utts = [sys_u(i * 20, 10, i + 1) for i in range(n)]
    smap = assign_labels(utts, 5)
    smap.status = status
    return smap


def test_callout_branches():
    assert callout_text(SpeakerMap(status="off"), {}) is None
    assert callout_text(smap_of(0), {}) is None
    assert callout_text(smap_of(1), {}) == CALLOUT_ONE
    assert callout_text(smap_of(3), {}) == CALLOUT_MANY.format(n=3)
    assert "Speaker 1–3" in callout_text(smap_of(3), {})
    assert callout_text(smap_of(2), {"S1": "A", "S2": "B"}) is None
    assert callout_text(smap_of(3), {"S1": "A"}) == (
        "Speaker 2 and Speaker 3 are not named yet. "
        'Use "Name speakers" in the tray menu (or run `scribe name-speakers`).')
    assert callout_text(smap_of(2), {"S1": "A"}) == (
        "Speaker 2 is not named yet. "
        'Use "Name speakers" in the tray menu (or run `scribe name-speakers`).')
    assert callout_text(smap_of(4), {"S1": "A"}) == (
        "Speaker 2, Speaker 3 and Speaker 4 are not named yet. "
        'Use "Name speakers" in the tray menu (or run `scribe name-speakers`).')
    assert callout_text(smap_of(0, "failed"), {}) == CALLOUT_FAILED


def test_to_dict_from_dict_round_trip():
    utts = [sys_u(0, 10, 1), sys_u(12, 10, 2), sys_u(30, 1, 3)]
    smap = assign_labels(utts, 5)
    data = json.loads(json.dumps(smap.to_dict()))     # must be JSON-safe
    back = SpeakerMap.from_dict(data)
    assert back == smap
    assert data["speakers"][0]["first_heard"] == T0.isoformat()
    assert back.folded == 1


def test_real_diarized_reply_gives_two_speakers():
    data = json.loads((Path(__file__).parent / "fixtures"
                       / "speech_diarized_tts.json").read_text(encoding="utf-8"))
    w = Segment(index=1, stream="sys", path=Path("sys_win_0001.wav"),
                start_abs=T0, duration_s=600.0, peak_rms=2000,
                time_map=[(0.0, T0)])
    out = utterances_from_speech([w], {w.name: data})
    smap = assign_labels(out, 1)
    assert [s.label for s in smap.speakers] == ["S1", "S2"]
    first = min(out, key=lambda u: u.start)
    assert first.text.startswith("Good morning")
    assert smap.speakers[0].first_heard == first.start
    assert smap.key_to_label[f"w1:{first.raw_speaker}"] == "S1"
    assert smap.speakers[0].first_heard < smap.speakers[1].first_heard
