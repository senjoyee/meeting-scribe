"""Orchestrates a recording session: start both streams, watch, stop cleanly.

This is what `python -m scribe record` drives. It owns the things that must
happen exactly once per session — the manifest, sleep prevention, the disk
guard — while capture.py owns the per-stream work.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path

from .capture import AudioContext, build_recorders
from .config import Config
from .diskguard import DiskState, check_disk, free_gb
from .paths import ensure_dirs, raw_dir, session_dir
from .power import KeepAwake
from .session import Session

log = logging.getLogger(__name__)

DISK_CHECK_INTERVAL_S = 600  # every 10 minutes, per spec §5.1a
JOIN_TIMEOUT_S = 15
_POLL_S = 1.0

# Why a recording ended. The tray reads these to tell the user what happened
# when the recording stops by itself (nobody pressed Stop).
STOP_USER = "user stopped"
STOP_LOW_DISK = "low disk space"
STOP_DEVICES_LOST = "audio devices lost"
STOP_ERROR = "internal error"


class RecordingAborted(Exception):
    """Recording could not start, or had to stop for a hard reason."""


class RecordingSession:
    """A recording that can be started and stopped programmatically.

    The CLI stops on Ctrl+C; the tray stops on a menu click or a hotkey, from
    whichever thread pystray happens to use. So all the per-thread state —
    KeepAwake (§5.1a) and PortAudio's init/terminate — lives on one dedicated
    supervisor thread that runs for the whole recording. Entering and leaving
    those on different threads is exactly what segfaulted during v0.1.
    """

    def __init__(self, cfg: Config, title: str | None = None):
        self.cfg = cfg
        self.title = title
        self.session: Session | None = None
        self.error: BaseException | None = None
        self.stop_reason = STOP_USER
        self._recorders: list = []
        self._stop_event = threading.Event()
        self._started_event = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle -------------------------------------------------------

    def start(self, wait_timeout: float = 15.0) -> Path:
        """Begin recording. Returns the session folder once capture is set up."""
        cap = self.cfg.capture
        ensure_dirs(raw_dir())

        # Pre-flight: refuse to start a recording we cannot finish.
        state, free = check_disk(raw_dir(), cap.min_free_disk_gb_warn,
                                 cap.min_free_disk_gb_stop)
        if state is DiskState.STOP:
            raise RecordingAborted(
                f"Only {free:.1f} GB free on the recording volume "
                f"(minimum {cap.min_free_disk_gb_stop} GB). Free up space and retry."
            )
        if state is DiskState.WARN:
            log.warning("Low disk space: %.1f GB free", free)

        started = datetime.now().astimezone()
        session_id = Session.make_session_id(started)
        session = Session.create(session_dir(session_id), started, session_id)
        session.title = self.title
        session.sample_rate_out = cap.sample_rate_out
        session.chunk_seconds = cap.chunk_seconds
        session.save()
        self.session = session

        log.info("Session %s -> %s", session_id, session.dir)

        self._thread = threading.Thread(
            target=self._supervise, name="recording-supervisor", daemon=True
        )
        self._thread.start()
        self._started_event.wait(timeout=wait_timeout)
        return session.dir

    def stop(self, timeout: float = 60.0) -> Path | None:
        """Stop recording and finalise the session. Returns the folder."""
        if self._thread is None:
            return None
        self._stop_event.set()
        self._thread.join(timeout=timeout)
        return self.session.dir if self.session else None

    @property
    def is_recording(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def has_started(self) -> bool:
        """True once start() has launched the supervisor thread."""
        return self._thread is not None

    def dead_streams(self) -> list[str]:
        """Names of capture threads that have died while recording goes on.

        Empty once a stop has begun: at shutdown every thread exits on purpose
        and that must not be reported as a failure.
        """
        if self._stop_event.is_set():
            return []
        return [r.stream_name for r in self._recorders if not r.is_alive()]

    @property
    def session_dir(self) -> Path | None:
        return self.session.dir if self.session else None

    # -- the supervisor thread ------------------------------------------

    def _supervise(self) -> None:
        cap = self.cfg.capture
        session = self.session
        started = session.started
        recorders: list = []
        ctx = AudioContext()
        try:
            with KeepAwake(enabled=cap.keep_awake):
                recorders = build_recorders(
                    session, cap.sample_rate_out, cap.chunk_seconds,
                    self._stop_event, ctx,
                )
                for r in recorders:
                    r.start()
                # Publish only after every thread has started, otherwise
                # dead_streams() would see a not-yet-started thread as dead.
                self._recorders = recorders
                self._started_event.set()
                try:
                    self.stop_reason = _watch(recorders, self._stop_event, self.cfg)
                finally:
                    self._stop_event.set()
                    for r in recorders:
                        r.join(timeout=JOIN_TIMEOUT_S)

                    # Terminating PortAudio while a thread is still inside it
                    # segfaults the process - which is exactly how the
                    # blocking-read design failed. If a thread would not come
                    # back, leak the context instead: the audio is already on
                    # disk, and an ugly leak beats losing the session report.
                    stragglers = [r.stream_name for r in recorders if r.is_alive()]
                    if stragglers:
                        log.error(
                            "Capture thread(s) %s did not stop; leaving PortAudio "
                            "initialised to avoid a crash on exit", stragglers
                        )
                    else:
                        ctx.terminate()
        except BaseException as exc:  # noqa: BLE001 - surfaced to the caller
            self.error = exc
            self.stop_reason = STOP_ERROR
            log.exception("Recording supervisor failed")
        finally:
            self._started_event.set()
            stopped = datetime.now().astimezone()
            failed = [r for r in recorders if r.error is not None]
            status = (
                "failed" if recorders and len(failed) == len(recorders) else "recorded"
            )
            session.finish(stopped, status=status)
            _report(session, started, stopped, self.stop_reason, failed, recorders)


def record(cfg: Config, title: str | None = None) -> Path:
    """Record until Ctrl+C (or a disk-full stop). Returns the session folder."""
    session = RecordingSession(cfg, title=title)
    folder = session.start()
    log.info("Recording. Press Ctrl+C to stop.")
    try:
        while session.is_recording:
            session._thread.join(timeout=0.5)
    except KeyboardInterrupt:
        log.info("Ctrl+C - stopping...")
    session.stop()
    return folder


def _watch(recorders, stop_event: threading.Event, cfg: Config) -> str:
    """Block until stopped, checking disk periodically.

    Returns the stop reason (one of the STOP_* constants).
    """
    cap = cfg.capture
    elapsed = 0.0
    while not stop_event.is_set():
        if stop_event.wait(_POLL_S):
            break
        elapsed += _POLL_S

        if all(not r.is_alive() for r in recorders):
            log.error("Both capture streams have stopped")
            return STOP_DEVICES_LOST

        if elapsed % DISK_CHECK_INTERVAL_S < _POLL_S:
            state, free = check_disk(raw_dir(), cap.min_free_disk_gb_warn,
                                     cap.min_free_disk_gb_stop)
            if state is DiskState.STOP:
                log.error("Disk critically low (%.1f GB) - stopping cleanly", free)
                stop_event.set()
                return STOP_LOW_DISK
            if state is DiskState.WARN:
                log.warning("Disk low: %.1f GB free", free)
    return STOP_USER


def _report(session: Session, started, stopped, reason: str, failed,
            recorders) -> None:
    duration = (stopped - started).total_seconds()
    counts = {n: len(s.chunks) for n, s in session.streams.items()}
    log.info("Stopped (%s) after %.1f min", reason, duration / 60)
    log.info("Chunks written: %s", counts or "none")
    if session.gaps:
        log.warning("%d capture gap(s) recorded - see session.json",
                    len(session.gaps))
    for r in recorders:
        # Padding on 'sys' is normal (nobody was speaking); heavy padding on
        # 'mic' would suggest a muted or wrong input device.
        if r.padded_seconds:
            log.info("Stream '%s': %.0fs of silence padded (device idle)",
                     r.stream_name, r.padded_seconds)
        if r.dropped_buffers:
            log.warning("Stream '%s': %d buffers dropped (consumer fell behind)",
                        r.stream_name, r.dropped_buffers)
    for r in failed:
        log.error("Stream '%s' failed: %s", r.stream_name, r.error)
    log.info("Free disk now: %.1f GB", free_gb(raw_dir()))
    log.info("Session folder: %s", session.dir)
