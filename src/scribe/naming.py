"""`scribe name-speakers`: give the remote "Speaker N" voices real names.

Why this exists: after a meeting the note says "Speaker 1", "Speaker 2". The
user plays a short voice clip of each one, types a name, and we rebuild the
transcript and note with those names (the summary is regenerated, because the
model paraphrases labels and a plain text swap would miss them).

Everything that talks to the user (ask / out / player) is passed in, so the
tests need no console and no sound card. All messages are plain English.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .clips import clip_path, delete_clips, sweep_old_clips
from .config import Config
from .pipeline import PipelineError, _set_status, rebuild_note_locked
from .proclock import SessionBusy, session_lock
from .session import MANIFEST_NAME, load_manifest
from .speakers import (
    MAX_NAME_LEN, SpeakerMap, clean_name, display_label, names_fp, parse_set,
    strip_invisible,
)

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_BAD_INPUT = 2
EXIT_INTERRUPTED = 130   # the usual exit code for "stopped with Ctrl+C"


# -- finding sessions that still need names ---------------------------------

def needs_rebuild(manifest: dict) -> bool:
    """True if names were saved but the note does not show them yet.

    Names are saved BEFORE the (slow) note rebuild. If the rebuild fails or
    the program is killed, the note still says "Speaker N". The note records
    a fingerprint of the names it was written with, so a mismatch means the
    note is out of date.
    """
    return bool(manifest.get("speakers_named_at")) and (
        names_fp(manifest.get("speaker_names") or {})
        != manifest.get("note_speaker_names_fp"))


def _is_waiting(manifest: dict) -> bool:
    """The one rule for "this meeting still needs naming work"."""
    return bool(manifest.get("diarization_status") == "ok"
                and manifest.get("speakers")
                and (not manifest.get("speakers_named_at")
                     or needs_rebuild(manifest)))


def unnamed_speaker_count(folder: Path) -> int:
    """How many speakers in this meeting still have no saved name.

    0 if the manifest is missing or unreadable, or the meeting is not waiting
    for names (see _is_waiting). Used for the "N speakers to name" hint.
    """
    try:
        manifest = load_manifest(Path(folder) / MANIFEST_NAME)
    except (OSError, ValueError):
        return 0
    if not _is_waiting(manifest):
        return 0
    names = manifest.get("speaker_names") or {}
    return sum(1 for label in manifest["speakers"] if label not in names)


def find_unnamed_sessions(raw_root: Path) -> list[Path]:
    """Sessions that still need naming work, newest first.

    A session counts when Azure gave speaker labels (diarization "ok"), at
    least one speaker was found, and EITHER the user has not pressed Save yet
    OR they did but the note was never rebuilt with the names (see
    needs_rebuild). A manifest that cannot be read is skipped without a fuss:
    this list is only a convenience for `status` and for picking a default
    folder.
    """
    raw_root = Path(raw_root)
    if not raw_root.is_dir():
        return []
    found: list[Path] = []
    # Folder names start with the start time, so reverse name order = newest.
    for folder in sorted(raw_root.iterdir(), reverse=True):
        try:
            manifest_path = folder / MANIFEST_NAME
            if not folder.is_dir() or not manifest_path.is_file():
                continue
            manifest = load_manifest(manifest_path)
            if _is_waiting(manifest):
                found.append(folder)
        except Exception:  # noqa: BLE001 - a bad folder must not hide the rest
            continue
    return found


# -- small helpers ----------------------------------------------------------

def _talk_text(seconds: float) -> str:
    total = int(round(float(seconds)))
    minutes, secs = divmod(total, 60)
    return f"{minutes} min {secs} s" if minutes else f"{secs} s"


def _heard_text(iso: str | None) -> str:
    """Local clock time the speaker was first heard, e.g. '09:41'."""
    try:
        when = datetime.fromisoformat(iso)
        if when.tzinfo is not None:
            when = when.astimezone()   # show the user's own clock, not UTC
        return when.strftime("%H:%M")
    except (TypeError, ValueError):
        return "?"


def play_clip(path: Path) -> None:
    """Play a WAV without blocking. winsound is imported here, not at the top,
    so this module still imports on systems that do not have it."""
    import winsound

    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)


def stop_playback() -> None:
    """Stop any clip still playing. The player is asynchronous, so the last
    clip may still hold its file open, and Windows refuses to delete a file
    that is in use."""
    import winsound

    winsound.PlaySound(None, 0)


# Old private names, kept so nothing that still uses them breaks.
_default_player = play_clip
_default_stop = stop_playback


def why_invalid(raw: str) -> str:
    """Explain in plain English why clean_name refused this text."""
    # Same invisible-character removal as clean_name, so the message matches.
    text = strip_invisible(raw or "").strip()
    if not text:
        return "That name is empty."
    if len(text) > MAX_NAME_LEN:
        return f"That name is too long (the limit is {MAX_NAME_LEN} characters)."
    if text.lower() in ("me", "others"):
        return "\"Me\" and \"Others\" are used by the note already. Pick another name."
    return ("That name has a character that is not allowed "
            "(* [ ] # ` or a hidden control character).")


_why_invalid = why_invalid   # old private name, kept as an alias


def validate_name(raw: str) -> tuple[str | None, str | None]:
    """Check a typed name. Returns (clean name, None) or (None, error message).

    One place for this rule, so the terminal and the window accept and refuse
    exactly the same names with exactly the same wording.
    """
    name = clean_name(raw)
    if name is None:
        return None, why_invalid(raw)
    return name, None


# -- UI-free building blocks (shared by the terminal and the window) ----------

@dataclass
class SpeakerRow:
    """Everything a screen needs to show one remote speaker."""
    label: str            # internal label, e.g. "S1"
    shown: str            # what the user sees, e.g. "Speaker 1"
    details: str          # "talked 3 min 12 s, first heard 09:41"
    quote: str            # a short line they said, or ""
    clip: Path | None     # the voice clip, or None if there is none to play
    current: str | None   # the name saved earlier, or None


def speaker_rows(session_dir: Path, manifest: dict) -> list[SpeakerRow]:
    """One row per speaker, in label order (S2 before S10)."""
    speakers = manifest.get("speakers") or {}
    names = manifest.get("speaker_names") or {}
    rows: list[SpeakerRow] = []
    for label in sorted(speakers, key=_label_order):
        info = speakers[label] if isinstance(speakers[label], dict) else {}
        # A clip only counts if the manifest lists one AND the file exists.
        clip = clip_path(session_dir, label) if info.get("sample") else None
        if clip is not None and not clip.is_file():
            clip = None
        rows.append(SpeakerRow(
            label=label,
            shown=display_label(label),
            details=(f"talked {_talk_text(info.get('talk_s', 0))}, "
                     f"first heard {_heard_text(info.get('first_heard'))}"),
            quote=str(info["quote"]) if info.get("quote") else "",
            clip=clip,
            current=names.get(label),
        ))
    return rows


def stale_hints(manifest: dict) -> list[str]:
    """Old names from before the speakers were renumbered, as hint lines.

    No indentation here: each screen decides how to lay the lines out.
    """
    stale = manifest.get("speaker_names_stale") or {}
    return [f"{display_label(label)} was \"{name}\""
            for label, name in sorted(stale.items())]


def check_nameable(manifest: dict) -> str | None:
    """None if this meeting can be named, otherwise the reason it cannot."""
    if manifest.get("status") not in ("done", "partial"):
        return ("This meeting is still being recorded or processed. "
                "Try again when it has finished.")
    diar = manifest.get("diarization_status")
    if diar == "off":
        return ("Speaker labels were switched off when this meeting was "
                "processed, so there is nobody to name.")
    if diar == "failed":
        return ("Azure did not return speaker labels for this meeting, "
                "so there is nobody to name.")
    if not (manifest.get("speakers") or {}):
        return "No remote speakers were found in this meeting."
    return None


class _Stop(Exception):
    """The user pressed Ctrl+C or the input ended."""


# -- the interactive questions ------------------------------------------------

def _ask_one(row: SpeakerRow, play: bool, ask, out, play_fn) -> str | None:
    """Ask for one speaker's name. Returns a name, or None for "no name"."""
    shown = row.shown
    current = row.current
    out("")
    out(f"{shown} - {row.details}")
    if row.quote:
        out(f"  \"{row.quote}\"")

    can_play = bool(play and row.clip is not None)

    def replay() -> None:
        if can_play:
            play_fn(row.clip)

    replay()
    keep_text = f"keep \"{current or shown}\""
    prompt = f"Name for {shown} (Enter = play again, - = {keep_text}): "
    warned_no_clip = False
    while True:
        try:
            answer = ask(prompt)
        except (KeyboardInterrupt, EOFError):
            raise _Stop() from None
        # Remove invisible characters first: text piped in from PowerShell
        # starts with a hidden byte-order mark, which would hide a "-".
        answer = strip_invisible(answer).strip()
        if answer == "-":
            return current
        if answer == "":
            if can_play:
                replay()
                continue
            if not warned_no_clip:
                out("No voice clip for this speaker." if play
                    else "Playback is switched off, so there is nothing to play.")
                warned_no_clip = True
                continue
            return current   # second Enter with nothing to play = keep
        name, error = validate_name(answer)
        if error:
            out(error)
            continue
        return name


def _summary_line(label: str, name: str | None) -> str:
    shown = display_label(label)
    return (f"  {shown} -> {name}" if name
            else f"  {shown} -> (keeps \"{shown}\")")


# -- saving and rebuilding ---------------------------------------------------

@dataclass
class SaveOutcome:
    """What happened when we saved. `code` is the program's exit code."""
    code: int
    note_path: Path | None = None           # the note, if it was rebuilt
    replaced_in_place: bool | None = None   # False = saved as a new note
    rebuilt: bool = False                   # did we write a new note at all


def save_names(session_dir: Path, cfg: Config, manifest: dict,
               names: dict[str, str], out,
               stop: Callable[[], None] | None = None) -> SaveOutcome:
    """Store the names, delete the clips, then rebuild the note if needed.

    `stop` halts any clip still playing. It is called FIRST, here, so every
    screen gets "stop the sound before deleting the clip files" for free
    (Windows refuses to delete a file that is still playing).
    """
    if stop is not None:
        try:
            stop()
        except Exception:  # noqa: BLE001 - failing to stop must not block saving
            pass
    manifest["speaker_names"] = dict(names)
    manifest["speakers_named_at"] = datetime.now().isoformat(timespec="seconds")
    manifest.pop("speaker_names_stale", None)
    for info in (manifest.get("speakers") or {}).values():
        if isinstance(info, dict):
            info["sample"] = None
    # Manifest first: if we crash before deleting the clips, nothing is lost
    # (the sweep removes leftovers). The other order could leave a manifest
    # that still points at clips we already deleted.
    try:
        _set_status(session_dir, manifest, manifest.get("status") or "done")
    except OSError as exc:
        out(f"Could not save the names: {exc}")
        return SaveOutcome(EXIT_FAIL)
    delete_clips(session_dir)
    if names:
        out("Names saved. The voice clips have been deleted.")
    else:
        out("Saved. All speakers keep their \"Speaker N\" labels. "
            "The voice clips have been deleted.")

    if names_fp(names) == manifest.get("note_speaker_names_fp"):
        out("Names unchanged; the note is already up to date.")
        return SaveOutcome(EXIT_OK)

    out("Rebuilding the transcript and note (this writes a new summary, "
        "so it may take a minute)...")
    try:
        result = rebuild_note_locked(session_dir, cfg, manifest)
    except Exception as exc:  # noqa: BLE001 - PipelineError, network, summariser...
        log.warning("Rebuild after naming failed: %s", exc)
        out(f"Names saved, but the note could not be updated: {exc}. "
            f"Run `scribe name-speakers {session_dir}` again to finish, "
            "or use \"Name speakers\" in the tray menu.")
        return SaveOutcome(EXIT_FAIL)
    if result.replaced_in_place:
        out(f"Note updated: {result.note_path}")
    else:
        out("You had edited the note in Obsidian, so the renamed version was "
            f"saved as a new note: {result.note_path}")
    return SaveOutcome(EXIT_OK, result.note_path, bool(result.replaced_in_place),
                       True)


def _save_and_rebuild(session_dir: Path, cfg: Config, manifest: dict,
                      names: dict[str, str], out) -> int:
    """Old entry point: same as save_names, but returns only the exit code."""
    return save_names(session_dir, cfg, manifest, names, out).code


# -- the command -----------------------------------------------------------

def run(session_dir: Path, cfg: Config, set_items: list[str] | None = None,
        play: bool = True, ask: Callable[[str], str] = input,
        out: Callable[[str], None] = print,
        player: Callable[[Path], None] | None = None,
        stop: Callable[[], None] | None = None) -> int:
    """Name the speakers of one meeting. Returns the program's exit code."""
    session_dir = Path(session_dir)

    # Housekeeping first and never fatal: delete old unused voice clips.
    try:
        sweep_old_clips(session_dir.parent)
    except Exception as exc:  # noqa: BLE001
        log.warning("Clip sweep failed: %s", exc)

    if not (session_dir / MANIFEST_NAME).is_file():
        out(f"No meeting found at {session_dir} (there is no {MANIFEST_NAME}).")
        return EXIT_FAIL

    try:
        with session_lock(session_dir):
            # Read the manifest inside the lock so it cannot change under us.
            try:
                manifest = load_manifest(session_dir / MANIFEST_NAME)
            except (OSError, ValueError) as exc:
                out(f"Could not read {MANIFEST_NAME}: {exc}")
                return EXIT_FAIL
            return _run_locked(session_dir, cfg, manifest, set_items, play,
                               ask, out, player, stop)
    except SessionBusy:
        out("This meeting is being processed right now. Try again in a minute.")
        return EXIT_FAIL


def _run_locked(session_dir, cfg, manifest, set_items, play, ask, out,
                player, stop=None) -> int:
    refusal = check_nameable(manifest)
    if refusal:
        out(refusal)
        return EXIT_FAIL

    current = dict(manifest.get("speaker_names") or {})
    hints = stale_hints(manifest)
    if hints:
        out("The speakers were renumbered since you last named them, so the "
            "old names were not applied. Old names, as a hint:")
        for line in hints:
            out(f"  {line}")

    # --set mode: no questions, no sound, no confirmation.
    if set_items:
        try:
            smap = SpeakerMap.from_dict(manifest.get("speaker_map") or {})
            parsed = parse_set(set_items, smap)
        except ValueError as exc:
            out(str(exc))
            return EXIT_BAD_INPUT
        current.update(parsed)
        return _save_and_rebuild(session_dir, cfg, manifest, current, out)

    player_failed = False

    def safe_player(path: Path) -> None:
        # A broken sound device must never stop the user from naming people.
        nonlocal player_failed
        try:
            (player or play_clip)(path)
        except Exception as exc:  # noqa: BLE001
            if not player_failed:
                player_failed = True
                out(f"Could not play the clip ({exc}); you can still type a name.")

    def stop_playing() -> None:
        # Errors are ignored: failing to stop a sound must never block saving.
        try:
            (stop or stop_playback)()
        except Exception:  # noqa: BLE001
            pass

    out(f"Naming the speakers in {session_dir.name}.")
    out("Type a name for each voice, or - to leave it as it is.")
    chosen: dict[str, str | None] = {}
    saving = False
    try:
        for row in speaker_rows(session_dir, manifest):
            chosen[row.label] = _ask_one(row, play, ask, out, safe_player)
        out("")
        out("Here is what will be saved:")
        for label, name in chosen.items():
            out(_summary_line(label, name))
        try:
            answer = ask("Save these names? [Y/n] ")
        except (KeyboardInterrupt, EOFError):
            raise _Stop() from None
        if strip_invisible(answer).strip().lower() in ("n", "no"):
            out("Nothing saved.")
            return EXIT_OK
        saving = True
    except _Stop:
        out("")
        out("Nothing saved.")
        return EXIT_INTERRUPTED
    finally:
        # On "n", Ctrl+C or an error we stop the sound here. On save,
        # save_names stops it itself, as its very first step.
        if not saving:
            stop_playing()

    names = {label: name for label, name in chosen.items() if name}
    return save_names(session_dir, cfg, manifest, names, out,
                      stop=stop_playing).code


def _label_order(label: str) -> tuple[int, str]:
    """Sort S2 before S10: by the number, falling back to the text."""
    tail = label[1:]
    return (int(tail), label) if tail.isdigit() else (10**9, label)
