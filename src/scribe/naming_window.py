"""The logic behind the "Name speakers" window, with no windows in it.

Why this file exists: the window itself (tkinter) is hard to test, because it
needs a screen. So the window is split in two:

  * this file: what the rows are, which typed names are valid, playing a
    clip, and saving. Plain Python, tested without a screen.
  * the window (added later): a thin layer that only draws widgets and calls
    the methods here.

This file must NOT import tkinter, not even indirectly. A test checks that.

Why saving runs on a worker thread: saving rebuilds the note, which writes a
new summary and can take 20 seconds or more. tkinter has one thread, and if
it is busy the window freezes (it looks crashed). So the slow save runs on a
separate thread. That thread must never touch a widget, because tkinter
widgets may only be used from the main (Tk) thread. Instead the worker drops
messages into a queue, and the window checks the queue every few hundred
milliseconds by calling `drain()` from the Tk thread.
"""

from __future__ import annotations

import logging
import queue
import threading
from pathlib import Path
from typing import Callable

from . import naming
from .speakers import strip_invisible

log = logging.getLogger(__name__)


class NamingForm:
    """Everything the window needs to know and do for one meeting."""

    def __init__(self, session_dir: Path, cfg, manifest: dict,
                 save: Callable | None = None,
                 player: Callable[[Path], None] | None = None,
                 stop: Callable[[], None] | None = None) -> None:
        self.session_dir = Path(session_dir)
        self.cfg = cfg
        self.manifest = manifest
        self.rows = naming.speaker_rows(self.session_dir, manifest)
        self.hints = naming.stale_hints(manifest)
        self.busy = False
        self.outcome: naming.SaveOutcome | None = None
        # Events for the window: ("msg", text), ("done", SaveOutcome) or
        # ("error", text).
        self.events: queue.Queue = queue.Queue()

        # The defaults look the function up on `naming` when they are CALLED,
        # not now, so a test that swaps out naming.save_names still works.
        self._save = save or (lambda *a, **k: naming.save_names(*a, **k))
        self._player = player or (lambda path: naming.play_clip(path))
        self._stop = stop or (lambda: naming.stop_playback())

        self._player_failed = False   # we only complain about the player once
        self._thread: threading.Thread | None = None

    # -- checking what the user typed ----------------------------------------

    def validate(self, typed: dict[str, str]
                 ) -> tuple[dict[str, str], dict[str, str]]:
        """Returns (names, errors), both keyed by speaker label.

        A blank box means "no name": the speaker keeps "Speaker N". That also
        removes a name saved earlier, which is intended. Several speakers may
        share one name. Labels we do not know are ignored.
        """
        names: dict[str, str] = {}
        errors: dict[str, str] = {}
        for row in self.rows:
            if row.label not in typed:
                continue
            # Remove hidden characters first, so a lone invisible character
            # counts as blank rather than as a (bad) name.
            raw = strip_invisible(typed[row.label] or "").strip()
            if not raw:
                continue
            name, error = naming.validate_name(raw)
            if error:
                errors[row.label] = error
            else:
                names[row.label] = name
        return names, errors

    # -- playing a clip --------------------------------------------------------

    def play(self, label: str) -> None:
        """Play one speaker's clip. Never raises: a broken sound device must
        not stop the user from naming people."""
        row = next((r for r in self.rows if r.label == label), None)
        if row is None:
            return
        if row.clip is None:
            self.events.put(("msg", "No voice clip for this speaker."))
            return
        try:
            self._player(row.clip)
        except Exception as exc:  # noqa: BLE001
            if not self._player_failed:
                self._player_failed = True
                self.events.put(("msg", f"Could not play the clip ({exc}); "
                                        "you can still type a name."))

    # -- saving (on a worker thread) -----------------------------------------

    def start_save(self, names: dict[str, str]) -> bool:
        """Save in the background. False (and nothing done) if already saving."""
        if self.busy:
            return False
        self.busy = True
        self._thread = threading.Thread(
            target=self._save_worker, args=(dict(names),), daemon=True)
        self._thread.start()
        return True

    def _save_worker(self, names: dict[str, str]) -> None:
        final = None
        try:
            outcome = self._save(
                self.session_dir, self.cfg, self.manifest, names,
                out=lambda text: self.events.put(("msg", text)),
                stop=self._stop)
            self.outcome = outcome
            final = ("done", outcome)
        except Exception as exc:  # noqa: BLE001 - the window must hear about it
            log.exception("Saving speaker names failed")
            final = ("error", str(exc))
        finally:
            # busy goes False BEFORE the final event is queued, so a window
            # reacting to "done" or "error" already sees busy == False.
            self.busy = False
            if final is not None:
                self.events.put(final)

    def can_close(self) -> bool:
        """The window may close only when no save is running."""
        return not self.busy

    def drain(self) -> list[tuple]:
        """All queued events, without waiting. Call from the Tk thread."""
        items: list[tuple] = []
        while True:
            try:
                items.append(self.events.get_nowait())
            except queue.Empty:
                return items
