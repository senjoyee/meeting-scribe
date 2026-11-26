"""Turn raw 60-second capture chunks into API-safe segments (spec §5.3).

Azure's audio endpoint enforces a 25 MB request limit, so recorded audio is
regrouped into segments of at most `segment_max_minutes` / `segment_max_mb`,
cut at the quietest nearby point so words are not sliced in half.

Three properties this module has to preserve:

* **Flat memory.** Audio is streamed frame by frame; only a short tail buffer
  (`LOOKBACK_S`) is ever held. An 8-hour session costs the same RAM as a
  20-minute one.
* **Absolute timing.** Every segment records the wall-clock time of its first
  sample, derived from the manifest's per-chunk `start` values. The merger
  (§5.5) joins the two streams on these times. It must never join by chunk
  index: the streams can start at different moments and drift.
* **Honest silence skipping.** A segment is skipped only when its *loudest*
  second is below the floor. Judging by average would drop a ten-minute
  segment that held nine minutes of silence and one important sentence.
"""

from __future__ import annotations

import logging
import wave
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import audioop

from .audio_util import SAMPLE_WIDTH, bytes_to_seconds

log = logging.getLogger(__name__)

# Analysis frame. 100 ms is fine-grained enough to cut cleanly between words
# and coarse enough that the RMS is meaningful.
FRAME_MS = 100

# How far back we may reach to find a quiet cut point. Held in memory, so it
# is deliberately small: 20 s at 16 kHz mono is ~640 KB.
LOOKBACK_S = 20.0

# Start hunting for a silence cut at this fraction of the maximum length.
SOFT_LIMIT_RATIO = 0.8

# RMS below which audio counts as silence. Chosen from measured data on a real
# 32-minute Teams call: the microphone's own noise floor sat at RMS 6-8 and the
# loopback's idle padding at 0-30, while genuine speech ran 500-5300 on both
# streams. 50 sits an order of magnitude below the quietest real speech.
DEFAULT_SILENCE_RMS = 50


@dataclass
class Segment:
    """One upload-sized piece of audio."""

    index: int
    stream: str            # "sys" or "mic"
    path: Path
    start_abs: datetime    # wall clock of the first sample
    duration_s: float
    peak_rms: int          # loudest one-second window in the segment
    # Raw chunk files this segment was cut from, in order. Together with
    # start_abs and duration_s this says exactly which audio is inside, which
    # is what the transcription cache fingerprint is built from.
    sources: list[str] = field(default_factory=list)
    # Used only for long "windows" (windows.py); ordinary segments leave them
    # unset and behave as before.
    # own_start / own_end: the absolute time range this window "owns". When
    # neighbouring windows overlap, each keeps text only inside its own range.
    # None means the whole segment.
    own_start: datetime | None = None
    own_end: datetime | None = None
    # (offset_in_window_s, absolute_start) per source chunk, so a position in
    # the file can be turned back into wall-clock time even across gaps.
    time_map: list[tuple[float, datetime]] = field(default_factory=list)

    @property
    def is_silent(self) -> bool:
        return self.peak_rms < DEFAULT_SILENCE_RMS

    @property
    def name(self) -> str:
        return self.path.name


@dataclass
class _Frame:
    data: bytes
    rms: int
    abs_time: datetime
    chunk: str = ""        # raw chunk filename this frame came from


def iter_frames(
    session_dir: Path, chunks: list[dict], sample_rate: int
) -> Iterator[_Frame]:
    """Stream a whole capture stream as fixed-size analysis frames.

    Absolute time comes from each chunk's recorded `start` plus the byte offset
    within that chunk. Because capture pads silence during device idleness,
    byte offset maps linearly onto elapsed time inside a chunk, which is what
    makes this arithmetic valid.
    """
    frame_bytes = int(sample_rate * SAMPLE_WIDTH * FRAME_MS / 1000)

    for chunk in chunks:
        path = session_dir / chunk["file"]
        if not path.exists():
            log.warning("Missing chunk %s - skipping", chunk["file"])
            continue
        chunk_start = datetime.fromisoformat(chunk["start"])

        with wave.open(str(path), "rb") as wav:
            offset = 0
            while True:
                data = wav.readframes(frame_bytes // SAMPLE_WIDTH)
                if not data:
                    break
                yield _Frame(
                    data=data,
                    rms=audioop.rms(data, SAMPLE_WIDTH),
                    chunk=chunk["file"],
                    abs_time=chunk_start
                    + timedelta(seconds=bytes_to_seconds(offset, sample_rate)),
                )
                offset += len(data)


class _SegmentWriter:
    """Writes one segment WAV, tracking its peak one-second loudness."""

    def __init__(self, path: Path, sample_rate: int, start_abs: datetime):
        self.path = path
        self.sample_rate = sample_rate
        self.start_abs = start_abs
        self._wav = wave.open(str(path), "wb")
        self._wav.setnchannels(1)
        self._wav.setsampwidth(SAMPLE_WIDTH)
        self._wav.setframerate(sample_rate)
        self._bytes = 0
        self.peak_rms = 0
        self.sources: list[str] = []
        # Rolling one-second window of frame RMS values.
        self._window: deque[int] = deque(maxlen=max(1, 1000 // FRAME_MS))

    def add(self, frame: _Frame) -> None:
        self._wav.writeframes(frame.data)
        if frame.chunk and (not self.sources or self.sources[-1] != frame.chunk):
            self.sources.append(frame.chunk)
        self._bytes += len(frame.data)
        self._window.append(frame.rms)
        # Mean over the window approximates the RMS of that second closely
        # enough to decide "was anybody talking".
        second_rms = sum(self._window) // len(self._window)
        self.peak_rms = max(self.peak_rms, second_rms)

    @property
    def duration_s(self) -> float:
        return bytes_to_seconds(self._bytes, self.sample_rate)

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def close(self) -> None:
        self._wav.close()


def build_segments(
    session_dir: Path,
    manifest: dict,
    stream: str,
    out_dir: Path,
    max_minutes: float,
    max_mb: float,
) -> list[Segment]:
    """Regroup a stream's capture chunks into API-safe segments.

    At 16 kHz mono the time limit binds first (10 minutes is 19.2 MB against a
    20 MB cap), but both are enforced because config is user-editable.
    """
    stream_info = manifest.get("streams", {}).get(stream)
    if not stream_info or not stream_info.get("chunks"):
        log.info("Stream '%s' has no chunks", stream)
        return []

    sample_rate = manifest.get("sample_rate_out", 16000)
    out_dir.mkdir(parents=True, exist_ok=True)

    max_seconds = max_minutes * 60
    soft_seconds = max_seconds * SOFT_LIMIT_RATIO
    max_bytes = int(max_mb * 1024 * 1024)

    # The lookback window must never exceed the gap between the soft and hard
    # limits. If it did, nothing would be committed to the segment until the
    # tail had filled, and a segment shorter than the lookback could never
    # respect its own length cap at all. Bites only with small caps (tests,
    # or a user editing segment_max_minutes down); at the shipped 10 minutes
    # the 20-second window applies unchanged.
    lookback_s = min(LOOKBACK_S, max_seconds * (1 - SOFT_LIMIT_RATIO))
    lookback_frames = max(1, int(lookback_s * 1000 / FRAME_MS))

    segments: list[Segment] = []
    tail: deque[_Frame] = deque()
    writer: _SegmentWriter | None = None

    def start_segment(first: _Frame) -> _SegmentWriter:
        path = out_dir / f"{stream}_seg_{len(segments) + 1:04d}.wav"
        return _SegmentWriter(path, sample_rate, first.abs_time)

    def finish(w: _SegmentWriter) -> None:
        w.close()
        seg = Segment(
            index=len(segments) + 1,
            stream=stream,
            path=w.path,
            start_abs=w.start_abs,
            duration_s=round(w.duration_s, 3),
            peak_rms=w.peak_rms,
            sources=list(w.sources),
        )
        segments.append(seg)
        log.debug("%s: %.1fs peak_rms=%d%s", seg.name, seg.duration_s,
                  seg.peak_rms, " (silent)" if seg.is_silent else "")

    for frame in iter_frames(session_dir, stream_info["chunks"], sample_rate):
        tail.append(frame)

        # Commit anything older than the lookback window.
        while len(tail) > lookback_frames:
            oldest = tail.popleft()
            if writer is None:
                writer = start_segment(oldest)
            writer.add(oldest)

        if writer is None:
            continue

        pending_s = len(tail) * FRAME_MS / 1000
        total_s = writer.duration_s + pending_s
        total_bytes = writer.size_bytes + sum(len(f.data) for f in tail)

        if total_s >= max_seconds or total_bytes >= max_bytes:
            # Hard limit: flush everything and cut here.
            while tail:
                writer.add(tail.popleft())
            finish(writer)
            writer = None
        elif total_s >= soft_seconds and tail:
            # Cut at the quietest moment in the lookback window, so we land
            # between words rather than through one.
            quietest = min(range(len(tail)), key=lambda i: tail[i].rms)
            for _ in range(quietest + 1):
                writer.add(tail.popleft())
            finish(writer)
            writer = None

    # Drain whatever is left at the end of the stream.
    for frame in tail:
        if writer is None:
            writer = start_segment(frame)
        writer.add(frame)
    if writer is not None:
        finish(writer)

    kept = [s for s in segments if not s.is_silent]
    log.info(
        "Stream '%s': %d segment(s), %d with audio, %d silent (skipped)",
        stream, len(segments), len(kept), len(segments) - len(kept),
    )
    return segments
