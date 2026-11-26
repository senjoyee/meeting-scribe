"""Tests for `scribe name-speakers` (scribe.naming).

No console, no sound, no network: the questions, the output, the player and
the note rebuild are all replaced by fakes. Sessions are tiny hand-made
folders in tmp_path, so the real raw folder is never touched.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scribe import naming
from scribe.pipeline import PipelineError, RebuildResult
from scribe.proclock import session_lock
from scribe.speakers import names_fp

SPEAKERS = {
    "S1": {"talk_s": 192.0, "first_heard": "2026-07-28T09:41:00",
           "quote": "Welcome everyone to the meeting.",
           "sample": "speakers/S1.wav"},
    "S2": {"talk_s": 40.0, "first_heard": "2026-07-28T09:45:00",
           "quote": "Thanks, glad to be here.",
           "sample": "speakers/S2.wav"},
}


def make_session(root: Path, name="2026-07-28T094000", **changes) -> Path:
    """A finished session with two speakers. `key=...` removes that key."""
    d = root / name
    (d / "speakers").mkdir(parents=True)
    for label in ("S1", "S2"):
        (d / "speakers" / f"{label}.wav").write_bytes(b"RIFF")
    manifest = {
        "session_id": name, "status": "done", "diarization_status": "ok",
        "speakers": json.loads(json.dumps(SPEAKERS)),
        "speaker_map": {"status": "ok", "speakers": [], "key_to_label": {},
                        "folded": 0},
        "note_speaker_names_fp": names_fp({}),
    }
    manifest.update(changes)
    manifest = {k: v for k, v in manifest.items() if v is not ...}
    (d / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    return d


def manifest_of(d: Path) -> dict:
    return json.loads((d / "session.json").read_text(encoding="utf-8"))


class Script:
    """A fake `input`: returns scripted answers and records the prompts."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        a = self.answers.pop(0)
        if a is KeyboardInterrupt:
            raise KeyboardInterrupt
        return a


class Out:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, text=""):
        self.lines.append(text)

    @property
    def text(self):
        return "\n".join(self.lines)


@pytest.fixture
def rebuild(monkeypatch):
    """Replace the real rebuild (summary + vault write) with a recorder."""
    calls = []
    state = {"result": None, "error": None}

    def fake(session_dir, cfg, manifest):
        calls.append(dict(manifest.get("speaker_names") or {}))
        if state["error"]:
            raise state["error"]
        # The real function records which names the note now shows.
        manifest["note_speaker_names_fp"] = names_fp(
            manifest.get("speaker_names") or {})
        return state["result"] or RebuildResult(Path("note.md"), True)

    monkeypatch.setattr(naming, "rebuild_note_locked", fake)
    fake.calls = calls
    fake.state = state
    return fake


def go(d, answers=(), **kw):
    ask, out, played = Script(answers), Out(), []
    kw.setdefault("player", played.append)
    kw.setdefault("stop", lambda: None)
    code = naming.run(d, None, ask=ask, out=out, **kw)
    return code, out, ask, played


# -- find_unnamed_sessions ---------------------------------------------------

def test_find_unnamed_filters_and_orders(tmp_path):
    make_session(tmp_path, "2026-07-01T100000")
    make_session(tmp_path, "2026-07-03T100000")
    make_session(tmp_path, "2026-07-02T100000",
                 speakers_named_at="2026-07-02T11:00:00")
    make_session(tmp_path, "2026-07-04T100000", diarization_status="off")
    make_session(tmp_path, "2026-07-05T100000", speakers={})
    make_session(tmp_path, "2026-07-06T100000", speakers=...)
    bad = tmp_path / "2026-07-07T100000"
    bad.mkdir()
    (bad / "session.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "stray.txt").write_text("x")

    found = [p.name for p in naming.find_unnamed_sessions(tmp_path)]
    assert found == ["2026-07-03T100000", "2026-07-01T100000"]


def test_find_unnamed_missing_root(tmp_path):
    assert naming.find_unnamed_sessions(tmp_path / "nope") == []


# -- refusals ------------------------------------------------------------------

def test_refuses_without_manifest(tmp_path):
    (tmp_path / "empty").mkdir()
    code, out, *_ = go(tmp_path / "empty")
    assert code == 1 and "session.json" in out.text


@pytest.mark.parametrize("changes,words", [
    ({"status": "recording"}, "still being recorded"),
    ({"status": "transcribing"}, "still being recorded"),
    ({"diarization_status": "off"}, "switched off"),
    ({"diarization_status": "failed"}, "did not return speaker labels"),
    ({"speakers": {}}, "No remote speakers"),
])
def test_refusals(tmp_path, changes, words):
    d = make_session(tmp_path, **changes)
    before = manifest_of(d)
    code, out, ask, _ = go(d)
    assert code == 1 and words in out.text
    assert ask.prompts == [] and manifest_of(d) == before


def test_partial_status_is_allowed(tmp_path, rebuild):
    d = make_session(tmp_path, status="partial")
    code, *_ = go(d, ["A", "-", "y"])
    assert code == 0


def test_busy_session(tmp_path, rebuild):
    d = make_session(tmp_path)
    with session_lock(d):
        code, out, ask, _ = go(d)
    assert code == 1 and "being processed right now" in out.text
    assert ask.prompts == []


# -- interactive flow ----------------------------------------------------------

def test_happy_path_replay_dash_and_name(tmp_path, rebuild):
    d = make_session(tmp_path)
    # S1: Enter (replay) then "Albert". S2: "-" keeps the default. Then save.
    code, out, ask, played = go(d, ["", "Albert", "-", ""])
    assert code == 0
    # clip played on arrival + once on Enter for S1, once on arrival for S2
    assert len(played) == 3
    assert "Speaker 1 - talked 3 min 12 s, first heard 09:41" in out.text
    assert "\"Welcome everyone to the meeting.\"" in out.text
    assert ('Name for Speaker 1 (Enter = play again, - = keep "Speaker 1"): '
            in ask.prompts)
    assert "Speaker 1 -> Albert" in out.text
    assert 'Speaker 2 -> (keeps "Speaker 2")' in out.text
    assert ask.prompts[-1] == "Save these names? [Y/n] "
    m = manifest_of(d)
    assert m["speaker_names"] == {"S1": "Albert"}
    assert m["speakers_named_at"]
    assert rebuild.calls == [{"S1": "Albert"}]
    assert "Note updated: note.md" in out.text


def test_invalid_name_is_explained_and_asked_again(tmp_path, rebuild):
    d = make_session(tmp_path)
    code, out, ask, _ = go(d, ["x" * 41, "Me", "bad*name", "Albert", "-", "y"])
    assert code == 0
    assert "too long" in out.text
    assert "Others" in out.text
    assert "not allowed" in out.text
    assert manifest_of(d)["speaker_names"] == {"S1": "Albert"}


def test_same_name_for_several_speakers(tmp_path, rebuild):
    d = make_session(tmp_path)
    go(d, ["Albert", "Albert", "y"])
    assert manifest_of(d)["speaker_names"] == {"S1": "Albert", "S2": "Albert"}


def test_enter_without_clip_says_so_then_keeps(tmp_path, rebuild):
    d = make_session(tmp_path)
    m = manifest_of(d)
    m["speakers"]["S1"]["sample"] = None
    (d / "session.json").write_text(json.dumps(m), encoding="utf-8")
    code, out, ask, played = go(d, ["", "", "-", "y"])
    assert code == 0
    assert out.text.count("No voice clip for this speaker.") == 1
    assert len(ask.prompts) == 4          # S1 twice, S2 once, confirm
    assert manifest_of(d)["speaker_names"] == {}


def test_no_play_never_plays(tmp_path, rebuild):
    d = make_session(tmp_path)
    code, out, ask, played = go(d, ["A", "B", "y"], play=False)
    assert code == 0 and played == []


def test_ctrl_c_saves_nothing(tmp_path, rebuild):
    d = make_session(tmp_path)
    before = manifest_of(d)
    code, out, *_ = go(d, ["Albert", KeyboardInterrupt])
    assert code == 130 and "Nothing saved." in out.text
    assert manifest_of(d) == before
    assert (d / "speakers" / "S1.wav").exists()
    assert rebuild.calls == []


def test_end_of_input_saves_nothing(tmp_path, rebuild):
    d = make_session(tmp_path)
    before = manifest_of(d)
    code, out, *_ = go(d, [])
    assert code == 130 and manifest_of(d) == before


def test_ctrl_c_at_confirm_saves_nothing(tmp_path, rebuild):
    d = make_session(tmp_path)
    before = manifest_of(d)
    code, *_ = go(d, ["A", "B", KeyboardInterrupt])
    assert code == 130 and manifest_of(d) == before


def test_answering_no_saves_nothing(tmp_path, rebuild):
    d = make_session(tmp_path)
    before = manifest_of(d)
    code, out, *_ = go(d, ["Albert", "Beth", "n"])
    assert code == 0 and "Nothing saved." in out.text
    assert manifest_of(d) == before
    assert (d / "speakers" / "S1.wav").exists()
    assert rebuild.calls == []


def test_save_writes_state_and_deletes_clips(tmp_path, rebuild):
    d = make_session(tmp_path, speaker_names_stale={"S1": "Old"},
                     speaker_names={"S2": "Beth"})
    code, out, *_ = go(d, ["Albert", "-", "y"])
    m = manifest_of(d)
    assert code == 0
    # "-" on S2 keeps the name it already had.
    assert m["speaker_names"] == {"S1": "Albert", "S2": "Beth"}
    assert m["speakers_named_at"]
    assert "speaker_names_stale" not in m
    assert all(s["sample"] is None for s in m["speakers"].values())
    assert not (d / "speakers").exists()


def test_save_with_all_kept_counts_as_named(tmp_path, rebuild):
    d = make_session(tmp_path)
    code, out, *_ = go(d, ["-", "-", "y"])
    m = manifest_of(d)
    assert code == 0
    assert m["speaker_names"] == {} and m["speakers_named_at"]
    assert not (d / "speakers").exists()
    # Names are the same as when the note was written, so no rebuild.
    assert rebuild.calls == []
    assert "Names unchanged; the note is already up to date." in out.text
    assert naming.find_unnamed_sessions(tmp_path) == []


def test_rebuild_only_when_fingerprint_differs(tmp_path, rebuild):
    d = make_session(tmp_path,
                     speaker_names={"S1": "Albert"},
                     note_speaker_names_fp=names_fp({"S1": "Albert"}))
    code, out, *_ = go(d, ["-", "-", "y"])
    assert code == 0 and rebuild.calls == []
    assert "Names unchanged" in out.text


def test_edited_note_message(tmp_path, rebuild):
    rebuild.state["result"] = RebuildResult(Path("note (2).md"), False)
    d = make_session(tmp_path)
    code, out, *_ = go(d, ["Albert", "-", "y"])
    assert code == 0
    assert "You had edited the note in Obsidian" in out.text
    assert "note (2).md" in out.text


@pytest.mark.parametrize("error", [PipelineError("no text"),
                                   RuntimeError("network down")])
def test_rebuild_failure_keeps_names_and_a_rerun_finishes(
        tmp_path, rebuild, error):
    d = make_set_session(tmp_path)
    rebuild.state["error"] = error
    code, out, *_ = go(d, ["Albert", "-", "y"])
    assert code == 1
    assert "Names saved, but the note could not be updated" in out.text
    assert str(error) in out.text
    assert "scribe name-speakers" in out.text
    m = manifest_of(d)
    assert m["speaker_names"] == {"S1": "Albert"} and m["speakers_named_at"]

    # Re-run with the same names: the note fingerprint still differs, so the
    # rebuild is tried again.
    rebuild.state["error"] = None
    code, out, *_ = go(d, set_items=["S1=Albert"])
    assert code == 0 and len(rebuild.calls) == 2


def test_stale_names_are_shown_as_a_hint(tmp_path, rebuild):
    d = make_session(tmp_path, speaker_names_stale={"S1": "Albert"})
    code, out, *_ = go(d, ["-", "-", "y"])
    assert "renumbered" in out.text and "Speaker 1 was \"Albert\"" in out.text
    assert manifest_of(d).get("speaker_names") == {}


# -- --set mode -------------------------------------------------------------------

def make_set_session(tmp_path, **kw):
    """Like make_session, but with a speaker_map that --set can check against."""
    d = make_session(tmp_path, **kw)
    m = manifest_of(d)
    m["speaker_map"] = {
        "status": "ok", "folded": 0, "key_to_label": {},
        "speakers": [
            {"label": lbl, "talk_s": 10, "keys": [f"w1:{i}"],
             "first_heard": "2026-07-28T09:41:00", "quote": "hello"}
            for i, lbl in enumerate(("S1", "S2"))],
    }
    (d / "session.json").write_text(json.dumps(m), encoding="utf-8")
    return d


@pytest.mark.parametrize("item", ["S1=Albert", "s1=Albert", "1=Albert"])
def test_set_forms(tmp_path, rebuild, item):
    d = make_set_session(tmp_path)
    code, out, ask, played = go(d, set_items=[item])
    assert code == 0
    assert ask.prompts == [] and played == []
    assert manifest_of(d)["speaker_names"] == {"S1": "Albert"}
    assert rebuild.calls == [{"S1": "Albert"}]
    assert not (d / "speakers").exists()


def test_set_merges_with_existing_names(tmp_path, rebuild):
    d = make_set_session(tmp_path, speaker_names={"S1": "Albert"})
    go(d, set_items=["S2=Beth"])
    assert manifest_of(d)["speaker_names"] == {"S1": "Albert", "S2": "Beth"}


@pytest.mark.parametrize("item", ["S9=Albert", "S1", "S1=Me", "S1=bad*"])
def test_bad_set_exits_two_and_changes_nothing(tmp_path, rebuild, item):
    d = make_set_session(tmp_path)
    before = manifest_of(d)
    code, out, *_ = go(d, set_items=[item])
    assert code == 2 and out.lines
    assert manifest_of(d) == before and rebuild.calls == []
    assert (d / "speakers" / "S1.wav").exists()


# -- player --------------------------------------------------------------------

def test_player_error_is_reported_once_and_not_fatal(tmp_path, rebuild):
    d = make_session(tmp_path)

    def broken(path):
        raise OSError("no sound device")

    code, out, *_ = go(d, ["", "Albert", "Beth", "y"], player=broken)
    assert code == 0
    assert out.text.count("Could not play the clip") == 1
    assert "no sound device" in out.text
    assert manifest_of(d)["speaker_names"] == {"S1": "Albert", "S2": "Beth"}


# -- housekeeping ----------------------------------------------------------------

def test_old_clips_are_swept_but_a_failure_is_not_fatal(
        tmp_path, rebuild, monkeypatch):
    d = make_session(tmp_path)
    called = []
    monkeypatch.setattr(naming, "sweep_old_clips",
                        lambda root: called.append(root))
    go(d, ["-", "-", "y"])
    assert called == [tmp_path]

    def boom(root):
        raise RuntimeError("disk")

    monkeypatch.setattr(naming, "sweep_old_clips", boom)
    d2 = make_session(tmp_path, "2026-07-29T094000")
    code, *_ = go(d2, ["-", "-", "y"])
    assert code == 0


# -- stopping playback --------------------------------------------------------

def _recording_stop(monkeypatch, events):
    real = naming.delete_clips
    monkeypatch.setattr(naming, "delete_clips",
                        lambda d: (events.append("delete"), real(d))[1])
    return lambda: events.append("stop")


def test_playback_is_stopped_before_clips_are_deleted(
        tmp_path, rebuild, monkeypatch):
    d = make_session(tmp_path)
    events = []
    code, *_ = go(d, ["A", "B", "y"], stop=_recording_stop(monkeypatch, events))
    assert code == 0
    assert events == ["stop", "delete"]


def test_playback_is_stopped_on_ctrl_c_and_no(tmp_path, rebuild):
    for answers, code_expected in ((["A", KeyboardInterrupt], 130),
                                   (["A", "B", "n"], 0)):
        d = make_session(tmp_path, f"2026-08-0{code_expected % 7 + 1}T100000")
        events = []
        code, *_ = go(d, answers, stop=lambda: events.append("stop"))
        assert code == code_expected and events == ["stop"]


def test_error_while_stopping_is_ignored(tmp_path, rebuild):
    d = make_session(tmp_path)

    def broken():
        raise OSError("nope")

    code, *_ = go(d, ["A", "B", "y"], stop=broken)
    assert code == 0 and manifest_of(d)["speaker_names"] == {"S1": "A", "S2": "B"}


# -- UI-free helpers shared with the future window -----------------------------

def test_check_nameable_returns_each_refusal_and_none():
    ok = {"status": "done", "diarization_status": "ok", "speakers": SPEAKERS}
    assert naming.check_nameable(ok) is None
    assert naming.check_nameable({**ok, "status": "partial"}) is None
    assert "still being recorded" in naming.check_nameable(
        {**ok, "status": "recording"})
    assert "switched off" in naming.check_nameable(
        {**ok, "diarization_status": "off"})
    assert "did not return speaker labels" in naming.check_nameable(
        {**ok, "diarization_status": "failed"})
    assert "No remote speakers" in naming.check_nameable({**ok, "speakers": {}})
    assert "No remote speakers" in naming.check_nameable(
        {k: v for k, v in ok.items() if k != "speakers"})


def test_speaker_rows_order_clip_and_current(tmp_path):
    d = make_session(tmp_path)
    m = manifest_of(d)
    # S10 and S2 added: S2 must sort before S10. S10 lists a clip that is
    # missing on disk, so its clip must be None.
    m["speakers"]["S10"] = {"talk_s": 5, "first_heard": None,
                            "quote": "", "sample": "speakers/S10.wav"}
    m["speakers"]["S3"] = "not a dict"
    m["speaker_names"] = {"S1": "Albert"}
    rows = naming.speaker_rows(d, m)
    assert [r.label for r in rows] == ["S1", "S2", "S3", "S10"]
    s1, s2, s3, s10 = rows
    assert s1.shown == "Speaker 1"
    assert s1.details == "talked 3 min 12 s, first heard 09:41"
    assert s1.quote == "Welcome everyone to the meeting."
    assert s1.clip == d / "speakers" / "S1.wav"
    assert s1.current == "Albert" and s2.current is None
    assert s10.clip is None and s10.quote == ""
    assert s10.details == "talked 5 s, first heard ?"
    assert s3.clip is None and s3.details == "talked 0 s, first heard ?"


def test_stale_hints_have_no_indent():
    assert naming.stale_hints({}) == []
    assert naming.stale_hints({"speaker_names_stale": {"S2": "B", "S1": "A"}}) \
        == ['Speaker 1 was "A"', 'Speaker 2 was "B"']


def test_validate_name_ok_and_error():
    assert naming.validate_name("  Albert ") == ("Albert", None)
    name, error = naming.validate_name("bad*name")
    assert name is None and "not allowed" in error
    name, error = naming.validate_name("Me")
    assert name is None and "Others" in error
    assert naming.validate_name("")[1] == "That name is empty."


def test_save_names_returns_outcome(tmp_path, rebuild):
    d = make_session(tmp_path)
    out = Out()
    outcome = naming.save_names(d, None, manifest_of(d), {"S1": "Albert"}, out)
    assert isinstance(outcome, naming.SaveOutcome)
    assert outcome.code == 0 and outcome.rebuilt is True
    assert outcome.note_path == Path("note.md")
    assert outcome.replaced_in_place is True

    # Edited note: saved under a new name.
    rebuild.state["result"] = RebuildResult(Path("note (2).md"), False)
    d2 = make_session(tmp_path, "2026-07-29T094000")
    outcome = naming.save_names(d2, None, manifest_of(d2), {"S1": "A"}, Out())
    assert outcome.replaced_in_place is False and outcome.rebuilt is True

    # Nothing changed: no rebuild.
    d3 = make_session(tmp_path, "2026-07-30T094000")
    outcome = naming.save_names(d3, None, manifest_of(d3), {}, Out())
    assert outcome.code == 0 and outcome.rebuilt is False
    assert outcome.note_path is None and outcome.replaced_in_place is None

    # Rebuild failure: exit code 1, names still saved.
    rebuild.state["error"] = RuntimeError("down")
    d4 = make_session(tmp_path, "2026-07-31T094000")
    outcome = naming.save_names(d4, None, manifest_of(d4), {"S1": "A"}, Out())
    assert outcome.code == 1 and outcome.rebuilt is False


def test_save_names_calls_stop_before_deleting_clips(
        tmp_path, rebuild, monkeypatch):
    d = make_session(tmp_path)
    events = []
    stop = _recording_stop(monkeypatch, events)
    naming.save_names(d, None, manifest_of(d), {"S1": "A"}, Out(), stop=stop)
    assert events == ["stop", "delete"]


def test_save_names_ignores_an_error_while_stopping(tmp_path, rebuild):
    d = make_session(tmp_path)

    def broken():
        raise OSError("nope")

    outcome = naming.save_names(d, None, manifest_of(d), {"S1": "A"}, Out(),
                                stop=broken)
    assert outcome.code == 0 and not (d / "speakers").exists()


# -- unfinished rebuilds stay listed ---------------------------------------------

def test_named_and_rebuilt_meeting_is_not_listed(tmp_path):
    make_session(tmp_path, speakers_named_at="2026-07-28T11:00:00",
                 speaker_names={"S1": "Albert"},
                 note_speaker_names_fp=names_fp({"S1": "Albert"}))
    assert naming.find_unnamed_sessions(tmp_path) == []


def test_named_but_not_rebuilt_meeting_is_listed(tmp_path):
    older = make_session(tmp_path, "2026-07-01T100000",
                         speakers_named_at="2026-07-01T11:00:00",
                         speaker_names={"S1": "Albert"})   # note fp = no names
    newer = make_session(tmp_path, "2026-07-02T100000")     # never named
    assert naming.find_unnamed_sessions(tmp_path) == [newer, older]
    assert naming.needs_rebuild(manifest_of(older)) is True
    assert naming.needs_rebuild(manifest_of(newer)) is False


def test_rebuild_failure_message_mentions_the_tray_menu(tmp_path, rebuild):
    rebuild.state["error"] = RuntimeError("down")
    d = make_session(tmp_path)
    code, out, *_ = go(d, ["Albert", "-", "y"])
    assert code == 1 and 'use "Name speakers" in the tray menu.' in out.text
    # ...and the meeting is still on the waiting list.
    assert naming.find_unnamed_sessions(tmp_path) == [d]


def test_saving_unchanged_names_rebuilds_an_out_of_date_note(tmp_path, rebuild):
    d = make_session(tmp_path, speakers_named_at="2026-07-28T11:00:00",
                     speaker_names={"S1": "Albert"})   # note fp = no names
    code, out, *_ = go(d, ["-", "-", "y"])
    assert code == 0
    assert rebuild.calls == [{"S1": "Albert"}]


# -- hidden characters in typed answers ------------------------------------------

def test_bom_before_dash_still_keeps_the_current_name(tmp_path, rebuild):
    d = make_session(tmp_path, speaker_names={"S1": "Beth"})
    code, *_ = go(d, ["\ufeff-", "-", "y"])
    assert code == 0
    assert manifest_of(d)["speaker_names"] == {"S1": "Beth"}


def test_bom_before_n_at_the_save_prompt_saves_nothing(tmp_path, rebuild):
    d = make_session(tmp_path)
    before = manifest_of(d)
    code, out, *_ = go(d, ["A", "B", "\ufeffn"])
    assert code == 0 and "Nothing saved." in out.text
    assert manifest_of(d) == before and rebuild.calls == []


# -- unnamed_speaker_count -------------------------------------------------------

def test_unnamed_speaker_count(tmp_path):
    d = make_session(tmp_path)
    assert naming.unnamed_speaker_count(d) == 2
    d2 = make_session(tmp_path, "2026-07-29T094000",
                      speaker_names={"S1": "Albert"})
    assert naming.unnamed_speaker_count(d2) == 1


def test_unnamed_speaker_count_is_zero_when_not_waiting(tmp_path):
    assert naming.unnamed_speaker_count(tmp_path / "missing") == 0
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "session.json").write_text("{not json", encoding="utf-8")
    assert naming.unnamed_speaker_count(bad) == 0
    off = make_session(tmp_path, "a", diarization_status="off")
    assert naming.unnamed_speaker_count(off) == 0
    done = make_session(tmp_path, "b", speakers_named_at="2026-07-28T11:00:00",
                        speaker_names={"S1": "A"},
                        note_speaker_names_fp=names_fp({"S1": "A"}))
    assert naming.unnamed_speaker_count(done) == 0
