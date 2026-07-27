"""Keep Windows awake while recording (spec §5.1a).

Nothing is more annoying than a laptop sleeping 40 minutes into an all-day
workshop. SetThreadExecutionState with ES_CONTINUOUS tells Windows "keep the
system up until I say otherwise". The display is deliberately NOT held on —
only sleep is prevented, so the screen can still blank.

The flag is per-thread, so this must be entered and released on the same
thread (we use the main thread, which outlives the capture threads).
"""

from __future__ import annotations

import ctypes
import logging

log = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class KeepAwake:
    """Context manager: `with KeepAwake(enabled=True): ...`"""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self._held = False

    def __enter__(self) -> "KeepAwake":
        if not self.enabled:
            return self
        try:
            result = ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            )
            if result == 0:
                log.warning("SetThreadExecutionState failed; system may sleep")
            else:
                self._held = True
                log.info("Sleep prevention enabled for this recording")
        except (AttributeError, OSError) as exc:
            # Not Windows, or the call is unavailable. Recording still works.
            log.warning("Could not enable sleep prevention: %s", exc)
        return self

    def __exit__(self, *exc_info) -> None:
        if not self._held:
            return
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            log.info("Sleep prevention released")
        except (AttributeError, OSError) as exc:
            log.warning("Could not release sleep prevention: %s", exc)
