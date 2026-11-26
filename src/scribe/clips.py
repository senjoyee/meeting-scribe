"""Short voice clips of each remote speaker, so the user can recognise them.

Why this exists: when the user names "Speaker 2", they need to HEAR who it is.
We cut about 8 seconds of that speaker out of the window WAV that is already
on disk, play it, and delete it again afterwards (it is a voice recording,
so we do not keep it longer than needed).

Clips live in `<session>/speakers/<label>.wav`. Stdlib only, no network.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import wave
from pathlib import Path

from .fsutil import replace_with_retry
from .merger import Utterance
from .proclock import is_locked
from .speakers import make_key

log = logging.getLogger(__name__)

CLIP_MAX_S = 8.0       # long enough to recognise a voice, short enough to be quick
CLIP_MIN_S = 0.5       # anything shorter is just a "yeah" and is useless
CLIPS_DIRNAME = "speakers"
SWEEP_DAYS = 14        # unnamed speakers' clips are kept this long, then deleted

_TMP_SUFFIX = ".tmp"


def pick_clip(utterances: list[Utterance], keys: list[str]) -> Utterance | None:
    """Choose the best phrase to play for one speaker.

    Longest phrase wins (more voice to recognise). On a tie the earliest
    start wins, so the choice is stable between runs. Only remote ("sys")
    phrases that still know which window WAV and offset they came from can
    be cut, so the rest are ignored.
    """
    wanted = set(keys)
    best: Utterance | None = None
    for u in utterances:
        if u.stream != "sys" or u.window is None or u.offset_ms is None:
            continue
        if make_key(u) not in wanted:
            continue
        if u.duration_s < CLIP_MIN_S:
            continue
        if (best is None or u.duration_s > best.duration_s
                or (u.duration_s == best.duration_s and u.start < best.start)):
            best = u
    return best


def clip_path(session_dir: Path, label: str) -> Path:
    return Path(session_dir) / CLIPS_DIRNAME / f"{label}.wav"


def write_clip(session_dir: Path, utt: Utterance, label: str) -> Path | None:
    """Cut the phrase out of its window WAV into speakers/<label>.wav.

    Returns the clip path, or None (with a warning, never an exception) if
    the source WAV is gone (deleted when keep_audio is off), unreadable, or
    the clip would be too short to be useful.
    """
    session_dir = Path(session_dir)
    src_path = (session_dir / "segments_speech"
                / f"sys_win_{utt.window:04d}.wav")
    out = clip_path(session_dir, label)
    # Unique temp name (process + thread), same folder so the rename is atomic.
    tmp = out.with_name(
        f"{out.name}.{os.getpid()}.{threading.get_ident()}{_TMP_SUFFIX}")
    try:
        if not src_path.is_file():
            log.warning("Clip source missing: %s", src_path)
            return None
        with wave.open(str(src_path), "rb") as src:
            rate = src.getframerate()
            total = src.getnframes()
            # Clamp so a bad offset can never make setpos raise.
            start = min(max(0, int(utt.offset_ms * rate / 1000)), total)
            want = int(min(utt.duration_s, CLIP_MAX_S) * rate)
            count = min(want, total - start)
            if count / rate < CLIP_MIN_S:
                log.warning("Clip for %s too short (%d frames)", label, count)
                return None
            src.setpos(start)
            frames = src.readframes(count)
            params = src.getparams()
        out.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(tmp), "wb") as dst:
            dst.setparams(params)  # same rate / width / channels as the source
            dst.writeframes(frames)
        replace_with_retry(tmp, out)
        return out
    except (OSError, EOFError, wave.Error) as exc:
        log.warning("Could not cut clip for %s: %s", label, exc)
        return None
    finally:
        # After a successful rename tmp no longer exists, so this is a no-op.
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def delete_clips(session_dir: Path) -> int:
    """Delete all clips (and stray temp files) of one session.

    Returns how many .wav clips were deleted. A file that cannot be deleted
    is logged and skipped, so one stuck file never blocks the rest.
    """
    folder = Path(session_dir) / CLIPS_DIRNAME
    if not folder.is_dir():
        return 0
    deleted = 0
    for f in list(folder.iterdir()):
        name = f.name.lower()
        is_wav = name.endswith(".wav")
        if not (is_wav or name.endswith(_TMP_SUFFIX)):
            continue
        try:
            f.unlink()
            if is_wav:
                deleted += 1
        except OSError as exc:
            log.warning("Could not delete clip %s: %s", f, exc)
    try:
        folder.rmdir()  # only works if empty, which is what we want
    except OSError:
        pass
    return deleted


def sweep_old_clips(raw_root: Path, days: int = SWEEP_DAYS,
                    now: float | None = None) -> int:
    """Delete clips of sessions whose speakers were never named.

    Looks at each session folder directly under `raw_root` that has a
    speakers/ folder. If the NEWEST file in it is older than `days`, the
    clips are deleted. `now` is an epoch float (like time.time()) so tests
    can pretend it is later. Sessions being processed are skipped. One bad
    session never stops the sweep. Returns the total clips deleted.
    """
    raw_root = Path(raw_root)
    if now is None:
        now = time.time()
    cutoff = now - days * 86400
    total = 0
    try:
        sessions = [p for p in raw_root.iterdir() if p.is_dir()]
    except OSError as exc:
        log.warning("Clip sweep could not list %s: %s", raw_root, exc)
        return 0
    for session in sessions:
        try:
            folder = session / CLIPS_DIRNAME
            if not folder.is_dir():
                continue
            if is_locked(session):
                continue  # being processed right now; try next time
            mtimes = [f.stat().st_mtime for f in folder.iterdir()]
            newest = max(mtimes) if mtimes else folder.stat().st_mtime
            if newest < cutoff:
                total += delete_clips(session)
        except Exception as exc:  # noqa: BLE001 - never let one session stop the sweep
            log.warning("Clip sweep skipped %s: %s", session.name, exc)
    return total
