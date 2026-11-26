"""Write the meeting note into the vault (spec §5.7, §7).

Summary-first: the note's primary content is the summary, decisions, action
items and open questions. The full transcript is an optional appendix,
controlled by `output.include_transcript` (default false).

Notes are written atomically — temp file then rename — so Obsidian never sees
a half-written file appear in the vault and index it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import re
from datetime import datetime
from pathlib import Path

from .fsutil import replace_with_retry
from .merger import Utterance, to_transcript_lines
from .summariser import SECTIONS, extract_sections

log = logging.getLogger(__name__)

# Characters Windows forbids in filenames, plus a few that make paths awkward.
_ILLEGAL = r'<>:"/\\|?*'
_MAX_TITLE_CHARS = 80


def sanitise_title(title: str | None) -> str:
    """Make a title safe for a filename, falling back to 'Meeting' (§5.7)."""
    if not title:
        return "Meeting"
    cleaned = "".join(" " if c in _ILLEGAL else c for c in title)
    # Collapse whitespace and strip characters that upset Windows at the end.
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(". ")
    cleaned = "".join(c for c in cleaned if c.isprintable())
    if len(cleaned) > _MAX_TITLE_CHARS:
        cleaned = cleaned[:_MAX_TITLE_CHARS].rstrip()
    return cleaned or "Meeting"


def note_filename(start: datetime, title: str | None) -> str:
    """`YYYY-MM-DD HHmm <title>.md` per §5.7."""
    return f"{start.strftime('%Y-%m-%d %H%M')} {sanitise_title(title)}.md"


def build_note(
    title: str | None,
    start: datetime,
    end: datetime | None,
    summary_markdown: str,
    utterances: list[Utterance],
    include_transcript: bool,
    warning: str | None = None,
    info: str | None = None,
    speakers: list[str] | None = None,
) -> str:
    """Render the §7 template.

    `warning` is an optional one-line notice shown right under the title. The
    pipeline uses it to flag a note built from incomplete transcription, so
    nobody mistakes a note with a hole in it for the whole meeting.

    `info` is an optional one-line friendly hint (for example "run scribe
    name-speakers"), shown as an Obsidian info box right after the warning, if
    any. A newline in it is flattened to a space so the box stays one line.

    `speakers` is an optional list of speaker names, written as a `speakers:`
    frontmatter line so Obsidian/Dataview can search by who was there. It is
    OUTPUT ONLY: we never read it back. The real names live in session.json,
    so editing this line in the note changes nothing.
    """
    duration_min = (
        (end - start).total_seconds() / 60 if end else 0.0
    )
    display_title = sanitise_title(title)

    lines = [
        "---",
        "type: meeting",
        f"date: {start.date().isoformat()}",
        f"start: {start.strftime('%H:%M')}",
        f"end: {end.strftime('%H:%M') if end else ''}",
        f"duration_min: {duration_min:.0f}",
        "source: meeting-scribe",
        "tags: [meeting]",
    ]
    if speakers:
        # json.dumps gives safe quoting (e.g. a name containing a quote mark);
        # ensure_ascii=False keeps names like "Zoë" readable.
        quoted = ", ".join(json.dumps(n, ensure_ascii=False) for n in speakers)
        lines.append(f"speakers: [{quoted}]")
    lines += [
        "---",
        "",
        f"# {display_title}",
        "",
    ]

    if warning:
        # Obsidian callout syntax: renders as a highlighted warning box.
        lines += [f"> [!warning] {warning}", ""]

    if info:
        # Same callout syntax, but the friendly "info" style.
        flat = info.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
        lines += [f"> [!info] {flat}", ""]

    sections = extract_sections(summary_markdown)
    if "" in sections:
        # The model did not use the expected headings. Insert its output
        # verbatim rather than dropping content on the floor (§5.6 says the
        # summary goes into the note verbatim).
        log.warning("Summary sections could not be parsed; inserting verbatim")
        lines.append(sections[""])
        lines.append("")
    else:
        for name in SECTIONS:
            body = sections.get(name, "").strip()
            lines.append(f"## {name}")
            lines.append("")
            lines.append(body if body else "_None recorded_")
            lines.append("")

    if include_transcript and utterances:
        lines += ["---", "", "## Transcript", ""]
        lines += to_transcript_lines(utterances)
        lines.append("")

    return "\n".join(lines)


def content_sha256(content: str) -> str:
    """Hash of note text, for spotting later edits.

    Hashed as text (not raw bytes) so Windows line-ending translation on
    write cannot make an untouched file look edited.
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def reusable_note(
    folder: Path, previous: str | Path | None, recorded_sha: str | None
) -> Path | None:
    """The earlier note of this session, if it is safe to replace; else None.

    Safe means: it exists, sits inside the output folder, and still has the
    exact content we wrote (so the user has not edited it in Obsidian).
    """
    if not previous:
        return None
    path = Path(previous)
    if not path.is_file():
        return None
    try:
        path.resolve().relative_to(Path(folder).resolve())
    except ValueError:
        log.info("Earlier note %s is outside the output folder; "
                 "not overwriting it", path)
        return None
    if not recorded_sha:
        log.info("No content hash recorded for %s; not overwriting it", path)
        return None
    try:
        current = content_sha256(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if current != recorded_sha:
        log.info("Earlier note %s was edited since it was written; "
                 "keeping it and writing a new note", path)
        return None
    return path


def write_note(
    folder: Path, filename: str, content: str, overwrite: Path | None = None
) -> Path:
    """Write atomically into the vault.

    Normally never overwrites an existing note. The one exception is
    `overwrite`: the pipeline passes the note it wrote for this same session
    last time, so a retry replaces that note instead of leaving a duplicate.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)

    path = folder / filename
    if overwrite is not None and Path(overwrite).is_file():
        # Same session, earlier run: replace that exact file.
        path = Path(overwrite)
    # Re-processing a session should not silently clobber an edited note.
    elif path.exists():
        stem, suffix = path.stem, path.suffix
        n = 2
        while (folder / f"{stem} ({n}){suffix}").exists():
            n += 1
        path = folder / f"{stem} ({n}){suffix}"
        log.info("A note of that name exists; writing %s", path.name)

    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path
