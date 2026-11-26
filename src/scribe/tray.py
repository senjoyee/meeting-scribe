"""System-tray application (spec §9 milestone v0.4; FR-1, FR-8, FR-9, FR-13).

The icon is the whole user interface. It shows state at a glance — which is
the thing that was missing when a recording ran unnoticed for eight minutes
during v0.1 testing — and start/stop is one click or one hotkey.

Threading model, which matters here:

* pystray owns the main thread and runs the icon's event loop there.
* Recording lives on its own supervisor thread (see RecordingSession); menu
  clicks only signal it.
* Processing runs on a worker thread so a long transcription never freezes
  the menu.
* The hotkey has its own thread, because RegisterHotKey binds to the thread
  that calls it.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from enum import Enum
from pathlib import Path

import pystray
from PIL import Image, ImageDraw

from .config import Config
from .hotkey import HotkeyError, HotkeyListener
from .naming import find_unnamed_sessions, unnamed_speaker_count
from .orphans import find_orphans
from .paths import log_dir, raw_dir
from .pipeline import process_session
from .recorder import RecordingAborted, RecordingSession

log = logging.getLogger(__name__)

APP_NAME = "Meeting Scribe"
ICON_SIZE = 64

# How often the watchdog checks that the recording is still healthy. A module
# constant so it is easy to find; tests call _watchdog_tick() directly instead
# of waiting for it.
WATCHDOG_INTERVAL_S = 3.0

# Friendly names for the two capture streams, used in warning toasts.
_STREAM_LABELS = {
    "sys": "system audio (Others)",
    "mic": "microphone (You)",
}


class State(Enum):
    """Tray states (FR-8)."""

    IDLE = "idle"
    RECORDING = "recording"
    PROCESSING = "processing"
    ERROR = "error"


# Deliberately high-contrast so the state reads at 16x16 in the system tray.
_COLOURS = {
    State.IDLE: (120, 130, 140),      # grey
    State.RECORDING: (220, 50, 50),   # red
    State.PROCESSING: (230, 160, 40), # amber
    State.ERROR: (150, 40, 160),      # purple
}

_TOOLTIPS = {
    State.IDLE: f"{APP_NAME} - idle",
    State.RECORDING: f"{APP_NAME} - RECORDING",
    State.PROCESSING: f"{APP_NAME} - processing...",
    State.ERROR: f"{APP_NAME} - error (see log)",
}


def make_icon(state: State) -> Image.Image:
    """A filled circle in the state colour; a square while recording.

    Shape as well as colour, so the state is still distinguishable for
    colour-blind users and on a busy tray background.
    """
    image = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    colour = _COLOURS[state] + (255,)
    pad = 8
    box = (pad, pad, ICON_SIZE - pad, ICON_SIZE - pad)
    if state is State.RECORDING:
        draw.rectangle(box, fill=colour)
    else:
        draw.ellipse(box, fill=colour)
    return image


def naming_command(cfg: Config, folder: Path | None = None) -> list[str]:
    """The command line that opens the "Name speakers" window.

    It runs as a separate program so a crash in the window can never take the
    tray (and a recording in progress) down with it. pythonw is used when
    available because it opens no console window.
    """
    exe = Path(sys.executable).with_name("pythonw.exe")
    interpreter = str(exe) if exe.exists() else sys.executable
    cmd = [interpreter, "-m", "scribe"]
    source = getattr(cfg, "source_path", None)
    if source:
        cmd += ["--config", str(source)]
    cmd += ["name-speakers", "--window"]
    if folder is not None:
        cmd.append(str(folder))
    return cmd


def ready_toast_text(note_name: str, unnamed: int) -> str:
    """The "Note ready" toast, plus a hint when speakers still need names."""
    text = f"Note ready:\n{note_name}"
    if unnamed > 0:
        noun = "1 speaker" if unnamed == 1 else f"{unnamed} speakers"
        text += (f"\n{noun} to name: use \"Name speakers\" "
                 "in the tray menu.")
    return text


class TrayApp:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state = State.IDLE
        self.recording: RecordingSession | None = None
        # Recording and processing are INDEPENDENT. Back-to-back meetings are
        # normal, and processing a long call takes minutes -- blocking a new
        # recording until the previous one finished would lose the start of the
        # next meeting. They touch different session folders and different
        # resources, so there is no reason to serialise them.
        self._jobs = 0
        # Session folders being processed right now. Stops the same recording
        # being processed twice (e.g. 'Process last recording' clicked while
        # it is already running). Guarded by self._lock.
        self._in_flight: set[Path] = set()
        # True from the moment Stop is pressed until recording.stop() returns
        # (up to ~1s). Without it a second press in that window would start a
        # second stop+process of the same session, or a new recording.
        self._stopping = False
        self._error = False
        self._lock = threading.Lock()
        # Watchdog (see _watchdog_tick). The Event doubles as the stop signal
        # and the sleep timer, so Quit wakes the thread at once.
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        # Streams we have already warned about for the CURRENT recording, so
        # the 3-second tick toasts once, not forever. Guarded by self._lock.
        self._warned_streams: set[str] = set()
        # The naming window runs as its own program; we only keep its handle
        # so a second click does not open a second window.
        self._naming_proc: subprocess.Popen | None = None
        self._icon = pystray.Icon(
            "meeting-scribe", make_icon(State.IDLE), _TOOLTIPS[State.IDLE],
            menu=self._build_menu(),
        )
        self._hotkey: HotkeyListener | None = None

    # -- state -----------------------------------------------------------

    def _derive_state(self) -> State:
        """Recording outranks processing: it is the state you must not miss."""
        if self._is_recording():
            return State.RECORDING
        if self._jobs > 0:
            return State.PROCESSING
        if self._error:
            return State.ERROR
        return State.IDLE

    def _refresh(self) -> None:
        state = self._derive_state()
        self.state = state
        title = _TOOLTIPS[state]
        # Surface background processing even while the icon shows RECORDING,
        # so a job in flight is never invisible.
        if state is State.RECORDING and self._jobs:
            title += f" ({self._jobs} processing)"
        elif state is State.PROCESSING and self._jobs > 1:
            title = f"{APP_NAME} - processing {self._jobs} recordings..."
        self._icon.icon = make_icon(state)
        self._icon.title = title
        self._icon.update_menu()

    def _notify(self, message: str, title: str = APP_NAME) -> None:
        """Windows toast (FR-9). Never let a notification failure break flow."""
        try:
            self._icon.notify(message, title)
        except Exception:  # noqa: BLE001
            log.debug("Toast notification failed", exc_info=True)

    # -- menu ------------------------------------------------------------

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(
                lambda _: "Stop recording" if self._is_recording() else "Start recording",
                self._on_toggle,
                default=True,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Process last recording", self._on_process_last),
            pystray.MenuItem("Name speakers (last meeting)...",
                             self._on_name_speakers),
            pystray.MenuItem("Open notes folder", self._on_open_notes),
            pystray.MenuItem("Open recordings folder", self._on_open_raw),
            pystray.MenuItem("Open log", self._on_open_log),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._on_quit),
        )

    def _is_recording(self) -> bool:
        return self.recording is not None and self.recording.is_recording

    # -- actions ---------------------------------------------------------

    def _on_toggle(self, *_args) -> None:
        # Called from pystray's thread and from the hotkey thread, so guard it.
        # Double-start is idempotent (§8): a second trigger is ignored.
        # Deliberately NOT blocked while processing -- see __init__.
        with self._lock:
            if self._stopping:
                log.info("Toggle ignored: a recording is still being stopped")
                return
            if self._is_recording():
                self._stopping = True
                threading.Thread(target=self._stop_and_process, daemon=True).start()
            elif self._ended_by_itself():
                # The recording died on its own and the watchdog has not
                # collected it yet. Starting a new one now would overwrite
                # self.recording and orphan that audio, so collect it first.
                self._stopping = True
                threading.Thread(
                    target=self._finish_self_stopped, daemon=True
                ).start()
            else:
                self._start()

    def _start(self) -> None:
        self._warned_streams = set()
        try:
            self.recording = RecordingSession(self.cfg, title=None)
            folder = self.recording.start()
        except RecordingAborted as exc:
            log.error("%s", exc)
            self._error = True
            self._refresh()
            self._notify(str(exc), "Could not start recording")
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("Failed to start recording")
            self._error = True
            self._refresh()
            self._notify(f"Could not start recording: {exc}")
            return
        self._error = False
        self._refresh()
        busy = f" ({self._jobs} still processing)" if self._jobs else ""
        self._notify(f"Recording started.\n{folder.name}{busy}")

    def _stop_and_process(self) -> None:
        recording = self.recording
        if recording is None:
            return
        try:
            folder = recording.stop()
            self.recording = None
        finally:
            with self._lock:
                self._stopping = False
        if folder is None:
            self._refresh()
            return
        self._notify("Recording stopped. Processing...")
        self._process(folder)

    # -- watchdog ----------------------------------------------------------

    def _ended_by_itself(self) -> bool:
        """True if a recording was started and its supervisor has since ended.

        Caller must hold self._lock. A session whose start() failed never ran
        a supervisor (has_started is False), so it is not counted.
        """
        rec = self.recording
        return rec is not None and rec.has_started and not rec.is_recording

    def _watchdog_loop(self) -> None:
        while not self._watchdog_stop.wait(WATCHDOG_INTERVAL_S):
            try:
                self._watchdog_tick()
            except Exception:  # noqa: BLE001 - a watchdog must never die
                log.exception("Watchdog check failed")

    def _watchdog_tick(self) -> None:
        """One health check. The tray only recalculates its state on user
        actions, but the recording can end by itself (disk full, devices
        gone) or lose one stream. Without this the icon stays red, nothing is
        processed, and the next Stop press would start a NEW recording.
        """
        finish = False
        warnings: list[str] = []
        with self._lock:
            rec = self.recording
            # While _stopping, a user Stop (or an earlier tick) already owns
            # the session: do nothing, or it would be handled twice.
            if rec is not None and not self._stopping:
                if self._ended_by_itself():
                    # Take ownership under the lock, exactly like a user Stop.
                    self._stopping = True
                    finish = True
                elif rec.has_started:
                    for name in rec.dead_streams():
                        if name not in self._warned_streams:
                            self._warned_streams.add(name)
                            warnings.append(name)
        if finish:
            self._finish_self_stopped()
        for name in warnings:
            label = _STREAM_LABELS.get(name, name)
            others = [n for n in _STREAM_LABELS if n != name]
            still = (f" Your {_STREAM_LABELS[others[0]]} is still recording."
                     if others else "")
            log.warning("Capture stream '%s' died during recording", name)
            self._notify(f"Warning: {label} stopped recording.{still}",
                         "Recording problem")
        self._refresh()

    def _finish_self_stopped(self) -> None:
        """Collect a recording that stopped without a user Stop, then process
        it. The caller has already set self._stopping (ownership)."""
        recording = self.recording
        folder = None
        reason = "unknown reason"
        try:
            if recording is not None:
                reason = recording.stop_reason
                # Safe after the supervisor ended: stop() just sets an event
                # that is already set and joins a finished thread.
                folder = recording.stop()
        except Exception:  # noqa: BLE001
            log.exception("Could not finalise the self-stopped recording")
        finally:
            with self._lock:
                self.recording = None
                self._stopping = False
        log.warning("Recording stopped by itself: %s", reason)
        self._refresh()
        if folder is None:
            self._notify(f"Recording stopped by itself: {reason}.",
                         "Recording stopped")
            return
        self._notify(
            f"Recording stopped by itself: {reason}.\nProcessing what was captured...",
            "Recording stopped",
        )
        # _process can run for minutes; keep the watchdog free.
        threading.Thread(target=self._process, args=(folder,), daemon=True).start()

    def _on_process_last(self, *_args) -> None:
        orphans = find_orphans(raw_dir())
        # find_orphans already leaves out sessions locked by a running job
        # (even in another program); also skip ones this tray has in flight.
        with self._lock:
            busy = set(self._in_flight)
        pending = [
            o for o in orphans
            if not o.looks_active and o.path.resolve() not in busy
        ]
        if not pending:
            self._notify("No unprocessed recordings found.")
            return
        threading.Thread(
            target=self._process, args=(pending[0].path,), daemon=True
        ).start()

    def _on_name_speakers(self, *_args) -> None:
        """Open the naming window. Runs on pystray's thread: never raise."""
        try:
            found = find_unnamed_sessions(raw_dir())
            if not found:
                self._notify("No meetings are waiting for speaker names.")
                return
            proc = self._naming_proc
            if proc is not None and proc.poll() is None:
                self._notify("The naming window is already open.")
                return
            # Let the new window come to the front instead of hiding behind.
            try:
                import ctypes
                ctypes.windll.user32.AllowSetForegroundWindow(-1)
            except Exception:  # noqa: BLE001
                pass
            # No folder on purpose: the window picks the newest meeting and
            # works out how many more are waiting.
            cmd = naming_command(self.cfg)
            log.info("Opening the naming window: %s", cmd)
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception:  # noqa: BLE001
                log.exception("Could not start the naming window")
                self._notify("Could not open the naming window - see the log.")
                return
            self._naming_proc = proc
            threading.Thread(target=self._watch_naming, args=(proc,),
                             daemon=True).start()
        except Exception:  # noqa: BLE001
            log.exception("Name speakers menu item failed")

    def _watch_naming(self, proc) -> None:
        """Wait for the window to close; tell the user if it ended badly."""
        try:
            code = proc.wait()
            if code != 0:
                log.warning("The naming window exited with code %s", code)
                self._notify(
                    "The naming window closed with an error - see the log.")
        except Exception:  # noqa: BLE001
            log.exception("Watching the naming window failed")

    def _process(self, folder: Path) -> None:
        """Process one session. Safe to run while a recording is in progress,
        and safe to run several at once for back-to-back meetings."""
        key = Path(folder).resolve()
        with self._lock:
            duplicate = key in self._in_flight
            if not duplicate:
                self._in_flight.add(key)
                self._jobs += 1
        if duplicate:
            self._notify("Already processing that recording.")
            return
        self._refresh()
        try:
            result = process_session(folder, self.cfg)
        except Exception as exc:  # noqa: BLE001
            log.exception("Processing failed")
            self._error = True
            self._notify(
                f"{exc}\nAudio is kept; use 'Process last recording' to retry.",
                "Processing failed",
            )
            return
        else:
            if result.complete:
                # FR-9: tell the user where the note landed.
                try:
                    unnamed = unnamed_speaker_count(folder)
                except Exception:  # noqa: BLE001 - a hint must never fail us
                    unnamed = 0
                self._notify(
                    ready_toast_text(result.note_path.name, unnamed), APP_NAME)
            else:
                self._notify(
                    f"Note written but incomplete ({result.failed_segments} "
                    "segments failed). Use 'Process last recording' to retry.",
                    APP_NAME,
                )
        finally:
            with self._lock:
                self._in_flight.discard(key)
                self._jobs -= 1
            self._refresh()

    # -- folder shortcuts -------------------------------------------------

    def _on_open_notes(self, *_args) -> None:
        folder = (self.cfg.output or {}).get("folder")
        self._open(Path(folder) if folder else None)

    def _on_open_raw(self, *_args) -> None:
        self._open(raw_dir())

    def _on_open_log(self, *_args) -> None:
        self._open(log_dir() / "scribe.log")

    def _open(self, path: Path | None) -> None:
        if not path:
            self._notify("That location is not configured.")
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True) if path.suffix else \
                path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))  # noqa: S606 - Windows shell open
        except OSError as exc:
            log.warning("Could not open %s: %s", path, exc)
            self._notify(f"Could not open {path}")

    # -- quit -------------------------------------------------------------

    def _on_quit(self, *_args) -> None:
        self._watchdog_stop.set()
        # Decide under the lock, exactly like a user Stop, so quit can never
        # double-stop a recording that a Stop press or the watchdog owns.
        action = None
        with self._lock:
            if self._stopping:
                pass  # a stop is already in flight; it will collect the audio
            elif self._ended_by_itself():
                self._stopping = True
                action = "collect"
            elif self._is_recording():
                self._stopping = True
                action = "stop"
        if action == "collect":
            self._finish_self_stopped()
        elif action == "stop":
            # Never drop a recording silently on quit.
            self._notify("Stopping the recording before quitting...")
            self._stop_and_process()
        if self._jobs:
            # Processing runs on daemon threads, so quitting would abandon it.
            # The audio and any cached transcriptions survive, so the work
            # resumes rather than being lost -- but say so.
            log.warning("Quitting with %d job(s) still processing; "
                        "re-run 'Process last recording' to finish them",
                        self._jobs)
        if self._hotkey:
            self._hotkey.stop()
        self._icon.stop()

    # -- startup ----------------------------------------------------------

    def _on_ready(self, icon) -> None:
        icon.visible = True
        self._check_orphans()

    def _check_orphans(self) -> None:
        """§8: offer to process anything left unfinished by a previous run."""
        orphans = find_orphans(raw_dir())
        if not orphans:
            return

        active = [o for o in orphans if o.looks_active]
        pending = [o for o in orphans if not o.looks_active]

        if active:
            # This is the case that went unnoticed during v0.1 testing.
            log.warning("A recording appears to still be running: %s",
                        active[0].label)
            self._notify(
                f"A recording still appears active:\n{active[0].label}",
                "Recording in progress elsewhere",
            )
        if pending:
            log.info("%d unprocessed recording(s) found", len(pending))
            for o in pending:
                log.info("  %s", o.label)
            self._notify(
                f"{len(pending)} unprocessed recording(s).\n"
                "Use 'Process last recording' to finish them.",
                APP_NAME,
            )
        self._refresh()

    def run(self) -> int:
        spec = (self.cfg.ui or {}).get("hotkey", "ctrl+alt+r")
        try:
            self._hotkey = HotkeyListener(spec, self._on_toggle)
            if not self._hotkey.start():
                log.warning("Continuing without a global hotkey")
        except HotkeyError as exc:
            log.warning("Hotkey disabled: %s", exc)
            self._hotkey = None

        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="tray-watchdog", daemon=True
        )
        self._watchdog_thread.start()

        log.info("Tray running. Hotkey: %s. Right-click the icon for the menu.",
                 spec)
        self._icon.run(setup=self._on_ready)
        return 0


def run_tray(cfg: Config) -> int:
    return TrayApp(cfg).run()
