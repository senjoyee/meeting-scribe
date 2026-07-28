"""Per-meeting cost record (NFR-5).

The spec asks for transcription minutes to be logged so monthly spend stays
predictable. Deliberately records *units* — audio minutes and token counts —
rather than currency: rates differ per resource and region and change over
time, so a number in pounds baked in here would be wrong within months.

One CSV under %LOCALAPPDATA%\\MeetingScribe, appended per processed meeting,
so it opens in Excel and sums with one formula.
"""

from __future__ import annotations

import csv
import logging
from datetime import datetime
from pathlib import Path

from .paths import app_data_dir

log = logging.getLogger(__name__)

COST_LOG_NAME = "costs.csv"

FIELDS = (
    "processed_at",
    "session_id",
    "title",
    "meeting_minutes",
    "billable_audio_minutes",
    "segments_uploaded",
    "segments_skipped_silent",
    "summary_blocks",
    "chat_prompt_tokens",
    "chat_completion_tokens",
    "chat_total_tokens",
)


def cost_log_path() -> Path:
    return app_data_dir() / COST_LOG_NAME


def record(
    session_id: str,
    title: str | None,
    meeting_minutes: float,
    billable_audio_minutes: float,
    segments_uploaded: int,
    segments_skipped: int,
    summary_blocks: int,
    usage: dict,
    path: Path | None = None,
) -> Path:
    """Append one row. Never let a bookkeeping failure fail the pipeline."""
    path = Path(path) if path else cost_log_path()
    row = {
        "processed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "session_id": session_id,
        "title": title or "",
        "meeting_minutes": f"{meeting_minutes:.1f}",
        "billable_audio_minutes": f"{billable_audio_minutes:.1f}",
        "segments_uploaded": segments_uploaded,
        "segments_skipped_silent": segments_skipped,
        "summary_blocks": summary_blocks,
        "chat_prompt_tokens": (usage or {}).get("prompt_tokens", ""),
        "chat_completion_tokens": (usage or {}).get("completion_tokens", ""),
        "chat_total_tokens": (usage or {}).get("total_tokens", ""),
    }

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not path.exists()
        with path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=FIELDS)
            if new_file:
                writer.writeheader()
            writer.writerow(row)
    except OSError as exc:
        log.warning("Could not write the cost log: %s", exc)
        return path

    log.info(
        "Cost: %.1f billable audio minute(s) for a %.1f minute meeting, "
        "%s chat token(s)",
        billable_audio_minutes, meeting_minutes,
        row["chat_total_tokens"] or "?",
    )
    return path


def summarise_costs(path: Path | None = None) -> dict:
    """Totals across everything processed so far, for `scribe costs`."""
    path = Path(path) if path else cost_log_path()
    totals = {
        "meetings": 0,
        "meeting_minutes": 0.0,
        "billable_audio_minutes": 0.0,
        "chat_total_tokens": 0,
    }
    if not path.exists():
        return totals

    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            totals["meetings"] += 1
            totals["meeting_minutes"] += _num(row.get("meeting_minutes"))
            totals["billable_audio_minutes"] += _num(
                row.get("billable_audio_minutes")
            )
            totals["chat_total_tokens"] += int(_num(row.get("chat_total_tokens")))
    return totals


def _num(value: str | None) -> float:
    try:
        return float(value) if value else 0.0
    except ValueError:
        return 0.0
