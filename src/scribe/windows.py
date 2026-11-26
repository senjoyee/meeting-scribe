"""Group capture chunks into long upload "windows" for Azure AI Speech.

Whisper needed ~8-minute segments (25 MB request limit, see chunker.py).
Speech "fast transcription" accepts up to 5 hours / 500 MB per request, so for
that engine a whole stream goes up in windows of up to `window_minutes` (120 by
default, ~230 MB at 16 kHz mono). A normal 1-2 hour call is a single window,
which keeps speaker numbers consistent for the whole call.

Why windows are built from *whole capture chunks* and not cut at quiet points
like segments: nothing here needs a clean cut inside the audio. Windows are far
longer than any sentence, and cutting on chunk boundaries keeps the mapping
back to wall-clock time simple and exact.

Three properties are preserved from chunker.py:

* **Flat memory.** Audio is streamed one 100 ms frame at a time into the output
  WAV. A 120-minute window never sits in RAM.
* **Absolute timing across gaps.** If the audio device changed mid-call there
  may be a gap between two chunks. The window file is the chunks laid
  back to back, so "offset in the file + window start" would be wrong after a
  gap. Each window therefore carries a time map (where every chunk starts in
  the file, and its wall-clock start), and `offset_to_abs` uses it.
* **Same silence rule as segments.** `_SegmentWriter` is reused, so `peak_rms`
  and "is this window silent?" behave exactly as they do for segments.

`plan_windows` is pure (no file access) so it is easy to test.
"""

from __future__ import annotations

import bisect
import logging
import wave
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .chunker import Segment, _SegmentWriter, iter_frames

log = logging.getLogger(__name__)

# Float tolerance when comparing summed durations to a limit, so 120 chunks of
# exactly 60.0 s fit a 7200 s window.
_EPS = 1e-6


@dataclass
class WindowPlan:
    """Which capture chunks go into one window, and how time maps back."""

    index: int                       # 1-based, in time order
    stream: str
    chunks: list[dict]               # manifest chunk records, in start order
    duration_s: float                # sum of the chunks' recorded durations
    start_abs: datetime              # wall clock of the first chunk's start
    end_abs: datetime                # last chunk's start + its duration
    # (offset_in_window_s, absolute_start) per chunk, as planned from the
    # recorded durations. write_window rebuilds it from the audio actually
    # written, which is the one to trust if a chunk file was missing.
    time_map: list[tuple[float, datetime]] = field(default_factory=list)
    # The absolute range this window "owns". With no overlap it is just the
    # window's span. With overlap it ends/starts in the middle of the shared
    # part, so each moment of the call is kept from exactly one window.
    own_start: datetime | None = None
    own_end: datetime | None = None


def plan_windows(
    chunks: list[dict], window_s: float, overlap_s: float = 0, stream: str = ""
) -> list[WindowPlan]:
    """Group one stream's chunks into windows of at most `window_s` of audio.

    `chunks` are manifest records (`file`, `start`, `duration_s`). Whole chunks
    only: a chunk is never split. A single chunk longer than the window still
    gets a window of its own rather than being dropped.

    With `overlap_s` > 0, consecutive windows share their trailing/leading
    chunks (as many as fit in `overlap_s`), and the shared stretch is split at
    its middle for the `own_*` range. Callers today pass 0.
    """
    if window_s <= 0:
        raise ValueError("window_s must be above 0")
    if overlap_s < 0 or overlap_s >= window_s:
        raise ValueError("overlap_s must be 0 or more and less than window_s")
    if not chunks:
        return []

    # Order by wall-clock start, not by list position or file number: the
    # manifest is the record of when audio happened.
    ordered = sorted(chunks, key=lambda c: datetime.fromisoformat(c["start"]))
    durs = [float(c["duration_s"]) for c in ordered]
    n = len(ordered)

    spans: list[tuple[int, int]] = []   # [first, last+1) chunk indexes
    a = 0
    while a < n:
        b, total = a, 0.0
        # `b == a` guarantees progress even if one chunk exceeds the window.
        while b < n and (b == a or total + durs[b] <= window_s + _EPS):
            total += durs[b]
            b += 1
        spans.append((a, b))
        if b >= n:
            break
        # Next window re-uses the trailing chunks that fit in the overlap.
        # `a2 > a + 1` makes sure the next window always starts later.
        a2, shared = b, 0.0
        while a2 > a + 1 and shared + durs[a2 - 1] <= overlap_s + _EPS:
            a2 -= 1
            shared += durs[a2]
        a = a2

    plans: list[WindowPlan] = []
    for i, (lo, hi) in enumerate(spans, start=1):
        group = ordered[lo:hi]
        time_map: list[tuple[float, datetime]] = []
        offset = 0.0
        for c, d in zip(group, durs[lo:hi]):
            time_map.append((offset, datetime.fromisoformat(c["start"])))
            offset += d
        last_start = datetime.fromisoformat(group[-1]["start"])
        plan = WindowPlan(
            index=i,
            stream=stream,
            chunks=group,
            duration_s=offset,
            start_abs=time_map[0][1],
            end_abs=last_start + timedelta(seconds=durs[hi - 1]),
            time_map=time_map,
        )
        plan.own_start, plan.own_end = plan.start_abs, plan.end_abs
        plans.append(plan)

    # Where windows overlap, hand the shared stretch half to each side.
    for prev, nxt in zip(plans, plans[1:]):
        if nxt.start_abs < prev.end_abs:
            mid = nxt.start_abs + (prev.end_abs - nxt.start_abs) / 2
            prev.own_end = mid
            nxt.own_start = mid
    return plans


def offset_to_abs(
    time_map: list[tuple[float, datetime]], offset_s: float
) -> datetime:
    """Turn a position inside a window file into wall-clock time.

    Finds the chunk that position falls in and measures from *that chunk's*
    start. Never `window_start + offset`: after a gap between chunks (say the
    headset was swapped) that would put every later word too early by the length
    of the gap. Positions past the end extend the last chunk; positions before
    the first chunk are measured back from it.
    """
    if not time_map:
        raise ValueError("time_map is empty")
    offsets = [off for off, _ in time_map]
    i = max(bisect.bisect_right(offsets, offset_s) - 1, 0)
    off, start = time_map[i]
    return start + timedelta(seconds=offset_s - off)


def write_window(session_dir: Path, plan: WindowPlan, out_path: Path) -> Segment:
    """Stream the plan's chunk WAVs into one 16 kHz mono WAV and describe it.

    Reads and writes one 100 ms frame at a time, so memory stays flat however
    long the window is. The chunk files are already 16 kHz mono (downsampled at
    capture time), so no resampling happens here.
    """
    # Sample rate comes from the first existing chunk; capture guarantees all
    # chunks of a session share it, but reading it avoids hard-coding 16000.
    sample_rate = _wav_rate(session_dir, plan)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    writer = _SegmentWriter(out_path, sample_rate, plan.start_abs)
    time_map: list[tuple[float, datetime]] = []
    try:
        last_chunk = None
        for frame in iter_frames(session_dir, plan.chunks, sample_rate):
            if frame.chunk != last_chunk:
                # Record where this chunk lands in the file *as written*. If a
                # chunk file was missing and skipped, it is simply absent here
                # and later offsets stay correct.
                time_map.append((writer.duration_s, frame.abs_time))
                last_chunk = frame.chunk
            writer.add(frame)
    finally:
        writer.close()

    seg = Segment(
        index=plan.index,
        stream=plan.stream,
        path=out_path,
        start_abs=time_map[0][1] if time_map else plan.start_abs,
        duration_s=round(writer.duration_s, 3),
        peak_rms=writer.peak_rms,
        sources=list(writer.sources),
        own_start=plan.own_start,
        own_end=plan.own_end,
        time_map=time_map,
    )
    log.debug("%s: %.1fs peak_rms=%d%s", seg.name, seg.duration_s, seg.peak_rms,
              " (silent)" if seg.is_silent else "")
    return seg


def _wav_rate(session_dir: Path, plan: WindowPlan) -> int:
    for chunk in plan.chunks:
        path = session_dir / chunk["file"]
        if path.exists():
            with wave.open(str(path), "rb") as wav:
                return wav.getframerate()
    return 16000
