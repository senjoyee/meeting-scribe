"""Run a recorded session through the pipeline (spec §9, milestone v0.2).

    chunk -> transcribe -> merge -> Markdown transcript

Every stage is resumable (ground rule 4). Segments and their transcription
results live on disk beside the raw audio, so re-running `scribe process` on a
session that failed halfway re-uploads only what did not succeed. Raw audio is
never deleted here — that is v0.3's `keep_audio` handling, and §5 is explicit
that audio survives until transcription has succeeded.
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from . import costlog
from .chunker import Segment, build_segments
from .config import Config
from .merger import merge, to_transcript_lines, utterances_from_results
from .note_writer import build_note, note_filename, write_note
from .session import MANIFEST_NAME, load_manifest
from .summariser import summarise
from .transcriber import (
    AzureConfig,
    cache_path,
    estimate_minutes,
    transcribe_all,
)

log = logging.getLogger(__name__)

STREAMS = ("sys", "mic")


class PipelineError(Exception):
    """The session cannot be processed."""


def process_session(session_dir: Path, cfg: Config) -> Path:
    """Process one session folder. Returns the transcript path."""
    session_dir = Path(session_dir)
    manifest_path = session_dir / MANIFEST_NAME
    if not manifest_path.exists():
        raise PipelineError(f"No {MANIFEST_NAME} in {session_dir}")

    manifest = load_manifest(manifest_path)

    # Another implementation of this project (C:\GenAI\meeting-scribe-02)
    # records into the same %LOCALAPPDATA%\MeetingScribe\raw folder with an
    # incompatible manifest schema. Say so plainly rather than failing later
    # with a confusing "no audio chunks" error.
    if "streams" not in manifest and "chunk_files" in manifest:
        raise PipelineError(
            f"{session_dir.name} was recorded by a different Meeting Scribe "
            "implementation (its manifest uses 'chunk_files' rather than "
            "'streams'), so this pipeline cannot process it. Process it with "
            "the tool that recorded it, or delete the session."
        )

    status = manifest.get("status")
    if status == "recording":
        log.warning(
            "Session status is 'recording' - it may still be in progress, or "
            "was never stopped cleanly. Processing what is on disk."
        )

    pipe = cfg.pipeline or {}
    az = AzureConfig.from_config(cfg)

    # -- 1. chunk -------------------------------------------------------
    segments_dir = session_dir / "segments"
    all_segments: list[Segment] = []
    for stream in STREAMS:
        all_segments += build_segments(
            session_dir,
            manifest,
            stream,
            segments_dir,
            max_minutes=float(pipe.get("segment_max_minutes", 10)),
            max_mb=float(pipe.get("segment_max_mb", 20)),
        )

    if not all_segments:
        raise PipelineError(f"No audio chunks found in {session_dir}")

    billable = estimate_minutes(all_segments)
    # NFR-5: log billable minutes so monthly spend stays predictable.
    log.info("Prepared %d segment(s); %.1f billable minute(s) to transcribe",
             len(all_segments), billable)

    # -- 2. transcribe --------------------------------------------------
    _set_status(session_dir, manifest, "transcribing")
    results = transcribe_all(
        all_segments, az, workers=int(pipe.get("parallel_uploads", 4))
    )
    if not results:
        raise PipelineError(
            "Nothing was transcribed - every segment was silent or failed."
        )

    # -- 3. merge -------------------------------------------------------
    utterances = merge(utterances_from_results(all_segments, results))
    if not utterances:
        raise PipelineError("Transcription produced no usable text.")

    # -- 4. transcript (kept beside the audio for debugging) -------------
    transcript_path = write_transcript(session_dir, manifest, utterances, billable)
    log.info("Transcript written: %s", transcript_path)

    done = sum(1 for s in all_segments if cache_path(s).exists())
    log.info("%d/%d segment(s) transcribed, %.1f billable minute(s)",
             done, len([s for s in all_segments if not s.is_silent]), billable)

    # -- 5. summarise ---------------------------------------------------
    _set_status(session_dir, manifest, "summarising")
    summary = summarise(utterances, cfg, session_dir)
    if summary.blocks:
        log.info("Summarised via map-reduce over %d block(s)", summary.blocks)

    # -- 6. write the note into the vault --------------------------------
    out = cfg.output or {}
    folder = out.get("folder")
    if not folder or "<" in str(folder):
        raise PipelineError(
            f"output.folder is not set in config.yaml (found {folder!r})."
        )

    started = datetime.fromisoformat(manifest["started"])
    stopped = (
        datetime.fromisoformat(manifest["stopped"]) if manifest.get("stopped") else None
    )
    note = build_note(
        title=manifest.get("title"),
        start=started,
        end=stopped,
        summary_markdown=summary.markdown,
        utterances=utterances,
        include_transcript=bool(out.get("include_transcript", False)),
    )
    note_path = write_note(
        Path(folder), note_filename(started, manifest.get("title")), note
    )

    _set_status(session_dir, manifest, "done")
    log.info("Note written: %s", note_path)

    # NFR-5: one row per meeting so monthly spend is predictable.
    costlog.record(
        session_id=manifest.get("session_id", session_dir.name),
        title=manifest.get("title"),
        meeting_minutes=(
            (stopped - started).total_seconds() / 60 if stopped else 0.0
        ),
        billable_audio_minutes=billable,
        segments_uploaded=len([s for s in all_segments if not s.is_silent]),
        segments_skipped=len([s for s in all_segments if s.is_silent]),
        summary_blocks=summary.blocks,
        usage=summary.usage,
    )

    # -- 7. raw audio retention (FR-10) ----------------------------------
    # Only ever reached after the note exists: the spec is explicit that audio
    # survives until transcription has succeeded.
    _handle_audio_retention(session_dir, out)

    return note_path


def _handle_audio_retention(session_dir: Path, out: dict) -> None:
    """Delete or archive raw audio per config (FR-10)."""
    if out.get("keep_audio", False):
        archive = str(out.get("archive_folder") or "").strip()
        if not archive:
            log.info("keep_audio is true; leaving raw audio in %s", session_dir)
            return
        target = Path(archive) / session_dir.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(session_dir), str(target))
        log.info("Raw audio archived to %s", target)
        return

    removed = 0
    for wav in list(session_dir.glob("*.wav")) + list(
        (session_dir / "segments").glob("*.wav")
    ):
        wav.unlink(missing_ok=True)
        removed += 1
    log.info("keep_audio is false; deleted %d audio file(s). Transcript, "
             "summaries and session.json are kept.", removed)


def write_transcript(
    session_dir: Path, manifest: dict, utterances, billable_minutes: float
) -> Path:
    """Write the v0.2 deliverable: a plain Markdown transcript.

    The full note template (§7) with summary and action items is v0.3; this is
    deliberately just the transcript so the milestone stays testable on its own.
    """
    started = manifest.get("started")
    start_dt = datetime.fromisoformat(started) if started else datetime.now()
    title = manifest.get("title") or "Meeting"

    duration_min = 0.0
    if manifest.get("stopped"):
        duration_min = (
            datetime.fromisoformat(manifest["stopped"]) - start_dt
        ).total_seconds() / 60

    lines = [
        "---",
        "type: meeting-transcript",
        f"date: {start_dt.date().isoformat()}",
        f"start: {start_dt.strftime('%H:%M')}",
        f"duration_min: {duration_min:.0f}",
        f"transcribed_minutes: {billable_minutes:.1f}",
        "source: meeting-scribe",
        "tags: [meeting, transcript]",
        "---",
        "",
        f"# {title}",
        "",
        "## Transcript",
        "",
        *to_transcript_lines(utterances),
        "",
    ]

    out_path = session_dir / "transcript.md"
    tmp = out_path.with_suffix(".md.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, out_path)
    return out_path


def _set_status(session_dir: Path, manifest: dict, status: str) -> None:
    """Update the manifest's status in place, atomically."""
    import json

    manifest["status"] = status
    path = session_dir / MANIFEST_NAME
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False),
                   encoding="utf-8")
    os.replace(tmp, path)


def find_latest_session(raw_root: Path) -> Path | None:
    """Most recent session folder, for `scribe process` with no argument."""
    candidates = [
        d for d in Path(raw_root).iterdir()
        if d.is_dir() and (d / MANIFEST_NAME).exists()
    ] if Path(raw_root).exists() else []
    return max(candidates, key=lambda d: d.name) if candidates else None
