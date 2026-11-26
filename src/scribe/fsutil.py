"""Small file helpers shared by every module that writes files atomically.

Why this exists: we write files by saving to a temp name and then renaming it
over the real name (os.replace), so nobody ever sees a half-written file. On
Windows that rename can fail with "WinError 5: Access is denied" for a moment,
because antivirus (Defender) or the Search Indexer briefly holds a handle on a
file we just wrote. The lock clears within milliseconds, so trying again a few
times fixes it. Without the retry, processing crashed now and then.

This module imports nothing from other scribe modules, so anything can use it.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

_RETRIES = 10
_DELAY_S = 0.02
# Module variable (not a direct time.sleep call) so tests can swap it out
# and avoid real waiting.
_sleep = time.sleep


def replace_with_retry(src: Path, dst: Path) -> None:
    """os.replace(src, dst), retrying if Windows says "access denied".

    Only PermissionError is retried: other errors (e.g. file not found) will
    not fix themselves, so they are raised straight away. Waits a little
    longer after each failure (about 1.1 s in total), then re-raises the last
    PermissionError if it never clears.
    """
    for attempt in range(_RETRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _RETRIES - 1:
                raise
            _sleep(_DELAY_S * (attempt + 1))
