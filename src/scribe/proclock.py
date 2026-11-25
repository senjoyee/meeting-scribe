"""Per-session processing lock, so one recording is never processed twice at once.

Why this exists: the tray, `scribe process` and a double-pressed Stop button
could all start processing the same session folder together. Two jobs writing
the same cache, transcript and note files corrupt each other and waste money.

Two layers, because each one covers a gap in the other:

* A lock on `<session>/processing.lock` (Windows `msvcrt.locking`). It works
  between separate programs (tray + a terminal). Windows releases it by itself
  if the owning program dies, so it can never get stuck.
* A set of in-flight folder paths in this process. Two threads of the SAME
  program (the tray runs jobs on threads) need their own guard.

On non-Windows systems `msvcrt` does not exist, so only the in-process set is
used. The project targets Windows; this just avoids an import crash elsewhere.
"""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path

try:  # Windows only
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None  # type: ignore[assignment]

LOCK_NAME = "processing.lock"

_in_flight: set[str] = set()
_guard = threading.Lock()


class SessionBusy(Exception):
    """The session is already being processed."""


def _key(session_dir: Path) -> str:
    return str(Path(session_dir).resolve()).lower()


def _try_file_lock(fd: int) -> bool:
    """Take the exclusive lock on byte 0. False if someone else holds it."""
    if msvcrt is None:
        return True
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _release_file_lock(fd: int) -> None:
    if msvcrt is None:
        return
    with contextlib.suppress(OSError):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def session_lock(session_dir: Path):
    """Hold the processing lock for a session; raise `SessionBusy` if taken."""
    session_dir = Path(session_dir)
    key = _key(session_dir)
    with _guard:
        if key in _in_flight:
            raise SessionBusy(f"{session_dir.name} is already being processed")
        _in_flight.add(key)
    fd = None
    try:
        fd = os.open(session_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT)
        if not _try_file_lock(fd):
            raise SessionBusy(
                f"{session_dir.name} is already being processed "
                "(by another Meeting Scribe program)"
            )
        try:
            yield
        finally:
            _release_file_lock(fd)
    finally:
        if fd is not None:
            os.close(fd)
        with _guard:
            _in_flight.discard(key)


def is_locked(session_dir: Path) -> bool:
    """True if the session is being processed right now (here or elsewhere).

    Tries the lock and lets go straight away, so it never blocks anyone.
    """
    session_dir = Path(session_dir)
    with _guard:
        if _key(session_dir) in _in_flight:
            return True
    lock_file = session_dir / LOCK_NAME
    if msvcrt is None or not lock_file.exists():
        return False
    try:
        fd = os.open(lock_file, os.O_RDWR)
    except OSError:
        return False
    try:
        if _try_file_lock(fd):
            _release_file_lock(fd)
            return False
        return True
    finally:
        os.close(fd)
