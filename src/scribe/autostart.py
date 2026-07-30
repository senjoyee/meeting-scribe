"""Start the tray automatically when Windows logs in.

Uses a shortcut in the user's Startup folder rather than the
`HKCU\\...\\CurrentVersion\\Run` registry key. Both are user-level and need no
administrator rights, but the shortcut is an ordinary file: you can see it in
Explorer, and removing it is deleting one file rather than editing the
registry. Reversibility matters more here than elegance.

The shortcut points at `scribe-tray.exe` when that exists — it is a
`gui-scripts` entry point, so it is linked against pythonw.exe and opens no
console window. Falling back to `pythonw.exe -m scribe tray` covers a checkout
that has not been reinstalled since the entry point was added.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SHORTCUT_NAME = "Meeting Scribe.lnk"


class AutostartError(Exception):
    """The autostart entry could not be created or removed."""


@dataclass
class Target:
    """What the shortcut should launch."""

    executable: Path
    arguments: str
    console_free: bool

    def describe(self) -> str:
        suffix = "" if self.console_free else "  (WARNING: opens a console window)"
        args = f" {self.arguments}" if self.arguments else ""
        return f"{self.executable}{args}{suffix}"


def startup_dir() -> Path:
    """%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise AutostartError("APPDATA is not set; is this Windows?")
    return Path(appdata) / "Microsoft/Windows/Start Menu/Programs/Startup"


def shortcut_path() -> Path:
    return startup_dir() / SHORTCUT_NAME


def resolve_target() -> Target:
    """Find the best way to launch the tray without a console window."""
    scripts = Path(sysconfig.get_path("scripts"))

    gui_exe = scripts / "scribe-tray.exe"
    if gui_exe.exists():
        return Target(gui_exe, "", console_free=True)

    # Fall back to pythonw with the module. Same effect, one more indirection.
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if pythonw.exists():
        return Target(pythonw, "-m scribe tray", console_free=True)

    # Last resort: a console script. It works, but leaves a window open.
    console_exe = scripts / "scribe.exe"
    if console_exe.exists():
        return Target(console_exe, "tray", console_free=False)

    return Target(Path(sys.executable), "-m scribe tray", console_free=False)


def is_enabled() -> bool:
    return shortcut_path().exists()


def enable(target: Target | None = None) -> Path:
    """Create the Startup shortcut. Returns its path."""
    target = target or resolve_target()
    path = shortcut_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Creating a .lnk needs COM. Rather than add pywin32 as a dependency for
    # one call, drive WScript.Shell through PowerShell, which ships with
    # Windows.
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}');"
        "$s.TargetPath = '{exe}';"
        "$s.Arguments = '{args}';"
        "$s.WorkingDirectory = '{cwd}';"
        "$s.Description = 'Meeting Scribe tray';"
        "$s.Save()"
    ).format(
        lnk=str(path).replace("'", "''"),
        exe=str(target.executable).replace("'", "''"),
        args=target.arguments.replace("'", "''"),
        cwd=str(target.executable.parent).replace("'", "''"),
    )

    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AutostartError(f"Could not run PowerShell to create the shortcut: {exc}")

    if result.returncode != 0 or not path.exists():
        raise AutostartError(
            f"Could not create {path}: {result.stderr.strip() or 'unknown error'}"
        )
    log.info("Autostart enabled: %s -> %s", path.name, target.describe())
    return path


def disable() -> bool:
    """Remove the Startup shortcut. Returns True if one was removed."""
    path = shortcut_path()
    if not path.exists():
        return False
    try:
        path.unlink()
    except OSError as exc:
        raise AutostartError(f"Could not remove {path}: {exc}") from exc
    log.info("Autostart disabled")
    return True
