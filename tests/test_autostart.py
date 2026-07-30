"""Autostart tests.

The property that matters: autostart must not launch something that opens a
console window. A black window appearing at every login and sitting there for
the rest of the day is the difference between a tool you keep and one you
uninstall.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scribe import autostart
from scribe.autostart import SHORTCUT_NAME, Target, disable, is_enabled, shortcut_path


@pytest.fixture
def startup(tmp_path, monkeypatch):
    """Redirect the Startup folder so tests never touch the real one."""
    folder = tmp_path / "Startup"
    folder.mkdir()
    monkeypatch.setattr(autostart, "startup_dir", lambda: folder)
    return folder


def test_shortcut_lives_in_the_startup_folder(startup):
    assert shortcut_path().parent == startup
    assert shortcut_path().name == SHORTCUT_NAME


def test_not_enabled_when_no_shortcut_exists(startup):
    assert is_enabled() is False


def test_enabled_once_the_shortcut_exists(startup):
    (startup / SHORTCUT_NAME).write_bytes(b"lnk")
    assert is_enabled() is True


def test_disable_removes_the_shortcut(startup):
    (startup / SHORTCUT_NAME).write_bytes(b"lnk")
    assert disable() is True
    assert not is_enabled()


def test_disabling_when_absent_is_not_an_error(startup):
    assert disable() is False


# -- target resolution ----------------------------------------------------


def test_the_gui_exe_is_preferred(tmp_path, monkeypatch):
    """scribe-tray.exe is linked against pythonw, so it opens no console."""
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    (scripts / "scribe-tray.exe").write_bytes(b"exe")
    (scripts / "scribe.exe").write_bytes(b"exe")
    monkeypatch.setattr(autostart.sysconfig, "get_path", lambda _: str(scripts))

    target = autostart.resolve_target()
    assert target.executable.name == "scribe-tray.exe"
    assert target.console_free


def test_falls_back_to_pythonw_when_the_gui_exe_is_missing(tmp_path, monkeypatch):
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    monkeypatch.setattr(autostart.sysconfig, "get_path", lambda _: str(scripts))

    pythonw = tmp_path / "pythonw.exe"
    pythonw.write_bytes(b"exe")
    monkeypatch.setattr(autostart.sys, "executable", str(tmp_path / "python.exe"))

    target = autostart.resolve_target()
    assert target.executable.name == "pythonw.exe"
    assert "-m scribe tray" in target.arguments
    assert target.console_free


def test_a_console_launcher_is_flagged_as_such(tmp_path, monkeypatch):
    """If we can only find a console script, say so rather than pretend."""
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    (scripts / "scribe.exe").write_bytes(b"exe")
    monkeypatch.setattr(autostart.sysconfig, "get_path", lambda _: str(scripts))
    monkeypatch.setattr(autostart.sys, "executable", str(tmp_path / "python.exe"))

    target = autostart.resolve_target()
    assert not target.console_free
    assert "WARNING" in target.describe()


def test_describe_mentions_the_executable():
    target = Target(Path("C:/x/scribe-tray.exe"), "", console_free=True)
    assert "scribe-tray.exe" in target.describe()
    assert "WARNING" not in target.describe()
