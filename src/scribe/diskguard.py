"""Disk space guard (spec §5.1a).

An 8-hour recording writes ~1.8 GB. Filling the system drive mid-call would be
a far worse outcome than stopping early, so capture stops *gracefully* — the
chunks already written stay intact and the manifest is closed properly.
"""

from __future__ import annotations

import logging
import shutil
from enum import Enum
from pathlib import Path

log = logging.getLogger(__name__)

BYTES_PER_GB = 1024**3


class DiskState(Enum):
    OK = "ok"
    WARN = "warn"
    STOP = "stop"


def free_gb(path: Path) -> float:
    """Free space on the volume holding `path`, in GB."""
    # Walk up until we hit a directory that exists — the session folder may not
    # be created yet when we do the pre-flight check.
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / BYTES_PER_GB


def check_disk(path: Path, warn_gb: float, stop_gb: float) -> tuple[DiskState, float]:
    free = free_gb(path)
    if free < stop_gb:
        return DiskState.STOP, free
    if free < warn_gb:
        return DiskState.WARN, free
    return DiskState.OK, free
