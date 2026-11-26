"""Tests for the headless logic behind the naming window (scribe.naming_window).

No screen, no sound, no network. Sessions are tiny folders in tmp_path.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from scribe import naming
from scribe.naming import SaveOutcome
from scribe.naming_window import NamingForm


def make_form(tmp_path: Path, clips=("S1",), **kw) -> NamingForm:
    d = tmp_path / "2026-07-28T094000"
    (d / "speakers").mkdir(parents=True)
    speakers = {}
    for label in ("S1", "S2"):
        has = label in clips
        if has:
            (d / "speakers" / f"{label}.wav").write_bytes(b"RIFF")
        speakers[label] = {"talk_s": 30.0, "first_heard": "2026-07-28T09:41:00",
                           "quote": "hello",
                           "sample": f"speakers/{label}.wav" if has else None}
    manifest = {"status": "done", "diarization_status": "ok",
                "speakers": speakers,
                "speaker_names_stale": {"S1": "Old"}}
    (d / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    return NamingForm(d, None, manifest, **kw)


def test_module_does_not_import_tkinter():
    # A fresh interpreter, so other tests cannot have imported tkinter first.
    code = ("import sys, scribe.naming_window; "
            "sys.exit(1 if 'tkinter' in sys.modules else 0)")
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_rows_and_hints(tmp_path):
    form = make_form(tmp_path)
    assert [r.label for r in form.rows] == ["S1", "S2"]
    assert form.hints == ['Speaker 1 was "Old"']
    assert form.busy is False and form.outcome is None and form.can_close()


# -- validate ------------------------------------------------------------------

def test_validate_valid_names_and_shared_name(tmp_path):
    form = make_form(tmp_path)
    names, errors = form.validate({"S1": " Albert ", "S2": "Albert"})
    assert names == {"S1": "Albert", "S2": "Albert"} and errors == {}


def test_validate_errors_are_keyed_by_label(tmp_path):
    form = make_form(tmp_path)
    names, errors = form.validate({"S1": "bad*name", "S2": "Beth"})
    assert names == {"S2": "Beth"}
    assert list(errors) == ["S1"] and "not allowed" in errors["S1"]


def test_validate_blanks_are_dropped_and_unknown_labels_ignored(tmp_path):
    form = make_form(tmp_path)
    names, errors = form.validate({"S1": "   ", "S2": "", "S9": "Zed"})
    assert names == {} and errors == {}


def test_validate_bom_only_counts_as_blank(tmp_path):
    form = make_form(tmp_path)
    names, errors = form.validate({"S1": "﻿", "S2": "​ "})
    assert names == {} and errors == {}


# -- play ----------------------------------------------------------------------

def test_play_without_clip_gives_a_message(tmp_path):
    played = []
    form = make_form(tmp_path, player=played.append)
    form.play("S2")
    assert played == []
    assert form.drain() == [("msg", "No voice clip for this speaker.")]


def test_play_success_calls_player_with_the_clip(tmp_path):
    played = []
    form = make_form(tmp_path, player=played.append)
    form.play("S1")
    form.play("S9")   # unknown label: ignored
    assert played == [form.rows[0].clip] and form.drain() == []


def test_failing_player_is_reported_once(tmp_path):
    def broken(path):
        raise OSError("no sound device")

    form = make_form(tmp_path, player=broken)
    form.play("S1")
    form.play("S1")
    events = form.drain()
    assert len(events) == 1 and events[0][0] == "msg"
    assert "Could not play the clip (no sound device)" in events[0][1]


# -- saving --------------------------------------------------------------------

def test_start_save_emits_msg_then_done(tmp_path):
    seen = {}

    def fake_save(session_dir, cfg, manifest, names, out, stop=None):
        seen.update(names=names, stop=stop)
        out("Saving...")
        return SaveOutcome(0, Path("note.md"), True, True)

    stopper = lambda: None  # noqa: E731
    form = make_form(tmp_path, save=fake_save, stop=stopper)
    assert form.start_save({"S1": "Albert"}) is True
    form._thread.join()
    events = form.drain()
    assert [e[0] for e in events] == ["msg", "done"]
    assert events[0][1] == "Saving..."
    assert events[1][1] is form.outcome and form.outcome.rebuilt is True
    assert form.busy is False and form.can_close()
    assert seen == {"names": {"S1": "Albert"}, "stop": stopper}


def test_save_error_becomes_an_error_event(tmp_path):
    def boom(*a, **k):
        raise RuntimeError("disk full")

    form = make_form(tmp_path, save=boom)
    form.start_save({})
    form._thread.join()
    assert form.drain() == [("error", "disk full")]
    assert form.busy is False and form.outcome is None


def test_busy_is_false_by_the_time_done_is_queued(tmp_path):
    form = make_form(tmp_path, save=lambda *a, **k: SaveOutcome(0))
    form.start_save({})
    form._thread.join()
    kind, _ = form.events.get_nowait()
    assert kind == "done" and form.busy is False


def test_second_start_save_while_busy_is_refused(tmp_path):
    release = threading.Event()
    started = threading.Event()
    calls = []

    def slow_save(session_dir, cfg, manifest, names, out, stop=None):
        calls.append(names)
        started.set()
        release.wait(timeout=10)
        return SaveOutcome(0)

    form = make_form(tmp_path, save=slow_save)
    assert form.start_save({"S1": "A"}) is True
    started.wait(timeout=10)
    assert form.busy is True and form.can_close() is False
    assert form.start_save({"S1": "B"}) is False
    release.set()
    form._thread.join()
    assert calls == [{"S1": "A"}] and form.can_close()


def test_default_save_goes_through_naming_save_names(tmp_path, monkeypatch):
    calls = []

    def fake(session_dir, cfg, manifest, names, out, stop=None):
        calls.append((names, stop is not None))
        return SaveOutcome(0)

    monkeypatch.setattr(naming, "save_names", fake)
    form = make_form(tmp_path)   # no save= given: must use the module name
    form.start_save({"S2": "Beth"})
    form._thread.join()
    assert calls == [({"S2": "Beth"}, True)]
    assert form.drain()[-1][0] == "done"


# -- the tkinter view (smoke test) ---------------------------------------------

def test_view_shows_an_error_and_does_not_save_an_invalid_name(tmp_path):
    import tkinter as tk

    from scribe.naming_window import build_view

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display available for tkinter")
    try:
        saves = []
        form = make_form(tmp_path,
                         save=lambda *a, **k: saves.append(a) or SaveOutcome(0))
        view = build_view(root, form, waiting_more=2)
        root.update()
        # S1 has a clip, S2 does not.
        assert str(view.play_buttons["S1"].cget("text")) == "Play"
        assert str(view.play_buttons["S2"].cget("text")) == "No clip"
        assert "disabled" in str(view.play_buttons["S2"].cget("state"))

        view.vars["S1"].set("bad*name")
        assert view.on_save() is False
        root.update()
        assert view.error_labels["S1"].cget("text")
        assert view.error_labels["S2"].cget("text") == ""
        assert saves == [] and form.busy is False
    finally:
        root.destroy()
