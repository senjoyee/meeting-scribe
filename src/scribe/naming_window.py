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

Look: a Windows 11 style card layout on the ttk "clam" theme, light or dark
to match Windows. For testing, the environment variable SCRIBE_THEME=dark (or
light) overrides the Windows setting.
"""

from __future__ import annotations

import logging
import os
import queue
import re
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

BUSY_TEXT = ("Saving names and updating the note (this writes a new summary, "
             "so it may take a minute)...")

# -- colours -------------------------------------------------------------------
# One small palette per theme. Every colour in the window comes from here, so
# the look can be changed in one place.
LIGHT = {
    "bg": "#f3f3f3",         # window background
    "surface": "#ffffff",    # cards
    "footer": "#fafafa",     # bottom bar
    "border": "#e0e0e0",
    "text": "#1b1b1b",
    "muted": "#616161",
    "accent": "#0f6cbd",
    "accent_hover": "#115ea3",
    "accent_press": "#0c3b5e",
    "on_accent": "#ffffff",
    "tint": "#e5f1fb",       # soft info banner
    "tint_border": "#b4d6f2",
    "disabled_bg": "#ebebeb",
    "disabled_fg": "#a0a0a0",
    "btn_bg": "#ffffff",     # secondary buttons
    "btn_border": "#c4c4c4",
    "btn_hover": "#f0f0f0",
    "btn_press": "#e6e6e6",
    "error": "#b00020",
    "success": "#107c10",
}
DARK = {
    "bg": "#202020",
    "surface": "#2b2b2b",
    "footer": "#1a1a1a",
    "border": "#3d3d3d",
    "text": "#f3f3f3",
    "muted": "#a6a6a6",
    "accent": "#4cc2ff",
    "accent_hover": "#6fcdff",
    "accent_press": "#3aa0d6",
    "on_accent": "#00111c",
    "tint": "#1d3346",
    "tint_border": "#2f5473",
    "disabled_bg": "#333333",
    "disabled_fg": "#777777",
    "btn_bg": "#3a3a3a",
    "btn_border": "#5c5c5c",
    "btn_hover": "#454545",
    "btn_press": "#505050",
    "error": "#ff8a96",
    "success": "#6ccb5f",
}
RED = LIGHT["error"]     # kept for anything that imports the old name

# Avatar circle colours, one per speaker (repeats after 8). Mid-tone, so white
# text reads well on all of them.
AVATAR_COLORS = ("#0f6cbd", "#c239b3", "#107c10", "#c75b00",
                 "#5c2e91", "#038387", "#b4262e", "#69797e")


def system_theme() -> str:
    """"dark" or "light". Light on any error (not Windows, key missing...).

    SCRIBE_THEME=dark or SCRIBE_THEME=light overrides Windows; it exists so
    both looks can be checked on one machine.
    """
    forced = os.environ.get("SCRIBE_THEME", "").strip().lower()
    if forced in ("dark", "light"):
        return forced
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return "light" if value else "dark"
    except Exception:  # noqa: BLE001 - any problem means "light"
        return "light"


def _dark_title_bar(root) -> None:
    """Ask Windows 11 for a dark title bar. Cosmetic, so never fatal."""
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
    except Exception:  # noqa: BLE001
        pass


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
        self.ttk = ttk
        self._editing = True       # False once a save has started
        self._poll_id = None
        self._last_msg = ""
        self._saved_names: dict[str, str] = {}
        self._wrap_labels: list = []      # wrap to the window width
        self._quote_labels: list = []     # wrap to the card width

        self.theme = system_theme()
        self.pal = DARK if self.theme == "dark" else LIGHT

        # Scale sizes with the screen's DPI instead of fixed pixel sizes.
        self.scale = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        width = min(int(780 * self.scale), root.winfo_screenwidth() - 40)
        height = min(int(840 * self.scale), root.winfo_screenheight() - 120)
        left = (root.winfo_screenwidth() - width) // 2
        top = max(10, (root.winfo_screenheight() - height) // 3)
        root.title(f"Name speakers - {form.session_dir.name}")
        # Open centred, fully on screen (the title bar and taskbar need room).
        root.geometry(f"{width}x{height}+{left}+{top}")
        root.minsize(int(560 * self.scale), int(420 * self.scale))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        root.configure(background=self.pal["bg"])
        if self.theme == "dark":
            _dark_title_bar(root)

        self._make_fonts(tkfont)
        self._make_styles()

        main = ttk.Frame(root, style="Page.TFrame")
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)   # the scrolling list takes the space

        self._build_header(main, waiting_more)
        self._build_list(main)
        self._build_footer(main)

        main.bind("<Configure>", self._on_main_configure)
        root.bind("<Escape>", lambda e: self._escape())
        self.save_btn.bind("<Return>", lambda e: self.save_btn.invoke())
        root.protocol("WM_DELETE_WINDOW", self.on_cancel)
        root.report_callback_exception = self.on_callback_error

        self._schedule_poll()

    def _px(self, n: int) -> int:
        return int(round(n * self.scale))

    # -- fonts and styles ------------------------------------------------------

    def _make_fonts(self, tkfont) -> None:
        families = set(tkfont.families(self.root))

        def pick(*names: str) -> str:
            return next((n for n in names if n in families), "Segoe UI")

        body = pick("Segoe UI Variable Display", "Segoe UI")
        semi = pick("Segoe UI Variable Display Semib", "Segoe UI Semibold")
        # If no semibold family exists, fall back to the body font in bold.
        semi_weight = "normal" if semi != body else "bold"
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont",
                     "TkCaptionFont"):
            tkfont.nametofont(name).configure(family=body, size=10)
        self.font_body = tkfont.Font(family=body, size=10)
        self.font_bold = tkfont.Font(family=semi, size=10, weight=semi_weight)
        self.font_title = tkfont.Font(family=semi, size=16, weight=semi_weight)
        self.font_muted = tkfont.Font(family=body, size=9)
        self.font_quote = tkfont.Font(family=body, size=10, slant="italic")
        self.font_avatar = tkfont.Font(family=semi, size=12,
                                       weight=semi_weight)

    def _make_styles(self) -> None:
        p = self.pal
        st = self.ttk.Style(self.root)
        st.theme_use("clam")
        px = self._px
        st.configure(".", background=p["bg"], foreground=p["text"],
                     font=self.font_body, bordercolor=p["border"],
                     lightcolor=p["bg"], darkcolor=p["bg"],
                     troughcolor=p["bg"], focuscolor=p["bg"])

        # Frames
        st.configure("Page.TFrame", background=p["bg"])
        st.configure("Card.TFrame", background=p["surface"])
        st.configure("Border.TFrame", background=p["border"])
        st.configure("Footer.TFrame", background=p["footer"])
        st.configure("Banner.TFrame", background=p["tint"])
        st.configure("BannerEdge.TFrame", background=p["tint_border"])

        # Labels
        st.configure("TLabel", background=p["bg"], foreground=p["text"])
        st.configure("Title.TLabel", font=self.font_title)
        st.configure("Muted.TLabel", foreground=p["muted"],
                     font=self.font_muted)
        st.configure("CardName.TLabel", background=p["surface"],
                     font=self.font_bold)
        st.configure("CardMuted.TLabel", background=p["surface"],
                     foreground=p["muted"], font=self.font_muted)
        st.configure("Quote.TLabel", background=p["surface"],
                     foreground=p["muted"], font=self.font_quote)
        st.configure("Error.TLabel", background=p["surface"],
                     foreground=p["error"], font=self.font_muted)
        st.configure("Banner.TLabel", background=p["tint"],
                     foreground=p["text"])
        st.configure("Status.TLabel", background=p["footer"],
                     foreground=p["muted"])

        # Buttons. clam draws a border from bordercolor/lightcolor/darkcolor,
        # so each state sets all three to one colour to look flat.
        def button(name, bg, fg, hover, press, edge, pad, font):
            st.configure(name, background=bg, foreground=fg, bordercolor=edge,
                         lightcolor=bg, darkcolor=bg, focuscolor=bg,
                         font=font, borderwidth=1,
                         padding=pad, anchor="center")
            st.map(name,
                   background=[("disabled", p["disabled_bg"]),
                               ("pressed", press), ("active", hover)],
                   foreground=[("disabled", p["disabled_fg"])],
                   bordercolor=[("disabled", p["disabled_bg"]),
                                ("focus", p["accent"]),
                                ("pressed", press), ("active", hover)],
                   lightcolor=[("disabled", p["disabled_bg"]),
                               ("pressed", press), ("active", hover)],
                   darkcolor=[("disabled", p["disabled_bg"]),
                              ("pressed", press), ("active", hover)])

        big = (px(20), px(8))
        button("Accent.TButton", p["accent"], p["on_accent"],
               p["accent_hover"], p["accent_press"], p["accent"], big,
               self.font_bold)
        button("Secondary.TButton", p["btn_bg"], p["text"],
               p["btn_hover"], p["btn_press"], p["btn_border"], big,
               self.font_body)
        button("Play.TButton", p["btn_bg"], p["text"],
               p["btn_hover"], p["btn_press"], p["btn_border"],
               (px(12), px(5)), self.font_body)

        # Name boxes: a coloured border when focused (accent) or invalid.
        for name, edge in (("Modern.TEntry", p["border"]),
                           ("Invalid.TEntry", p["error"])):
            st.configure(name, fieldbackground=p["surface"],
                         foreground=p["text"], insertcolor=p["text"],
                         bordercolor=edge, lightcolor=edge, darkcolor=edge,
                         selectbackground=p["accent"],
                         selectforeground=p["on_accent"],
                         padding=(px(8), px(6)), borderwidth=1)
            focus = p["error"] if name == "Invalid.TEntry" else p["accent"]
            st.map(name,
                   fieldbackground=[("disabled", p["disabled_bg"])],
                   foreground=[("disabled", p["disabled_fg"])],
                   bordercolor=[("focus", focus)],
                   lightcolor=[("focus", focus)],
                   darkcolor=[("focus", focus)])

        # Slim scrollbar: just a trough and a thumb, no arrows.
        st.layout("Modern.Vertical.TScrollbar", [
            ("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                ("Vertical.Scrollbar.thumb",
                 {"expand": "1", "sticky": "nswe"})]})])
        st.configure("Modern.Vertical.TScrollbar", background=p["border"],
                     troughcolor=p["bg"], bordercolor=p["bg"],
                     lightcolor=p["border"], darkcolor=p["border"],
                     gripcount=0, width=px(10), relief="flat")
        st.map("Modern.Vertical.TScrollbar",
               background=[("pressed", p["muted"]), ("active", p["muted"])],
               lightcolor=[("pressed", p["muted"]), ("active", p["muted"])],
               darkcolor=[("pressed", p["muted"]), ("active", p["muted"])])

        st.configure("Accent.Horizontal.TProgressbar",
                     background=p["accent"], troughcolor=p["border"],
                     bordercolor=p["footer"], lightcolor=p["accent"],
                     darkcolor=p["accent"], thickness=px(4))

    # -- the three areas -----------------------------------------------------

    def _build_header(self, main, waiting_more: int) -> None:
        ttk = self.ttk
        px = self._px
        form = self.form
        header = ttk.Frame(main, style="Page.TFrame",
                           padding=(px(24), px(20), px(24 + 16), px(4)))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)

        ttk.Label(header, text="Name speakers", style="Title.TLabel").grid(
            row=0, column=0, sticky="w")
        ttk.Label(header, text=self._subtitle(), style="Muted.TLabel").grid(
            row=1, column=0, sticky="w", pady=(2, 12))

        # A soft info banner: a 1px edge frame around a tinted frame.
        edge = ttk.Frame(header, style="BannerEdge.TFrame", padding=1)
        edge.grid(row=2, column=0, sticky="ew")
        edge.columnconfigure(0, weight=1)
        banner = ttk.Frame(edge, style="Banner.TFrame",
                           padding=(px(14), px(10)))
        banner.grid(row=0, column=0, sticky="ew")
        banner.columnconfigure(0, weight=1)

        lines = ["Type a name for each voice, or leave the box empty to keep "
                 "\"Speaker N\"."]
        if waiting_more > 0:
            lines.append(f"{waiting_more} more meeting"
                         f"{'s are' if waiting_more != 1 else ' is'} "
                         "also waiting for names.")
        if form.hints:
            lines.append("The speakers were renumbered since you last named "
                         "them, so the old names were not applied. Old names, "
                         "as a hint: " + "; ".join(form.hints))
        for i, text in enumerate(lines):
            lab = ttk.Label(banner, text=text, style="Banner.TLabel",
                            justify="left")
            lab.grid(row=i, column=0, sticky="w", pady=(0 if i == 0 else 4, 0))
            self._wrap_labels.append(lab)

    def _subtitle(self) -> str:
        """Meeting title (or folder name) and start date, for the header."""
        manifest = self.form.manifest or {}
        name = manifest.get("title") or self.form.session_dir.name
        when = ""
        started = manifest.get("started")
        if started:
            try:
                from datetime import datetime
                when = datetime.fromisoformat(str(started)).strftime(
                    "%d %b %Y, %H:%M")
            except ValueError:
                when = ""
        return f"{name}  ·  {when}" if when else str(name)

    def _build_list(self, main) -> None:
        tk, ttk = self.tk, self.ttk
        px = self._px
        holder = ttk.Frame(main, style="Page.TFrame")
        holder.grid(row=1, column=0, sticky="nsew", pady=(px(10), 0))
        holder.columnconfigure(0, weight=1)
        holder.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(holder, highlightthickness=0, borderwidth=0,
                                background=self.pal["bg"])
        scrollbar = ttk.Scrollbar(holder, orient="vertical",
                                  style="Modern.Vertical.TScrollbar",
                                  command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, px(4)))
        self.inner = ttk.Frame(self.canvas, style="Page.TFrame")
        self.inner.columnconfigure(0, weight=1)
        self._window_id = self.canvas.create_window(
            (0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.root.bind_all("<MouseWheel>", self._on_mousewheel)

        self.vars: dict[str, tk.StringVar] = {}
        self.entries: dict[str, ttk.Entry] = {}
        self.error_labels: dict[str, ttk.Label] = {}
        self.play_buttons: dict[str, ttk.Button] = {}
        for i, row in enumerate(self.form.rows):
            self._build_row(i, row)

    def _build_footer(self, main) -> None:
        tk, ttk = self.tk, self.ttk
        px = self._px
        ttk.Frame(main, style="Border.TFrame", height=1).grid(
            row=2, column=0, sticky="ew")
        footer = ttk.Frame(main, style="Footer.TFrame",
                           padding=(px(24), px(14), px(24 + 16), px(14)))
        footer.grid(row=3, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)

        left = ttk.Frame(footer, style="Footer.TFrame")
        left.grid(row=0, column=0, sticky="ew", padx=(0, px(16)))
        left.columnconfigure(0, weight=1)
        self.status = tk.StringVar(value="")
        self.status_label = ttk.Label(left, textvariable=self.status,
                                      style="Status.TLabel", justify="left")
        self.status_label.grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(
            left, mode="indeterminate",
            style="Accent.Horizontal.TProgressbar")
        self.progress.grid(row=1, column=0, sticky="ew", pady=(px(6), 0))
        self.progress.grid_remove()           # shown only while saving

        self.buttons = ttk.Frame(footer, style="Footer.TFrame")
        self.buttons.grid(row=0, column=1, sticky="e")
        self.open_btn = ttk.Button(self.buttons, text="Open note",
                                   style="Accent.TButton",
                                   command=self.on_open_note)
        self.cancel_btn = ttk.Button(self.buttons, text="Cancel",
                                     style="Secondary.TButton",
                                     command=self.on_cancel)
        self.save_btn = ttk.Button(self.buttons, text="Save names",
                                   style="Accent.TButton",
                                   command=self.on_save)
        self.open_btn.grid(row=0, column=0, padx=(0, px(8)))
        self.open_btn.grid_remove()           # shown after a successful save
        self.cancel_btn.grid(row=0, column=1, padx=(0, px(8)))
        self.save_btn.grid(row=0, column=2)

    # -- building one speaker row ----------------------------------------------

    def _build_row(self, index: int, row) -> None:
        tk, ttk = self.tk, self.ttk
        px = self._px
        p = self.pal
        # Outer 1px frame in the border colour, inner frame in the card colour.
        edge = ttk.Frame(self.inner, style="Border.TFrame", padding=1)
        edge.grid(row=index, column=0, sticky="ew", padx=px(24),
                  pady=(0, px(12)))
        edge.columnconfigure(0, weight=1)
        card = ttk.Frame(edge, style="Card.TFrame", padding=px(16))
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(1, weight=1)

        # Avatar: a coloured circle holding the speaker's number.
        size = px(42)
        match = re.search(r"\d+", row.shown)
        number = match.group(0) if match else str(index + 1)
        avatar = tk.Canvas(card, width=size, height=size, borderwidth=0,
                           highlightthickness=0, background=p["surface"])
        avatar.create_oval(1, 1, size - 1, size - 1, width=0,
                           fill=AVATAR_COLORS[index % len(AVATAR_COLORS)])
        avatar.create_text(size / 2, size / 2, text=number, fill="#ffffff",
                           font=self.font_avatar)
        avatar.grid(row=0, column=0, rowspan=2, sticky="n",
                    padx=(0, px(12)))

        ttk.Label(card, text=row.shown, style="CardName.TLabel").grid(
            row=0, column=1, sticky="sw")
        ttk.Label(card, text=row.details, style="CardMuted.TLabel").grid(
            row=1, column=1, sticky="nw")

        if row.clip is None:
            play = ttk.Button(card, text="No clip", state="disabled",
                              style="Play.TButton")
        else:
            play = ttk.Button(card, text="▶  Play", style="Play.TButton",
                              command=lambda lb=row.label: self.form.play(lb))
        play.grid(row=0, column=2, rowspan=2, padx=(px(12), 0), sticky="ne")
        self.play_buttons[row.label] = play

        next_row = 2
        if row.quote:
            qf = ttk.Frame(card, style="Card.TFrame")
            qf.grid(row=next_row, column=0, columnspan=3, sticky="ew",
                    pady=(px(12), 0))
            qf.columnconfigure(1, weight=1)
            bar = tk.Canvas(qf, width=px(3), height=1, borderwidth=0,
                            highlightthickness=0, background=p["accent"])
            bar.grid(row=0, column=0, sticky="ns", padx=(0, px(10)))
            quote = ttk.Label(qf, text=f"“{row.quote}”",
                              style="Quote.TLabel", justify="left")
            quote.grid(row=0, column=1, sticky="w")
            self._quote_labels.append(quote)
            next_row += 1

        ttk.Label(card, text=f"Name (leave empty to keep {row.shown})",
                  style="CardMuted.TLabel").grid(
            row=next_row, column=0, columnspan=3, sticky="w",
            pady=(px(14), px(4)))
        var = tk.StringVar(value=row.current or "")
        entry = ttk.Entry(card, textvariable=var, style="Modern.TEntry")
        entry.grid(row=next_row + 1, column=0, columnspan=3, sticky="ew")
        entry.bind("<Return>", lambda e, i=index: self._next_entry(i))
        self.vars[row.label] = var
        self.entries[row.label] = entry

        error = ttk.Label(card, text="", style="Error.TLabel", justify="left")
        error.grid(row=next_row + 2, column=0, columnspan=3, sticky="w",
                   pady=(px(4), 0))
        error.grid_remove()                  # no blank gap while empty
        self.error_labels[row.label] = error
        self._quote_labels.append(error)

    def _set_error(self, label: str, text: str) -> None:
        """Show or hide one speaker's error text (hidden = takes no space)."""
        widget = self.error_labels[label]
        widget.configure(text=text)
        if text:
            widget.grid()
        else:
            widget.grid_remove()
        self.entries[label].configure(
            style="Invalid.TEntry" if text else "Modern.TEntry")

    # -- layout helpers ------------------------------------------------------

    def _on_inner_configure(self, event=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._window_id, width=event.width)
        # card margins + border + padding + bar/avatar space
        wrap = max(200, event.width - self._px(48 + 2 + 32 + 20))
        for label in self._quote_labels:
            label.configure(wraplength=wrap)

    def _on_main_configure(self, event) -> None:
        wrap = max(200, event.width - self._px(48 + 28))
        for label in self._wrap_labels:
            label.configure(wraplength=wrap)
        side = self.buttons.winfo_reqwidth() + self._px(48 + 16)
        self.status_label.configure(wraplength=max(160, event.width - side))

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
        self.status_label.configure(
            foreground=self.pal["error" if error else "muted"])

    # -- the buttons -----------------------------------------------------------

    def on_save(self) -> bool:
        """Check the names; if all are fine, start saving. False if refused."""
        if self.form.busy or not self._editing:
            return False
        typed = {label: var.get() for label, var in self.vars.items()}
        names, errors = self.form.validate(typed)
        for label in self.error_labels:
            self._set_error(label, errors.get(label, ""))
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
            # "Open note" is now the main button; Save turns into "Close".
            self.save_btn.configure(text="Close", command=self.on_cancel,
                                    style="Secondary.TButton",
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
                                style="Accent.TButton", state="normal")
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
