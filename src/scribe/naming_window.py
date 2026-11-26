"""The logic behind the "Name speakers" window, with no windows in it.

Why this file exists: the window itself (tkinter) is hard to test, because it
needs a screen. So the window is split in two:

  * this file: what the rows are, which typed names are valid, playing a
    clip, and saving. Plain Python, tested without a screen.
  * the window (added later): a thin layer that only draws widgets and calls
    the methods here.

NamingForm (top of the file) must NOT import tkinter, and neither may the
imports at the very top: tkinter is imported only inside the view functions at
the bottom (build_view / run_window / show_message). A test checks that
importing this module does not pull tkinter in.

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
import os
import queue
import threading
from pathlib import Path
from typing import Callable

from . import naming
from .proclock import SessionBusy, session_lock
from .session import MANIFEST_NAME, load_manifest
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


# =============================================================================
# The window itself (tkinter). Everything below imports tkinter lazily.
# =============================================================================

RED = "#b00020"          # error text
BUSY_TEXT = ("Saving names and updating the note (this writes a new summary, "
             "so it may take a minute)...")


def show_message(title: str, text: str, error: bool = False) -> None:
    """Show a plain message box when no window is open yet.

    Needed because under pythonw (no console) this is the only way the user
    sees why something did not open.
    """
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)   # otherwise it can hide behind
        (messagebox.showerror if error else messagebox.showinfo)(
            title, text, parent=root)
    finally:
        root.destroy()


class NamingView:
    """Draws a NamingForm. All the real decisions are made by the form."""

    def __init__(self, root, form: NamingForm, waiting_more: int = 0) -> None:
        import tkinter as tk
        from tkinter import font as tkfont
        from tkinter import ttk

        self.root = root
        self.form = form
        self.tk = tk
        self._editing = True       # False once a save has started
        self._poll_id = None
        self._last_msg = ""
        self._saved_names: dict[str, str] = {}
        self._wrap_labels: list = []

        # Scale sizes with the screen's DPI instead of fixed pixel sizes.
        self.scale = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        root.title(f"Name speakers - {form.session_dir.name}")
        root.geometry(f"{int(760 * self.scale)}x{int(580 * self.scale)}")
        root.minsize(int(520 * self.scale), int(340 * self.scale))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)

        base = tkfont.nametofont("TkDefaultFont")
        self.bold = base.copy()
        self.bold.configure(weight="bold")
        self.italic = base.copy()
        self.italic.configure(slant="italic")

        main = ttk.Frame(root, padding=12)
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(10, weight=1)   # the scrolling list takes the space

        # -- header --
        r = 0
        header = ttk.Label(main, text="Type a name for each voice, or leave "
                           "the box empty to keep \"Speaker N\".")
        header.grid(row=r, column=0, sticky="w")
        self._wrap_labels.append(header)
        r += 1
        if waiting_more > 0:
            more = ttk.Label(
                main, text=(f"{waiting_more} more meeting"
                            f"{'s are' if waiting_more != 1 else ' is'} "
                            "also waiting for names."))
            more.grid(row=r, column=0, sticky="w", pady=(4, 0))
            r += 1
        if form.hints:
            hint = ttk.Label(
                main, text="The speakers were renumbered since you last named "
                "them, so the old names were not applied. Old names, as a "
                "hint: " + "; ".join(form.hints))
            hint.grid(row=r, column=0, sticky="w", pady=(4, 0))
            self._wrap_labels.append(hint)
            r += 1

        # -- scrolling list --
        holder = ttk.Frame(main)
        holder.grid(row=10, column=0, sticky="nsew", pady=(10, 6))
        holder.columnconfigure(0, weight=1)
        holder.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(holder, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(holder, orient="vertical",
                                  command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.inner = ttk.Frame(self.canvas)
        self.inner.columnconfigure(0, weight=1)
        self._window_id = self.canvas.create_window(
            (0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        root.bind_all("<MouseWheel>", self._on_mousewheel)

        self.vars: dict[str, tk.StringVar] = {}
        self.entries: dict[str, ttk.Entry] = {}
        self.error_labels: dict[str, ttk.Label] = {}
        self.play_buttons: dict[str, ttk.Button] = {}
        self._quote_labels: list = []
        for i, row in enumerate(form.rows):
            self._build_row(ttk, i, row)

        # -- bottom: status, progress, buttons --
        self.status = tk.StringVar(value="")
        self.status_label = ttk.Label(main, textvariable=self.status)
        self.status_label.grid(row=11, column=0, sticky="w")
        self._wrap_labels.append(self.status_label)
        self.progress = ttk.Progressbar(main, mode="indeterminate")
        self.progress.grid(row=12, column=0, sticky="ew", pady=(4, 0))
        self.progress.grid_remove()           # shown only while saving

        buttons = ttk.Frame(main)
        buttons.grid(row=13, column=0, sticky="e", pady=(10, 0))
        self.open_btn = ttk.Button(buttons, text="Open note",
                                   command=self.on_open_note)
        self.cancel_btn = ttk.Button(buttons, text="Cancel",
                                     command=self.on_cancel)
        self.save_btn = ttk.Button(buttons, text="Save", command=self.on_save)
        self.open_btn.grid(row=0, column=0, padx=(0, 6))
        self.open_btn.grid_remove()           # shown after a successful save
        self.cancel_btn.grid(row=0, column=1, padx=(0, 6))
        self.save_btn.grid(row=0, column=2)

        main.bind("<Configure>", self._on_main_configure)
        root.bind("<Escape>", lambda e: self._escape())
        self.save_btn.bind("<Return>", lambda e: self.save_btn.invoke())
        root.protocol("WM_DELETE_WINDOW", self.on_cancel)
        root.report_callback_exception = self.on_callback_error

        self._schedule_poll()

    # -- building one speaker row ----------------------------------------------

    def _build_row(self, ttk, index: int, row) -> None:
        tk = self.tk
        box = ttk.Frame(self.inner, padding=(2, 8))
        box.grid(row=index * 2, column=0, sticky="ew")
        box.columnconfigure(0, weight=1)
        ttk.Separator(self.inner).grid(row=index * 2 + 1, column=0, sticky="ew")

        ttk.Label(box, text=row.shown, font=self.bold).grid(
            row=0, column=0, sticky="w")
        details = ttk.Label(box, text=row.details)
        details.grid(row=1, column=0, sticky="w")
        next_row = 2
        if row.quote:
            quote = ttk.Label(box, text=f"“{row.quote}”",
                              font=self.italic, justify="left")
            quote.grid(row=next_row, column=0, sticky="w", pady=(2, 0))
            self._quote_labels.append(quote)
            next_row += 1

        if row.clip is None:
            play = ttk.Button(box, text="No clip", state="disabled")
        else:
            play = ttk.Button(box, text="Play",
                              command=lambda lb=row.label: self.form.play(lb))
        play.grid(row=0, column=1, rowspan=2, padx=(10, 0), sticky="ne")
        self.play_buttons[row.label] = play

        var = tk.StringVar(value=row.current or "")
        entry = ttk.Entry(box, textvariable=var)
        entry.grid(row=next_row, column=0, sticky="ew", pady=(6, 0))
        entry.bind("<Return>", lambda e, i=index: self._next_entry(i))
        self.vars[row.label] = var
        self.entries[row.label] = entry

        error = ttk.Label(box, text="", foreground=RED)
        error.grid(row=next_row + 1, column=0, sticky="w")
        self.error_labels[row.label] = error
        self._quote_labels.append(error)

    # -- layout helpers ------------------------------------------------------

    def _on_inner_configure(self, event=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._window_id, width=event.width)
        wrap = max(200, event.width - int(150 * self.scale))
        for label in self._quote_labels:
            label.configure(wraplength=wrap)

    def _on_main_configure(self, event) -> None:
        wrap = max(200, event.width - 30)
        for label in self._wrap_labels:
            label.configure(wraplength=wrap)

    def _on_mousewheel(self, event) -> None:
        # Only scroll when the list is taller than the visible area.
        try:
            first, last = self.canvas.yview()
            if first > 0.0 or last < 1.0:
                self.canvas.yview_scroll(int(-event.delta / 120), "units")
        except self.tk.TclError:
            pass

    def _next_entry(self, index: int) -> None:
        """Enter in an entry: go to the next one, or to Save after the last."""
        labels = [r.label for r in self.form.rows]
        if index + 1 < len(labels):
            self.entries[labels[index + 1]].focus_set()
        else:
            self.save_btn.focus_set()

    def focus_first_entry(self) -> None:
        if self.form.rows:
            self.entries[self.form.rows[0].label].focus_set()

    def bring_to_front(self) -> None:
        """A window started from the tray can open behind other windows."""
        root = self.root
        root.lift()
        root.attributes("-topmost", True)
        root.after(300, lambda: root.attributes("-topmost", False))
        root.focus_force()
        self.focus_first_entry()

    def set_controls(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for entry in self.entries.values():
            entry.configure(state=state)
        for row in self.form.rows:
            if row.clip is not None:
                self.play_buttons[row.label].configure(state=state)
        self.save_btn.configure(state=state)
        self.cancel_btn.configure(state=state)

    def set_status(self, text: str, error: bool = False) -> None:
        self.status.set(text)
        self.status_label.configure(foreground=RED if error else "")

    # -- the buttons -----------------------------------------------------------

    def on_save(self) -> bool:
        """Check the names; if all are fine, start saving. False if refused."""
        if self.form.busy or not self._editing:
            return False
        typed = {label: var.get() for label, var in self.vars.items()}
        names, errors = self.form.validate(typed)
        for label, label_widget in self.error_labels.items():
            label_widget.configure(text=errors.get(label, ""))
        if errors:
            first_bad = next(r.label for r in self.form.rows
                             if r.label in errors)
            self.entries[first_bad].focus_set()
            self.set_status("Please fix the names marked in red.", error=True)
            return False
        self._saved_names = names
        self._editing = False
        self._begin_save()
        return True

    def _begin_save(self) -> None:
        self.set_controls(False)
        self.progress.grid()
        self.progress.start(15)
        self.set_status(BUSY_TEXT)
        if not self.form.start_save(self._saved_names):
            self.progress.stop()
            self.progress.grid_remove()

    def on_retry(self) -> None:
        self.cancel_btn.configure(state="disabled")
        self.save_btn.configure(state="disabled")
        self._begin_save()

    def on_open_note(self) -> None:
        outcome = self.form.outcome
        if outcome is None or outcome.note_path is None:
            return
        try:
            os.startfile(str(outcome.note_path))   # Windows only
        except (OSError, AttributeError) as exc:
            from tkinter import messagebox
            messagebox.showerror(
                "Meeting Scribe",
                f"Could not open the note: {exc}\n\n{outcome.note_path}",
                parent=self.root)

    def _escape(self) -> None:
        if not self.form.busy:
            self.on_cancel()

    def on_cancel(self) -> None:
        """Close the window (X button, Cancel, Escape). Not while saving."""
        if self.form.busy:
            from tkinter import messagebox
            messagebox.showinfo(
                "Meeting Scribe",
                "Still updating the note - please wait a moment.",
                parent=self.root)
            return
        try:
            self.form._stop()   # a clip still playing would hold its file
        except Exception:  # noqa: BLE001 - never block closing
            pass
        if self._poll_id is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except self.tk.TclError:
                pass
            self._poll_id = None
        self.root.destroy()

    def on_callback_error(self, exc, val, tb) -> None:
        """Any unexpected error inside a button or timer lands here."""
        log.error("Unexpected error in the naming window",
                  exc_info=(exc, val, tb))
        try:
            from tkinter import messagebox
            messagebox.showerror(
                "Meeting Scribe",
                f"Something went wrong: {val}. Details are in the log.",
                parent=self.root)
            if not self.form.busy and self._editing:
                self.set_controls(True)
        except Exception:  # noqa: BLE001
            pass

    # -- listening to the worker thread ---------------------------------------

    def _schedule_poll(self) -> None:
        self._poll_id = self.root.after(100, self._poll)

    def _poll(self) -> None:
        self._poll_id = None
        try:
            for kind, payload in self.form.drain():
                if kind == "msg":
                    self._last_msg = payload
                    self.set_status(payload)
                elif kind == "done":
                    self._on_done(payload)
                elif kind == "error":
                    self._on_failed(payload)
        finally:
            self._schedule_poll()

    def _stop_progress(self) -> None:
        self.progress.stop()
        self.progress.grid_remove()

    def _on_done(self, outcome) -> None:
        self._stop_progress()
        if outcome.code == 0:
            self.set_status(self._last_msg or "Done.")
            if outcome.note_path:
                self.open_btn.grid()
            self.save_btn.configure(text="Close", command=self.on_cancel,
                                    state="normal")
            self.cancel_btn.grid_remove()
        else:
            self._on_failed(self._last_msg)

    def _on_failed(self, text: str) -> None:
        self._stop_progress()
        # The terminal message ends with advice about the command line, which
        # means nothing in a window. Keep only the part that says what failed.
        text = (text or "The names could not be saved.").split(" Run `scribe")[0]
        self.set_status(f"{text} Press \"Try again\", or close this window "
                        "and open it again later.", error=True)
        self.save_btn.configure(text="Try again", command=self.on_retry,
                                state="normal")
        self.cancel_btn.configure(state="normal")


def build_view(root, form: NamingForm, waiting_more: int = 0) -> NamingView:
    """Build the window contents inside `root`. Split out so a test can do it."""
    return NamingView(root, form, waiting_more)


def run_window(session_dir: Path, cfg, waiting_more: int = 0) -> int:
    """Open the naming window for one meeting. Returns an exit code."""
    try:
        return _run_window(Path(session_dir), cfg, waiting_more)
    except Exception as exc:  # noqa: BLE001 - the user may have no console
        log.exception("The naming window failed")
        try:
            show_message("Meeting Scribe",
                         f"Something went wrong: {exc}. Details are in the log.",
                         error=True)
        except Exception:  # noqa: BLE001
            pass
        return 1


def _run_window(session_dir: Path, cfg, waiting_more: int) -> int:
    import tkinter as tk

    # Without this, Windows blurs the window on screens scaled above 100%.
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001 - not Windows, or already set
        pass

    # Housekeeping first and never fatal, same as the terminal command.
    try:
        naming.sweep_old_clips(session_dir.parent)
    except Exception as exc:  # noqa: BLE001
        log.warning("Clip sweep failed: %s", exc)

    if not (session_dir / MANIFEST_NAME).is_file():
        show_message("Meeting Scribe",
                     f"No meeting found at {session_dir} "
                     f"(there is no {MANIFEST_NAME}).", error=True)
        return 1

    try:
        # The lock stays held while the window is open, so nothing else can
        # change this meeting under the user's hands.
        with session_lock(session_dir):
            try:
                manifest = load_manifest(session_dir / MANIFEST_NAME)
            except (OSError, ValueError) as exc:
                show_message("Meeting Scribe",
                             f"Could not read {MANIFEST_NAME}: {exc}",
                             error=True)
                return 1
            reason = naming.check_nameable(manifest)
            if reason:
                show_message("Meeting Scribe", reason)
                return 0
            root = tk.Tk()
            form = NamingForm(session_dir, cfg, manifest)
            view = build_view(root, form, waiting_more)
            view.bring_to_front()
            root.mainloop()
            return 0
    except SessionBusy:
        show_message("Meeting Scribe",
                     "This meeting is being processed, or is already open in "
                     "another naming window. Try again in a minute.")
        return 0
