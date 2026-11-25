"""Tray watchdog tests (no pystray icon, no audio devices).

The watchdog exists because the recording supervisor can end by itself (disk
nearly full, both devices gone) and the tray only redraws on user actions.
"""

from __future__ import annotations

import threading
from pathlib import Path

from scribe import recorder
from scribe.tray import TrayApp


class FakeRecording:
    """Stands in for RecordingSession."""

    def __init__(self, folder=Path("session-1")):
        self.folder = folder
        self.has_started = True
        self.is_recording = True
        self.stop_reason = recorder.STOP_USER
        self.dead: list[str] = []
        self.stop_calls = 0

    def dead_streams(self):
        return list(self.dead)

    def stop(self):
        self.stop_calls += 1
        self.is_recording = False
        return self.folder


class FakeIcon:
    def __init__(self):
        self.toasts = []

    def notify(self, message, title):
        self.toasts.append(message)

    def update_menu(self):
        pass

    def stop(self):
        pass


def make_app():
    """A TrayApp without pystray: skip __init__, set only what is used."""
    app = TrayApp.__new__(TrayApp)
    app.recording = None
    app.state = None
    app._jobs = 0
    app._in_flight = set()
    app._stopping = False
    app._error = False
    app._lock = threading.Lock()
    app._watchdog_stop = threading.Event()
    app._warned_streams = set()
    app._icon = FakeIcon()
    app.processed = []
    app.processed_event = threading.Event()

    def fake_process(folder):
        app.processed.append(folder)
        app.processed_event.set()

    app._process = fake_process
    app._start_calls = 0

    def fake_start():
        app._start_calls += 1

    app._start = fake_start
    return app


def test_self_stopped_recording_is_collected_and_processed_once():
    app = make_app()
    rec = FakeRecording()
    app.recording = rec
    rec.is_recording = False
    rec.stop_reason = recorder.STOP_LOW_DISK

    app._watchdog_tick()
    assert app.processed_event.wait(2)
    assert app.recording is None
    assert app.processed == [rec.folder]
    assert any("low disk space" in t for t in app._icon.toasts)

    app._watchdog_tick()  # nothing left to collect
    assert app.processed == [rec.folder]
    assert rec.stop_calls == 1


def test_toggle_after_self_stop_starts_a_new_recording():
    app = make_app()
    rec = FakeRecording()
    app.recording = rec
    rec.is_recording = False
    app._watchdog_tick()
    app.processed_event.wait(2)

    app._on_toggle()
    assert app._start_calls == 1  # started, did not "stop"


def test_toggle_before_watchdog_notices_collects_old_session_first():
    """A Stop press in the up-to-3s gap must not orphan the dead session."""
    app = make_app()
    rec = FakeRecording()
    app.recording = rec
    rec.is_recording = False

    app._on_toggle()
    assert app.processed_event.wait(2)
    assert app.processed == [rec.folder]
    assert app._start_calls == 0


def test_one_dead_stream_warns_once_and_recording_continues():
    app = make_app()
    rec = FakeRecording()
    app.recording = rec
    rec.dead = ["sys"]

    app._watchdog_tick()
    app._watchdog_tick()
    warnings = [t for t in app._icon.toasts if "system audio" in t]
    assert len(warnings) == 1
    assert "microphone" in warnings[0]
    assert app.recording is rec
    assert app.processed == []


def test_healthy_recording_only_refreshes():
    app = make_app()
    app.recording = FakeRecording()
    refreshed = []
    app._refresh = lambda: refreshed.append(1)

    app._watchdog_tick()
    assert refreshed == [1]
    assert app._icon.toasts == []
    assert app.processed == []
    assert app.recording is not None


def test_tick_does_nothing_while_stopping():
    app = make_app()
    rec = FakeRecording()
    rec.is_recording = False
    rec.dead = ["mic"]
    app.recording = rec
    app._stopping = True
    app._refresh = lambda: None

    app._watchdog_tick()
    assert app.recording is rec
    assert rec.stop_calls == 0
    assert app._icon.toasts == []
    assert app.processed == []


def test_session_that_never_started_is_ignored():
    app = make_app()
    rec = FakeRecording()
    rec.has_started = False
    rec.is_recording = False
    app.recording = rec
    app._refresh = lambda: None

    app._watchdog_tick()
    assert app.processed == []
    assert app._icon.toasts == []


# -- RecordingSession.stop_reason ------------------------------------------


class _DeadRecorder:
    stream_name = "sys"

    def is_alive(self):
        return False


class _CapCfg:
    min_free_disk_gb_warn = 5
    min_free_disk_gb_stop = 1


class _Cfg:
    capture = _CapCfg()


def test_watch_reports_devices_lost(monkeypatch):
    monkeypatch.setattr(recorder, "_POLL_S", 0.01)
    reason = recorder._watch([_DeadRecorder()], threading.Event(), _Cfg())
    assert reason == recorder.STOP_DEVICES_LOST


def test_watch_reports_low_disk(monkeypatch):
    class _Alive(_DeadRecorder):
        def is_alive(self):
            return True

    monkeypatch.setattr(recorder, "_POLL_S", 0.01)
    # Make the disk check run on every poll instead of every 10 minutes.
    monkeypatch.setattr(recorder, "DISK_CHECK_INTERVAL_S", 0.01)
    monkeypatch.setattr(recorder, "check_disk",
                        lambda *a: (recorder.DiskState.STOP, 0.5))
    stop = threading.Event()
    assert recorder._watch([_Alive()], stop, _Cfg()) == recorder.STOP_LOW_DISK
    assert stop.is_set()


def test_watch_reports_user_stop(monkeypatch):
    stop = threading.Event()
    stop.set()
    assert recorder._watch([_DeadRecorder()], stop, _Cfg()) == recorder.STOP_USER


def test_dead_streams_ignored_once_stopping():
    rs = recorder.RecordingSession.__new__(recorder.RecordingSession)
    rs._stop_event = threading.Event()
    rs._recorders = [_DeadRecorder()]
    assert rs.dead_streams() == ["sys"]
    rs._stop_event.set()
    assert rs.dead_streams() == []


def test_quit_collects_a_recording_that_ended_by_itself():
    app = make_app()
    app._hotkey = None
    app._refresh = lambda: None
    rec = FakeRecording()
    rec.is_recording = False
    app.recording = rec

    app._on_quit()

    assert app.processed_event.wait(2)
    assert app.processed == [rec.folder]
    assert rec.stop_calls == 1


def test_quit_stops_a_live_recording_once():
    app = make_app()
    app._hotkey = None
    app._refresh = lambda: None
    rec = FakeRecording()
    app.recording = rec

    app._on_quit()

    assert app.processed == [rec.folder]
    assert rec.stop_calls == 1


def test_quit_during_a_user_stop_does_not_stop_again():
    app = make_app()
    app._hotkey = None
    app._refresh = lambda: None
    rec = FakeRecording()
    app.recording = rec
    app._stopping = True  # a user Stop is already in flight

    app._on_quit()

    assert rec.stop_calls == 0
    assert app.processed == []
