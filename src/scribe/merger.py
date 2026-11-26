"""Interleave the two transcripts into one timeline (spec §5.5).

The dual-stream design gives speaker labels for free: everything on the
loopback is "Others", everything on the microphone is "Me". No diarisation
service, no voice fingerprinting.

The join is on **absolute wall-clock time**, computed as the segment's start
plus the model's offset within that segment. It is never done by pairing
chunk or segment indices: the two streams can start at different moments (the
loopback waits for an idle device to become available) and drift apart over a
long call.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .chunker import Segment
from .windows import offset_to_abs

log = logging.getLogger(__name__)

SPEAKER_ME = "Me"
SPEAKER_OTHERS = "Others"

# Same-speaker utterances closer than this are joined into one line.
MERGE_GAP_S = 1.5

# Whisper emits these on silence. Dropping them is the second half of the
# hallucination mitigation in §8 (silent-segment skipping is the first).
_HALLUCINATION_PATTERNS = (
    r"^\s*$",
    r"^[\s.。,、!?!?-]*$",
    r"^(you|thank you|thanks for watching|bye|\.)\s*$",
)


@dataclass
class Utterance:
    start: datetime
    end: datetime
    speaker: str
    text: str
    # Speech engine only: the service's own speaker number for this phrase
    # (None when diarization was off or for the mic). Optional, so existing
    # callers are unaffected.
    raw_speaker: int | str | None = None
    # Provenance, speech engine only (all None elsewhere). Later steps use
    # these to group phrases per speaker and to cut an audio clip from the
    # window WAV, so they must point back at the exact source file.
    # "sys" or "mic".
    stream: str | None = None
    # Window index, i.e. Segment.index. The WAV is
    # segments_speech/<stream>_win_<window:04d>.wav (the index is counted per
    # stream, so it is only unique together with `stream`).
    window: int | None = None
    # The phrase's raw offsetMilliseconds INSIDE that WAV (before the time
    # map), so a clip can be cut by seeking straight to it.
    offset_ms: int | None = None
    # A speaker identity that is stable across windows. Filled in by a later
    # step; Azure's own numbers only make sense inside one window.
    speaker_key: str | None = None

    @property
    def duration_s(self) -> float:
        return (self.end - self.start).total_seconds()


def _is_noise(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    lowered = stripped.lower()
    for pattern in _HALLUCINATION_PATTERNS:
        if re.match(pattern, lowered):
            return True
    # A single token repeated many times is a classic silence hallucination.
    words = lowered.split()
    if len(words) >= 6 and len(set(words)) == 1:
        return True
    return False


def utterances_from_results(
    segments: list[Segment], results: dict[str, dict]
) -> list[Utterance]:
    """Convert raw API responses into absolutely-timed utterances."""
    out: list[Utterance] = []
    for segment in segments:
        result = results.get(segment.name)
        if not result:
            continue
        speaker = SPEAKER_OTHERS if segment.stream == "sys" else SPEAKER_ME

        api_segments = result.get("segments")
        if api_segments:
            for item in api_segments:
                text = (item.get("text") or "").strip()
                if _is_noise(text):
                    continue
                out.append(
                    Utterance(
                        start=segment.start_abs
                        + timedelta(seconds=float(item.get("start", 0.0))),
                        end=segment.start_abs
                        + timedelta(seconds=float(item.get("end", 0.0))),
                        speaker=speaker,
                        text=text,
                    )
                )
        else:
            # Deployment returned plain text with no timestamps. Fall back to
            # the segment's own span (§5.4) rather than dropping the content.
            text = (result.get("text") or "").strip()
            if not _is_noise(text):
                out.append(
                    Utterance(
                        start=segment.start_abs,
                        end=segment.start_abs
                        + timedelta(seconds=segment.duration_s),
                        speaker=speaker,
                        text=text,
                    )
                )
    return out


def utterances_from_speech(
    segments: list[Segment], results: dict[str, dict]
) -> list[Utterance]:
    """Convert Azure Speech responses into absolutely-timed utterances.

    Each phrase has `offsetMilliseconds` / `durationMilliseconds` inside the
    window file. The offset goes through the window's time map (not
    "window start + offset") so a gap between capture chunks cannot shift the
    text. Only phrases that START inside the window's own range are kept, so
    when windows overlap each moment of the call comes from exactly one.
    """
    out: list[Utterance] = []
    for segment in segments:
        result = results.get(segment.name)
        if not result:
            continue
        speaker = SPEAKER_OTHERS if segment.stream == "sys" else SPEAKER_ME
        time_map = segment.time_map or [(0.0, segment.start_abs)]
        for item in result.get("phrases") or []:
            text = (item.get("text") or "").strip()
            if _is_noise(text):
                continue
            offset_ms = int(item.get("offsetMilliseconds") or 0)
            offset_s = offset_ms / 1000
            length_s = float(item.get("durationMilliseconds") or 0) / 1000
            start = offset_to_abs(time_map, offset_s)
            if segment.own_start is not None and start < segment.own_start:
                continue
            if segment.own_end is not None and start >= segment.own_end:
                continue
            out.append(
                Utterance(
                    start=start,
                    end=start + timedelta(seconds=length_s),
                    speaker=speaker,
                    text=text,
                    # Only the other people's stream is diarized. Speaker
                    # numbers can be 0 or start at 1, so never test
                    # truthiness here.
                    raw_speaker=(
                        item.get("speaker") if segment.stream == "sys" else None
                    ),
                    stream=segment.stream,
                    window=segment.index,
                    offset_ms=offset_ms,
                )
            )
    return out


def merge(utterances: list[Utterance]) -> list[Utterance]:
    """Sort chronologically and coalesce adjacent same-speaker utterances."""
    ordered = sorted(utterances, key=lambda u: (u.start, u.speaker))
    merged: list[Utterance] = []
    for u in ordered:
        if merged:
            prev = merged[-1]
            gap = (u.start - prev.end).total_seconds()
            if prev.speaker == u.speaker and gap <= MERGE_GAP_S:
                prev.text = f"{prev.text} {u.text}".strip()
                prev.end = max(prev.end, u.end)
                continue
        # Provenance fields (stream/window/offset_ms/...) are deliberately not
        # carried: merged lines are for display only.
        merged.append(
            Utterance(start=u.start, end=u.end, speaker=u.speaker, text=u.text)
        )
    log.info("Merged %d raw utterance(s) into %d line(s)",
             len(utterances), len(merged))
    return merged


def to_transcript_lines(utterances: list[Utterance]) -> list[str]:
    """Format as the spec's transcript body (§7)."""
    return [
        f"**[{u.start.strftime('%H:%M:%S')}] {u.speaker}:** {u.text}"
        for u in utterances
    ]
