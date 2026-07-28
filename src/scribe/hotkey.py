"""Global hotkey via the Windows API (FR-1).

Uses RegisterHotKey through `ctypes` rather than a package like `keyboard`.
Two reasons: no extra dependency (CLAUDE.md ground rule 2 keeps the list
short), and RegisterHotKey does not need administrator rights, whereas
low-level keyboard hooks often do.

The catch is that RegisterHotKey binds to the *calling thread* and delivers
WM_HOTKEY to that thread's message queue, so registration and the message loop
must live on the same dedicated thread. That is what HotkeyListener owns.
"""

from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes
from typing import Callable

log = logging.getLogger(__name__)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

_MODIFIERS = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN, "super": MOD_WIN,
}

# Virtual-key codes for the keys people actually bind.
_VK = {
    **{chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)},
    **{str(d): ord(str(d)) for d in range(10)},
    "space": 0x20, "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    **{f"f{i}": 0x70 + i - 1 for i in range(1, 13)},
}


class HotkeyError(Exception):
    """The hotkey could not be parsed or registered."""


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+alt+r' -> (modifiers, virtual-key code)."""
    parts = [p.strip().lower() for p in str(spec).split("+") if p.strip()]
    if not parts:
        raise HotkeyError(f"Empty hotkey: {spec!r}")

    modifiers = 0
    key = None
    for part in parts:
        if part in _MODIFIERS:
            modifiers |= _MODIFIERS[part]
        elif part in _VK:
            if key is not None:
                raise HotkeyError(f"More than one non-modifier key in {spec!r}")
            key = _VK[part]
        else:
            raise HotkeyError(f"Unrecognised key {part!r} in hotkey {spec!r}")

    if key is None:
        raise HotkeyError(f"No key given in hotkey {spec!r}")
    if not modifiers:
        raise HotkeyError(
            f"Hotkey {spec!r} has no modifier; a bare key would fire while typing"
        )
    # MOD_NOREPEAT stops a held-down combo firing hundreds of times.
    return modifiers | MOD_NOREPEAT, key


class HotkeyListener:
    """Registers one global hotkey and calls `callback` when it fires."""

    def __init__(self, spec: str, callback: Callable[[], None]):
        self.spec = spec
        self.callback = callback
        self.modifiers, self.vk = parse_hotkey(spec)
        self.error: str | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()

    def start(self, timeout: float = 5.0) -> bool:
        self._thread = threading.Thread(
            target=self._run, name="hotkey-listener", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=timeout)
        return self.error is None

    def stop(self) -> None:
        if self._thread_id:
            # Posting WM_QUIT breaks the message loop so the thread can exit.
            ctypes.windll.user32.PostThreadMessageW(
                self._thread_id, WM_QUIT, 0, 0
            )
        if self._thread:
            self._thread.join(timeout=3)

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        hotkey_id = 1

        if not user32.RegisterHotKey(None, hotkey_id, self.modifiers, self.vk):
            # Almost always means another application already owns the combo.
            self.error = (
                f"Could not register hotkey {self.spec!r} - another application "
                "is probably using it."
            )
            log.warning("%s", self.error)
            self._ready.set()
            return

        log.info("Global hotkey registered: %s", self.spec)
        self._ready.set()
        try:
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    try:
                        self.callback()
                    except Exception:  # noqa: BLE001
                        log.exception("Hotkey callback failed")
        finally:
            user32.UnregisterHotKey(None, hotkey_id)
            log.debug("Hotkey unregistered")
