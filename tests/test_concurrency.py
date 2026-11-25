"""Tests that one session is never processed twice at the same time.

Covers the per-session lock, orphan/latest-session selection, and the tray's
guards (in-flight folders, double Stop). Everything is stubbed: no network,
no real audio device, and LOCALAPPDATA is redirected by the `env` fixture.
"""

from __future__ import annotations

import json
import msvcrt
import os
import threading

import pytest

from scribe import pipeline
from scribe.orphans import find_orphans
from scribe.pipeline import (
    PipelineError,
    find_latest_session,
    process_session,
    session_looks_active,
)
from scribe.proclock import LOCK_NAME, is_locked, session_lock
from scribe.tray import TrayApp

# Reuse the helpers and the stubbed-Azure fixture from the pipeline tests.
from test_orphans import make_session as make_orphan
from test_pipeline import env, make_cfg, make_session, status_of  # noqa: F401


# -- the lock ----------------------------------------------------------------

def test_second_call_is_refused_while_first_is_running(tmp_path, env, monkeypatch):
    session = make_session(tmp_path)
    cfg = make_cfg(tmp_path)
    started, release = threading.Event(), threading.Event()
    real = pipeline.transcribe_all

    def blocking(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(pipeline, "transcribe_all", blocking)
    errors = []

    def first():
        try:
            process_session(session, cfg)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=first)
    t.start()
    try:
        assert started.wait(10)
        assert is_locked(session)
        with pytest.raises(PipelineError, match="already being processed"):
            process_session(session, cfg)
    finally:
        release.set()
        t.join(10)
    assert not errors
    assert status_of(session) == "done"
    assert not is_locked(session)


def test_lock_is_released_after_failure(tmp_path, env):
    session = make_session(tmp_path)
    (session / "session.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(Exception):
        process_session(session, make_cfg(tmp_path))
    assert not is_locked(session)


def test_works_again_after_release(tmp_path, env):
    session = make_session(tmp_path)
    with session_lock(session):
        assert is_locked(session)
        with pytest.raises(PipelineError, match="already being processed"):
            process_session(session, make_cfg(tmp_path))
    assert not is_locked(session)
    assert process_session(session, make_cfg(tmp_path)).complete


def test_lock_held_by_another_program_is_detected(tmp_path, env):
    """Simulate a different process: hold the OS file lock directly, without
    the in-process set, which is what a second program would look like."""
    session = make_session(tmp_path)
    fd = os.open(session / LOCK_NAME, os.O_RDWR | os.O_CREAT)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        assert is_locked(session)
        with pytest.raises(PipelineError, match="already being processed"):
            process_session(session, make_cfg(tmp_path))
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)
    assert not is_locked(session)


# -- orphans / latest session ------------------------------------------------

def test_find_orphans_excludes_locked_session(tmp_path):
    locked = make_orphan(tmp_path, "20260101_a", "transcribing", age_minutes=30)
    make_orphan(tmp_path, "20260101_b", "recorded", age_minutes=30)
    with session_lock(locked):
        assert [o.session_id for o in find_orphans(tmp_path)] == ["20260101_b"]
        both = find_orphans(tmp_path, include_locked=True)
        assert {o.session_id: o.processing for o in both} == {
            "20260101_a": True, "20260101_b": False}
        assert "processing now" in both[1].label
    assert len(find_orphans(tmp_path)) == 2


def test_find_latest_session_picks_newest_unfinished_stale(tmp_path):
    make_orphan(tmp_path, "20260105_done", "done", age_minutes=30)       # finished
    make_orphan(tmp_path, "20260104_live", "recording")                  # active
    make_orphan(tmp_path, "20260103_new", "recorded", age_minutes=30)    # wanted
    make_orphan(tmp_path, "20260102_old", "recorded", age_minutes=60)
    assert find_latest_session(tmp_path).name == "20260103_new"


def test_find_latest_session_skips_locked(tmp_path):
    newest = make_orphan(tmp_path, "20260103_new", "recorded", age_minutes=30)
    make_orphan(tmp_path, "20260102_old", "recorded", age_minutes=60)
    with session_lock(newest):
        assert find_latest_session(tmp_path).name == "20260102_old"


def test_find_latest_session_none_when_nothing_qualifies(tmp_path):
    make_orphan(tmp_path, "20260105_done", "done", age_minutes=30)
    make_orphan(tmp_path, "20260104_live", "recording")
    assert find_latest_session(tmp_path) is None
    assert find_latest_session(tmp_path / "missing") is None


def test_session_looks_active(tmp_path):
    assert session_looks_active(make_orphan(tmp_path, "live", "recording"))
    assert not session_looks_active(
        make_orphan(tmp_path, "stale", "recording", age_minutes=30))
    assert not session_looks_active(
        make_orphan(tmp_path, "done", "done", age_minutes=0))


def test_cli_process_without_folder_reports_nothing_to_do(tmp_path, monkeypatch, capsys):
    from scribe import __main__ as cli

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    raw = tmp_path / "MeetingScribe" / "raw"
    raw.mkdir(parents=True)
    make_orphan(raw, "20260105_done", "done", age_minutes=30)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "azure_openai: {endpoint: 'https://x.openai.azure.com', "
        "chat_deployment: chat}\noutput: {folder: '%s'}\n"
        % str(tmp_path / "vault").replace("\\", "/"),
        encoding="utf-8",
    )
    assert cli.main(["--config", str(cfg), "process"]) == 1
    assert "No unprocessed recordings" in capsys.readouterr().out


# -- unique temp files --------------------------------------------------------

def test_temp_suffix_includes_pid_and_thread():
    suffix = pipeline._tmp_suffix(".md")
    assert str(os.getpid()) in suffix and str(threading.get_ident()) in suffix
    other = []
    t = threading.Thread(target=lambda: other.append(pipeline._tmp_suffix(".md")))
    t.start()
    t.join()
    assert other[0] != suffix


# -- tray ---------------------------------------------------------------------

class _Result:
    complete = True
    note_path = type("P", (), {"name": "note.md"})()


def make_tray():
    """A TrayApp without pystray: only the fields the guards use."""
    app = TrayApp.__new__(TrayApp)
    app._jobs = 0
    app._in_flight = set()
    app._stopping = False
    app._error = False
    app._lock = threading.Lock()
    app.recording = None
    app.cfg = None
    app.toasts = []
    app._notify = lambda msg, title="x": app.toasts.append(msg)
    app._refresh = lambda: None
    return app


def test_tray_process_same_folder_twice_runs_once(tmp_path, monkeypatch):
    app = make_tray()
    started, release = threading.Event(), threading.Event()
    calls = []

    def fake_process(folder, cfg):
        calls.append(folder)
        started.set()
        assert release.wait(10)
        return _Result()

    monkeypatch.setattr("scribe.tray.process_session", fake_process)
    t = threading.Thread(target=app._process, args=(tmp_path,))
    t.start()
    try:
        assert started.wait(10)
        app._process(tmp_path)  # second request while the first is running
    finally:
        release.set()
        t.join(10)
    assert len(calls) == 1
    assert "Already processing that recording." in app.toasts
    assert app._in_flight == set() and app._jobs == 0


def test_tray_process_last_skips_in_flight_folder(tmp_path, monkeypatch):
    app = make_tray()
    busy = make_orphan(tmp_path, "20260102_busy", "transcribing", age_minutes=30)
    other = make_orphan(tmp_path, "20260101_other", "recorded", age_minutes=30)
    app._in_flight.add(busy.resolve())
    monkeypatch.setattr("scribe.tray.raw_dir", lambda: tmp_path)
    started = []
    monkeypatch.setattr(app, "_process", lambda folder: started.append(folder),
                        raising=False)
    # Run the thread target inline so the test can assert on it.
    monkeypatch.setattr(
        "scribe.tray.threading.Thread",
        lambda target, args=(), daemon=None: type(
            "T", (), {"start": lambda self: target(*args)})(),
    )
    app._on_process_last()
    assert started == [other]


def test_toggle_during_stop_is_ignored(monkeypatch):
    app = make_tray()
    stop_entered, finish_stop = threading.Event(), threading.Event()
    stops, starts = [], []

    class FakeRecording:
        is_recording = True

        def stop(self):
            stops.append(1)
            stop_entered.set()
            assert finish_stop.wait(10)
            return None  # nothing to process

    app.recording = FakeRecording()
    app._is_recording = lambda: app.recording is not None and app.recording.is_recording
    app._start = lambda: starts.append(1)

    app._on_toggle()                       # first press: starts the stop thread
    assert stop_entered.wait(10)
    app._on_toggle()                       # second press during the stop window
    app._on_toggle()
    assert stops == [1] and starts == []
    assert app._stopping

    finish_stop.set()
    for _ in range(100):                   # wait for the stop thread to finish
        if not app._stopping:
            break
        threading.Event().wait(0.05)
    assert not app._stopping
    assert stops == [1]
