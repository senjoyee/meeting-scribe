"""Logging: console for the operator, rotating file for post-mortems.

An 8-hour recording that fails at hour 6 is only debuggable if the log
survived, so the file handler is set up before any capture starts.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from .paths import ensure_dirs, log_dir

_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(verbose: bool = False) -> None:
    root = logging.getLogger()
    if root.handlers:  # idempotent: safe to call twice
        return
    root.setLevel(logging.DEBUG if verbose else logging.INFO)

    # Under pythonw.exe -- which is how the tray autostarts, with no console --
    # sys.stderr is None. A StreamHandler would then blow up on its first
    # emit and take the tray down silently at login, which is close to
    # impossible to diagnose from the outside. So the console handler is only
    # attached when there is actually a console to write to; the file handler
    # below always runs, and is the real record either way.
    if sys.stderr is not None:
        # The Windows console is cp1252 by default, so a stray non-ASCII
        # character in a log message would raise UnicodeEncodeError and could
        # take down a recording in progress. Degrade the character, not the
        # session.
        try:
            sys.stderr.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

        console = logging.StreamHandler()
        console.setLevel(logging.DEBUG if verbose else logging.INFO)
        console.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
        root.addHandler(console)

    ensure_dirs(log_dir())
    # 5 MB x 3 keeps weeks of history without ever growing unbounded.
    fileh = RotatingFileHandler(
        log_dir() / "scribe.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    fileh.setLevel(logging.DEBUG)
    fileh.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
    root.addHandler(fileh)
