"""Tests for the tray's "Name speakers" menu item and its toast wording.

No pystray icon is built (same approach as test_tray_state.py): a small fake
borrows the real TrayApp methods, and Popen is replaced so no window opens.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from scribe import tray
from scribe.tray import TrayApp, naming_command, ready_toast_text


class FakeApp:
    def __init__(self, cfg=None):
        self.cfg = cfg or SimpleNamespace(source_path=None)
        self._naming_proc = None
        self.toasts: list[str] = []

    def _notify(self, message, title=None):
        self.toasts.append(message)

    _on_name_speakers = TrayApp._on_name_speakers
    _watch_naming = TrayApp._watch_naming


class FakeProc:
    def __init__(self, running=True, code=0):
        self.running, self.code = running, code

    def poll(self):
        return None if self.running else self.code

    def wait(self):
        return self.code


# -- naming_command --------------------------------------------------------------

def test_command_with_config_and_without_folder():
    cfg = SimpleNamespace(source_path=Path("C:/cfg/config.yaml"))
    cmd = naming_command(cfg)
    assert cmd[1:] == ["-m", "scribe", "--config", str(Path("C:/cfg/config.yaml")),
                       "name-speakers", "--window"]


def test_command_without_config_and_with_folder():
    cmd = naming_command(SimpleNamespace(source_path=None), Path("C:/raw/x"))
    assert cmd[1:] == ["-m", "scribe", "name-speakers", "--window",
                       str(Path("C:/raw/x"))]


def test_command_prefers_pythonw_when_it_exists(tmp_path, monkeypatch):
    (tmp_path / "python.exe").write_bytes(b"")
    (tmp_path / "pythonw.exe").write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    cmd = naming_command(SimpleNamespace(source_path=None))
    assert cmd[0] == str(tmp_path / "pythonw.exe")


def test_command_falls_back_to_python_without_pythonw(tmp_path, monkeypatch):
    (tmp_path / "python.exe").write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    cmd = naming_command(SimpleNamespace(source_path=None))
    assert cmd[0] == str(tmp_path / "python.exe")


# -- the menu handler -------------------------------------------------------------

def test_handler_says_so_when_nothing_is_waiting(monkeypatch):
    monkeypatch.setattr(tray, "raw_dir", lambda: Path("raw"))
    monkeypatch.setattr(tray, "find_unnamed_sessions", lambda root: [])
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    app = FakeApp()
    app._on_name_speakers()
    assert app.toasts == ["No meetings are waiting for speaker names."]


def test_handler_refuses_while_the_window_is_open(monkeypatch):
    monkeypatch.setattr(tray, "raw_dir", lambda: Path("raw"))
    monkeypatch.setattr(tray, "find_unnamed_sessions", lambda root: [Path("a")])
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    app = FakeApp()
    app._naming_proc = FakeProc(running=True)
    app._on_name_speakers()
    assert app.toasts == ["The naming window is already open."]


def test_handler_starts_the_window_with_the_expected_command(monkeypatch):
    monkeypatch.setattr(tray, "raw_dir", lambda: Path("raw"))
    monkeypatch.setattr(tray, "find_unnamed_sessions", lambda root: [Path("a")])
    seen = {}

    def fake_popen(cmd, **kwargs):
        seen.update(cmd=cmd, kwargs=kwargs)
        return FakeProc(running=False, code=0)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    cfg = SimpleNamespace(source_path=Path("C:/cfg/config.yaml"))
    app = FakeApp(cfg)
    app._on_name_speakers()
    assert seen["cmd"] == naming_command(cfg)
    assert seen["cmd"][-1] == "--window"       # no folder: the window picks
    assert seen["kwargs"]["stdout"] is subprocess.DEVNULL
    assert isinstance(app._naming_proc, FakeProc)


def test_handler_toasts_when_the_window_cannot_start(monkeypatch):
    monkeypatch.setattr(tray, "raw_dir", lambda: Path("raw"))
    monkeypatch.setattr(tray, "find_unnamed_sessions", lambda root: [Path("a")])

    def boom(*a, **k):
        raise OSError("nope")

    monkeypatch.setattr(subprocess, "Popen", boom)
    app = FakeApp()
    app._on_name_speakers()    # must not raise
    assert app.toasts == ["Could not open the naming window - see the log."]
    assert app._naming_proc is None


def test_watcher_toasts_on_a_nonzero_exit():
    app = FakeApp()
    app._watch_naming(FakeProc(running=False, code=1))
    assert app.toasts == ["The naming window closed with an error - see the log."]
    app2 = FakeApp()
    app2._watch_naming(FakeProc(running=False, code=0))
    assert app2.toasts == []


# -- the "Note ready" toast --------------------------------------------------------

def test_ready_toast_text():
    assert ready_toast_text("a.md", 0) == "Note ready:\na.md"
    assert ready_toast_text("a.md", 1) == (
        'Note ready:\na.md\n1 speaker to name: use "Name speakers" '
        "in the tray menu.")
    assert ready_toast_text("a.md", 3).endswith(
        '3 speakers to name: use "Name speakers" in the tray menu.')
