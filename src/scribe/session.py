"""The session manifest — session.json (spec §5.2).

This file is what makes the whole pipeline resumable (FR-11) and what lets a
crashed 6-hour recording be recovered (§8, orphan recovery). It is rewritten
atomically after every chunk, so it is never observed half-written.

Deviation from spec §5.2, deliberate and load-bearing:
  * The spec's manifest records only chunk *counts*. But the merger (§5.5)
    sorts segments by start time, and the two WASAPI streams run off
    independent device clocks that drift apart over an 8-hour call. Deriving
    offsets as `index * 60s` would bake that drift into the transcript with no
    way to recover it later. So each chunk records its own wall-clock start and
    measured duration, captured at the moment it was written.
  * The spec's status enum starts at "recorded", but §8's orphan recovery keys
    off an in-progress session, so "recording" is added as the initial state.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

Status = Literal[
    "recording", "recorded", "transcribing", "summarising", "done", "failed"
]

MANIFEST_NAME = "session.json"

log = logging.getLogger(__name__)

# Windows file-lock contention is brief; 5 tries over ~150 ms clears it.
_SAVE_RETRIES = 5
_SAVE_RETRY_DELAY_S = 0.01


@dataclass
class ChunkRecord:
    """One WAV file on disk."""

    index: int
    file: str           # filename only; the session folder is the parent
    start: str          # ISO-8601 wall clock at the first frame of this chunk
    duration_s: float   # measured, not assumed — the last chunk is always short


@dataclass
class StreamRecord:
    """Everything known about one of the two capture streams."""

    name: str                      # "sys" or "mic"
    device_name: str = ""
    native_sample_rate: int = 0
    native_channels: int = 0
    chunks: list[ChunkRecord] = field(default_factory=list)


@dataclass
class Gap:
    """A break in capture (device unplugged, stream error) — §5.1, NFR-4."""

    stream: str
    start: str
    end: str
    reason: str


class Session:
    """In-memory manifest with an atomic save().

    Both capture threads touch this object, so every mutation takes a lock.
    """

    def __init__(self, session_id: str, directory: Path, started: datetime):
        self.session_id = session_id
        self.dir = directory
        self.started = started
        self.stopped: datetime | None = None
        self.title: str | None = None
        self.status: Status = "recording"
        self.sample_rate_out: int = 16000
        self.chunk_seconds: int = 60
        self.streams: dict[str, StreamRecord] = {}
        self.gaps: list[Gap] = []
        self._lock = threading.Lock()
        # Separate lock: serialises the write-then-rename so two capture
        # threads cannot interleave their saves. Held across the whole of
        # save(), which is why it cannot be self._lock (save() needs to take
        # that one too, to snapshot state consistently).
        self._save_lock = threading.Lock()

    # -- construction ----------------------------------------------------

    @classmethod
    def create(cls, directory: Path, started: datetime, session_id: str) -> "Session":
        directory.mkdir(parents=True, exist_ok=True)
        return cls(session_id, directory, started)

    @staticmethod
    def make_session_id(started: datetime) -> str:
        """e.g. 2026-07-27T140502 — sortable and filesystem-safe."""
        return started.strftime("%Y-%m-%dT%H%M%S")

    # -- mutation --------------------------------------------------------

    def register_stream(
        self, name: str, device_name: str, sample_rate: int, channels: int
    ) -> None:
        with self._lock:
            self.streams[name] = StreamRecord(
                name=name,
                device_name=device_name,
                native_sample_rate=sample_rate,
                native_channels=channels,
            )
        self.save()

    def add_chunk(self, stream: str, chunk: ChunkRecord) -> None:
        with self._lock:
            self.streams[stream].chunks.append(chunk)
        # Flush after every chunk (§5.1a): a hard crash then costs at most the
        # chunk currently being written.
        self.save()

    def add_gap(self, gap: Gap) -> None:
        with self._lock:
            self.gaps.append(gap)
        self.save()

    def set_status(self, status: Status) -> None:
        with self._lock:
            self.status = status
        self.save()

    def finish(self, stopped: datetime, status: Status = "recorded") -> None:
        with self._lock:
            self.stopped = stopped
            self.status = status
        self.save()

    # -- serialisation ---------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "started": self.started.isoformat(),
            "stopped": self.stopped.isoformat() if self.stopped else None,
            "title": self.title,
            "status": self.status,
            "sample_rate_out": self.sample_rate_out,
            "chunk_seconds": self.chunk_seconds,
            # Kept for spec §5.2 compatibility; the authoritative detail is in
            # `streams`.
            "chunks": {n: len(s.chunks) for n, s in self.streams.items()},
            "streams": {
                n: {
                    "device_name": s.device_name,
                    "native_sample_rate": s.native_sample_rate,
                    "native_channels": s.native_channels,
                    "chunks": [asdict(c) for c in s.chunks],
                }
                for n, s in self.streams.items()
            },
            "gaps": [asdict(g) for g in self.gaps],
        }

    @property
    def manifest_path(self) -> Path:
        return self.dir / MANIFEST_NAME

    def save(self) -> None:
        """Write session.json atomically: temp file, then os.replace().

        os.replace() is atomic on NTFS, so a reader (or a crash) never sees a
        truncated manifest.

        Both capture threads call this, so the temp file name is unique per
        thread *and* the whole operation is serialised. A shared temp name
        raced: one thread renamed the temp away while the other was still
        about to rename it, and the loser died with WinError 2. Observed on the
        first two-stream run.

        The retry loop is not paranoia either: on Windows, MoveFileEx fails
        with WinError 5 (access denied) whenever another process momentarily
        holds a handle to either file — antivirus and Search Indexer both do
        this to freshly written files, which is exactly what we produce every
        60 seconds for eight hours. A failed manifest write must never take
        down a recording in progress.
        """
        with self._save_lock:
            with self._lock:
                payload = json.dumps(self.to_dict(), indent=2, ensure_ascii=False)

            tmp = self.manifest_path.with_suffix(
                f".{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())

                last: OSError | None = None
                for attempt in range(_SAVE_RETRIES):
                    try:
                        os.replace(tmp, self.manifest_path)
                        return
                    except PermissionError as exc:  # transient AV/indexer lock
                        last = exc
                        time.sleep(_SAVE_RETRY_DELAY_S * (attempt + 1))

                # Out of retries. The audio chunks on disk are the thing that
                # matters and they are already safe, so log and carry on
                # rather than take down the recording.
                log.error("Could not update %s: %s", self.manifest_path, last)
            finally:
                # Never leave a stray temp file behind for the pipeline to
                # trip over.
                tmp.unlink(missing_ok=True)


def load_manifest(path: Path) -> dict[str, Any]:
    """Read a session.json back (used by the pipeline and orphan recovery)."""
    with Path(path).open("r", encoding="utf-8") as fh:
        return json.load(fh)
