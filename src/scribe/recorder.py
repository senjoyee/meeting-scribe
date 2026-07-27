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


class RecordingAborted(Exception):
    """Recording could not start, or had to stop for a hard reason."""


def record(cfg: Config, title: str | None = None) -> Path:
    """Record until Ctrl+C (or a disk-full stop). Returns the session folder."""
    cap = cfg.capture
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
    session.title = title
    session.sample_rate_out = cap.sample_rate_out
    session.chunk_seconds = cap.chunk_seconds
    session.save()

    log.info("Session %s -> %s", session_id, session.dir)
    log.info("Recording. Press Ctrl+C to stop.")

    stop_event = threading.Event()
    stop_reason = "user stopped"

    # KeepAwake must be entered on this thread and released on it (§5.1a).
    # AudioContext likewise: PortAudio is initialised and terminated here, on
    # the main thread, never inside a capture thread.
    ctx = AudioContext()
    with KeepAwake(enabled=cap.keep_awake):
        recorders = build_recorders(session, cap.sample_rate_out,
                                    cap.chunk_seconds, stop_event, ctx)
        for r in recorders:
            r.start()
        try:
            stop_reason = _watch(recorders, stop_event, cfg)
        except KeyboardInterrupt:
            log.info("Ctrl+C - stopping...")
        finally:
            stop_event.set()
            for r in recorders:
                r.join(timeout=JOIN_TIMEOUT_S)

            # Terminating PortAudio while a thread is still inside it
            # segfaults the process — which is exactly how the blocking-read
            # design failed. If a thread would not come back, leak the context
            # instead: the audio is already on disk, and an ugly leak at exit
            # beats losing the session report to a crash.
            stragglers = [r.stream_name for r in recorders if r.is_alive()]
            if stragglers:
                log.error("Capture thread(s) %s did not stop; leaving PortAudio "
                          "initialised to avoid a crash on exit", stragglers)
            else:
                ctx.terminate()

    stopped = datetime.now().astimezone()

    failed = [r for r in recorders if r.error is not None]
    status = "failed" if len(failed) == len(recorders) else "recorded"
    session.finish(stopped, status=status)

    _report(session, started, stopped, stop_reason, failed, recorders)
    return session.dir


def _watch(recorders, stop_event: threading.Event, cfg: Config) -> str:
    """Block until stopped, checking disk periodically."""
    cap = cfg.capture
    elapsed = 0.0
    while not stop_event.is_set():
        if stop_event.wait(_POLL_S):
            break
        elapsed += _POLL_S

        if all(not r.is_alive() for r in recorders):
            log.error("Both capture streams have stopped")
            return "both streams failed"

        if elapsed % DISK_CHECK_INTERVAL_S < _POLL_S:
            state, free = check_disk(raw_dir(), cap.min_free_disk_gb_warn,
                                     cap.min_free_disk_gb_stop)
            if state is DiskState.STOP:
                log.error("Disk critically low (%.1f GB) - stopping cleanly", free)
                stop_event.set()
                return "disk full"
            if state is DiskState.WARN:
                log.warning("Disk low: %.1f GB free", free)
    return "user stopped"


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
