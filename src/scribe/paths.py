"""Where Meeting Scribe keeps its files on disk.

Everything lives under %LOCALAPPDATA%\\MeetingScribe so that raw audio never
lands in the repo or in a synced folder by accident (audio is confidential —
spec §12).
"""

from __future__ import annotations

import os
from pathlib import Path


def app_data_dir() -> Path:
    """Root of all Meeting Scribe state: %LOCALAPPDATA%\\MeetingScribe."""
    # LOCALAPPDATA is always set on Windows; the fallback keeps the module
    # importable on other platforms so tests can run anywhere.
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "MeetingScribe"


def raw_dir() -> Path:
    """Parent folder holding one subfolder of WAV chunks per session."""
    return app_data_dir() / "raw"


def session_dir(session_id: str) -> Path:
    """Folder for a single recording: raw/<session_id>/."""
    return raw_dir() / session_id


def log_dir() -> Path:
    return app_data_dir() / "logs"


def ensure_dirs(*dirs: Path) -> None:
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
