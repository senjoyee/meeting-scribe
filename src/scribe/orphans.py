"""Find sessions that were recorded but never finished (spec §8).

Two situations produce one:

* the app crashed or was killed mid-recording, leaving `status: recording`;
* recording finished but processing never ran or failed partway.

Either way the audio is on disk and recoverable — that is the whole point of
flushing the manifest after every chunk. On launch the tray offers to process
them rather than letting a meeting quietly rot in AppData.

Yesterday this module would also have caught something subtler: a recording
still running in a forgotten terminal, invisible because nothing surfaces
active sessions. `is_stale` distinguishes "still going" from "abandoned" by
looking at how recently a chunk was written.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .proclock import is_locked
from .session import MANIFEST_NAME, load_manifest

log = logging.getLogger(__name__)

# Statuses meaning "there is more to do here".
# "partial" = a note was written but some segments failed to transcribe, so a
# retry is still wanted.
UNFINISHED = (
    "recording", "recorded", "transcribing", "summarising", "transcribed",
    "partial",
)

# A session claiming to record but untouched for this long is abandoned, not
# live. Capture writes a chunk every 60s by default, so a few minutes of
# silence on disk is unambiguous.
STALE_AFTER = timedelta(minutes=5)


@dataclass
class Orphan:
    path: Path
    session_id: str
    status: str
    title: str | None
    started: datetime | None
    chunk_count: int
    last_write: datetime | None
    # True while a job is processing this session right now.
    processing: bool = False

    @property
    def is_stale(self) -> bool:
        """True if nothing has been written recently — safe to process."""
        if self.last_write is None:
            return True
        return datetime.now(timezone.utc) - self.last_write > STALE_AFTER

    @property
    def looks_active(self) -> bool:
        """A recording that still appears to be running right now."""
        return self.status == "recording" and not self.is_stale

    @property
    def label(self) -> str:
        when = self.started.strftime("%d %b %H:%M") if self.started else self.session_id
        name = self.title or "Untitled"
        status = "processing now" if self.processing else self.status
        return f"{when} - {name} ({self.chunk_count} chunks, {status})"


def _last_write(folder: Path) -> datetime | None:
    """Most recent modification time among the session's audio chunks."""
    times = [f.stat().st_mtime for f in folder.glob("*.wav")]
    if not times:
        manifest = folder / MANIFEST_NAME
        if manifest.exists():
            times = [manifest.stat().st_mtime]
    if not times:
        return None
    return datetime.fromtimestamp(max(times), tz=timezone.utc)


def find_orphans(raw_root: Path, include_locked: bool = False) -> list[Orphan]:
    """All sessions with unfinished work, newest first.

    A session another job is processing right now is left out (offering it
    again would start a second, conflicting job). `scribe status` passes
    include_locked=True to show those as "processing now".
    """
    raw_root = Path(raw_root)
    if not raw_root.exists():
        return []

    found: list[Orphan] = []
    for folder in sorted(raw_root.iterdir(), reverse=True):
        manifest_path = folder / MANIFEST_NAME
        if not folder.is_dir() or not manifest_path.exists():
            continue
        try:
            manifest = load_manifest(manifest_path)
        except (ValueError, OSError) as exc:
            log.warning("Could not read %s: %s", manifest_path, exc)
            continue

        status = manifest.get("status", "")
        if status not in UNFINISHED:
            continue
        if not list(folder.glob("*.wav")):
            # Nothing to recover; an empty shell of a session.
            continue

        processing = is_locked(folder)
        if processing and not include_locked:
            continue

        started = manifest.get("started")
        found.append(
            Orphan(
                path=folder,
                session_id=manifest.get("session_id", folder.name),
                status=status,
                title=manifest.get("title"),
                started=datetime.fromisoformat(started) if started else None,
                chunk_count=sum((manifest.get("chunks") or {}).values()),
                last_write=_last_write(folder),
                processing=processing,
            )
        )
    return found
