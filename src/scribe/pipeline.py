"""Run a recorded session through the pipeline (spec §9, milestone v0.2).

    chunk -> transcribe -> merge -> Markdown transcript

Every stage is resumable (ground rule 4). Segments and their transcription
results live on disk beside the raw audio, so re-running `scribe process` on a
session that failed halfway re-uploads only what did not succeed.

Raw audio is deleted (or archived) only at the very end, per `keep_audio`
(FR-10), and only when EVERY non-silent segment was transcribed. If some
segments failed, the note is still written, but with a warning, the session
status becomes "partial", and the audio is kept so a retry can fill the gaps.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path

from . import costlog, speech_transcriber
from .chunker import Segment, build_segments
from .config import Config
from .fsutil import replace_with_retry
from .merger import (
    merge, to_transcript_lines, utterances_from_results, utterances_from_speech,
)
from .note_writer import (
    build_note, content_sha256, note_filename, reusable_note, write_note,
)
from .orphans import Orphan, _last_write, find_orphans
from .proclock import LOCK_NAME, SessionBusy, session_lock
from .session import MANIFEST_NAME, load_manifest
from .summariser import summarise
from .windows import plan_windows, write_window
from .transcriber import (
    AzureConfig,
    has_valid_cache,
    estimate_minutes,
    transcribe_all,
)

log = logging.getLogger(__name__)

STREAMS = ("sys", "mic")


class PipelineError(Exception):
    """The session cannot be processed."""


@dataclass
class ProcessResult:
    """What `process_session` did, so callers can tell full from partial."""

    note_path: Path
    failed_segments: int = 0   # non-silent segments with no transcription
    total_segments: int = 0    # non-silent segments overall

    @property
    def complete(self) -> bool:
        return self.failed_segments == 0


def process_session(session_dir: Path, cfg: Config) -> ProcessResult:
    """Process one session folder and return a `ProcessResult`.

    On full success the note is final, the status is "done", a cost row is
    logged and raw audio is handled per `keep_audio`. If some segments failed
    (but not all), the note is written with a warning, the status is "partial",
    and audio is kept; call this again to retry just the failed segments.
    """
    session_dir = Path(session_dir)
    manifest_path = session_dir / MANIFEST_NAME
    if not manifest_path.exists():
        raise PipelineError(f"No {MANIFEST_NAME} in {session_dir}")

    # One job per session at a time. Without this, the tray and a terminal (or
    # a double-clicked Stop) could write the same cache and note files at once.
    try:
        with session_lock(session_dir):
            result = _process_locked(session_dir, cfg, manifest_path)
    except SessionBusy as exc:
        raise PipelineError(str(exc)) from exc

    # -- 7. raw audio retention (FR-10) ----------------------------------
    # Done here, AFTER the lock is released: the lock holds an open handle on
    # processing.lock inside the session folder, and Windows refuses to move
    # a folder that contains an open file (WinError 32). Only a complete run
    # gets here with audio to handle; a partial run must keep its audio.
    if result.complete:
        _handle_audio_retention(session_dir, cfg.output or {})
    return result


def _process_locked(
    session_dir: Path, cfg: Config, manifest_path: Path
) -> ProcessResult:
    """The real work of `process_session`; the caller holds the session lock."""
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
    # Which service transcribes. The whisper path below is unchanged; the
    # Speech path builds long windows instead of ~8-minute segments.
    speech = cfg.transcription.engine == "azure_speech"
    az = None if speech else AzureConfig.from_config(cfg)

    def is_transcribed(seg: Segment) -> bool:
        if speech:
            return speech_transcriber.has_valid_cache(seg, cfg)
        return has_valid_cache(seg, az)

    # -- 1. chunk -------------------------------------------------------
    segments_dir = session_dir / "segments"
    all_segments: list[Segment] = []
    if speech:
        all_segments = _build_speech_windows(session_dir, manifest, cfg)
    else:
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
    if speech:
        # Saved with the status write below, so the session records which
        # engine produced its transcript.
        manifest["transcription"] = {
            "engine": cfg.transcription.engine,
            "diarization": bool(cfg.diarization.enabled),
        }
    _set_status(session_dir, manifest, "transcribing")
    workers = int(pipe.get("parallel_uploads", 4))
    if speech:
        results = speech_transcriber.transcribe_all_speech(
            all_segments, cfg, workers
        )
    else:
        results = transcribe_all(all_segments, az, workers=workers)
    if not results:
        raise PipelineError(
            "Nothing was transcribed - every segment was silent or failed."
        )

    # -- 3. merge -------------------------------------------------------
    if speech:
        raw_utterances = utterances_from_speech(all_segments, results)
        utterances = merge(raw_utterances)
        # Un-merged lines, for the speaker-naming step (Phase 1b).
        write_utterances(session_dir, raw_utterances)
    else:
        utterances = merge(utterances_from_results(all_segments, results))
    if not utterances:
        raise PipelineError("Transcription produced no usable text.")

    # -- 4. transcript (kept beside the audio for debugging) -------------
    transcript_path = write_transcript(session_dir, manifest, utterances, billable)
    log.info("Transcript written: %s", transcript_path)

    # A segment counts as transcribed if we have its result now or cached from
    # an earlier run. Anything else failed and leaves a hole in the transcript.
    to_do = [s for s in all_segments if not s.is_silent]
    failed = [
        s for s in to_do if s.name not in results and not is_transcribed(s)
    ]
    log.info("%d/%d segment(s) transcribed, %.1f billable minute(s)",
             len(to_do) - len(failed), len(to_do), billable)
    if failed:
        log.warning("%d segment(s) could not be transcribed; the note will "
                    "be marked incomplete and audio kept.", len(failed))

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
        warning=(
            f"Incomplete: {len(failed)} of {len(to_do)} audio segments could "
            "not be transcribed. Re-run processing to fill the gaps."
            if failed else None
        ),
    )
    # On a retry, replace the note from the earlier run rather than leaving a
    # near-duplicate "(2)" file beside it.
    # Only if it is still exactly what we wrote: never clobber user edits.
    previous = reusable_note(
        Path(folder), manifest.get("note_path"), manifest.get("note_sha256")
    )
    note_path = write_note(
        Path(folder), note_filename(started, manifest.get("title")), note,
        overwrite=previous,
    )
    log.info("Note written: %s", note_path)
    # Save the path and hash right away, so a crash before the next status
    # write cannot make a retry create a duplicate note.
    manifest["note_path"] = str(note_path)
    manifest["note_sha256"] = content_sha256(note)
    _set_status(session_dir, manifest, manifest.get("status") or "summarising")

    if failed:
        # Not "done": that status hides the session from the retry list, and
        # the audio must survive so the missing segments can be re-uploaded.
        # No cost row either - the retry will log one, avoiding double counts.
        _set_status(session_dir, manifest, "partial")
        return ProcessResult(note_path, len(failed), len(to_do))

    _set_status(session_dir, manifest, "done")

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

    return ProcessResult(note_path, 0, len(to_do))


def _handle_audio_retention(session_dir: Path, out: dict) -> None:
    """Delete or archive raw audio per config (FR-10).

    Only call this once the session lock is released and the note exists: the
    spec is explicit that audio survives until transcription has succeeded.
    """
    # The lock file is just a marker; nobody holds it any more. Remove it so
    # it is not left behind in the archive (or blocking a folder move).
    try:
        (session_dir / LOCK_NAME).unlink(missing_ok=True)
    except OSError:
        log.debug("Could not remove %s", LOCK_NAME)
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
    # segments_speech holds the long upload windows (Speech engine); their
    # .json caches stay, like the segment caches.
    for wav in (list(session_dir.glob("*.wav"))
                + list((session_dir / "segments").glob("*.wav"))
                + list((session_dir / "segments_speech").glob("*.wav"))):
        wav.unlink(missing_ok=True)
        removed += 1
    log.info("keep_audio is false; deleted %d audio file(s). Transcript, "
             "summaries and session.json are kept.", removed)


def _build_speech_windows(
    session_dir: Path, manifest: dict, cfg: Config
) -> list[Segment]:
    """Cut each stream into long upload windows under segments_speech/.

    Windows are rewritten every run (streamed, so memory stays flat). That is
    simple and always matches the manifest; the upload itself is what the
    cache protects. Overlap is 0 for now (a later phase turns it on).
    """
    out_dir = session_dir / "segments_speech"
    window_s = float(cfg.azure_speech.window_minutes) * 60
    windows: list[Segment] = []
    for stream in STREAMS:
        chunks = (manifest.get("streams", {}).get(stream) or {}).get("chunks")
        if not chunks:
            log.info("Stream '%s' has no chunks", stream)
            continue
        for plan in plan_windows(chunks, window_s, 0, stream=stream):
            out = out_dir / f"{stream}_win_{plan.index:04d}.wav"
            windows.append(write_window(session_dir, plan, out))
    return windows


def write_utterances(session_dir: Path, utterances) -> Path:
    """Save the un-merged utterances as utterances.json (atomic)."""
    rows = [
        {
            "start": u.start.isoformat(),
            "end": u.end.isoformat(),
            "speaker": u.speaker,
            "text": u.text,
            "raw_speaker": u.raw_speaker,
            # Where the phrase came from (None -> null for the whisper path).
            "stream": u.stream,
            "window": u.window,
            "offset_ms": u.offset_ms,
            "speaker_key": u.speaker_key,
        }
        for u in utterances
    ]
    path = session_dir / "utterances.json"
    tmp = path.with_suffix(_tmp_suffix(".json"))
    try:
        tmp.write_text(json.dumps(rows, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _tmp_suffix(ext: str = "") -> str:
    """A temp-file suffix unique to this process AND thread.

    Two threads in the tray share one pid, so the pid alone is not enough to
    keep their temp files apart.
    """
    return f"{ext}.{os.getpid()}.{threading.get_ident()}.tmp"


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
    tmp = out_path.with_suffix(_tmp_suffix(".md"))
    try:
        tmp.write_text("\n".join(lines), encoding="utf-8")
        replace_with_retry(tmp, out_path)
    finally:
        # If the rename finally failed, do not leave a stray .tmp behind.
        tmp.unlink(missing_ok=True)
    return out_path


def _set_status(session_dir: Path, manifest: dict, status: str) -> None:
    """Update the manifest's status in place, atomically."""
    import json

    manifest["status"] = status
    path = session_dir / MANIFEST_NAME
    tmp = path.with_suffix(_tmp_suffix())
    try:
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def find_latest_session(raw_root: Path) -> Path | None:
    """Newest session that still needs processing, for `scribe process`.

    Skips finished sessions, ones still recording (recent writes) and ones
    another job is processing right now. Returns None if nothing qualifies;
    pass a folder explicitly to reprocess a finished session.
    """
    for orphan in find_orphans(Path(raw_root)):  # newest first, locked excluded
        if not orphan.looks_active:
            return orphan.path
    return None


def session_looks_active(session_dir: Path) -> bool:
    """True if this folder is a recording that is still being written."""
    session_dir = Path(session_dir)
    manifest_path = session_dir / MANIFEST_NAME
    if not manifest_path.exists():
        return False
    try:
        manifest = load_manifest(manifest_path)
    except (ValueError, OSError):
        return False
    return Orphan(
        path=session_dir,
        session_id=manifest.get("session_id", session_dir.name),
        status=manifest.get("status", ""),
        title=None,
        started=None,
        chunk_count=0,
        last_write=_last_write(session_dir),
    ).looks_active
