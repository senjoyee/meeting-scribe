"""Inspect a recorded session — the v0.1 acceptance check.

Usage:
    python check_session.py "%LOCALAPPDATA%\\MeetingScribe\\raw\\<session_id>"

Prints per-chunk loudness for both streams and flags anything suspicious. The
key question it answers: did the loopback stream actually capture the other
participants' audio?
"""

from __future__ import annotations

import audioop
import json
import sys
import wave
from pathlib import Path

# Below this RMS a chunk is effectively silence (16-bit full scale is 32767).
SILENCE_RMS = 30


def describe_stream(folder: Path, prefix: str) -> tuple[int, float, int]:
    files = sorted(folder.glob(f"{prefix}_*.wav"))
    if not files:
        print(f"  {prefix}: NO CHUNKS")
        return 0, 0.0, 0

    total_s = 0.0
    loud = 0
    bars = []
    bad_format = []
    for f in files:
        with wave.open(str(f)) as w:
            if (w.getnchannels(), w.getframerate(), w.getsampwidth()) != (1, 16000, 2):
                bad_format.append(f.name)
            data = w.readframes(w.getnframes())
            total_s += w.getnframes() / w.getframerate()
        rms = audioop.rms(data, 2)
        if rms > SILENCE_RMS:
            loud += 1
        # A crude loudness bar, 0-8 blocks, so the shape of the call is visible.
        level = min(8, int(rms / 2000))
        bars.append("_" if rms <= SILENCE_RMS else str(level or 1))

    print(f"  {prefix}: {len(files)} chunks, {total_s / 60:.1f} min, "
          f"{loud} with audio, {len(files) - loud} silent")
    print(f"       loudness: {''.join(bars)}   (_ = silence, 1-8 = louder)")
    if bad_format:
        print(f"       !! WRONG FORMAT (expected 16 kHz mono 16-bit): {bad_format}")
    return len(files), total_s, loud


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    folder = Path(argv[1])
    if not folder.is_dir():
        print(f"Not a folder: {folder}")
        return 2

    print(f"\nSession: {folder}\n")

    manifest = folder / "session.json"
    data = {}
    if manifest.exists():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        print(f"  status: {data.get('status')}   title: {data.get('title')!r}")
        print(f"  started: {data.get('started')}")
        print(f"  stopped: {data.get('stopped')}")
    else:
        print("  !! session.json missing")

    print()
    sys_n, sys_s, sys_loud = describe_stream(folder, "sys")
    mic_n, mic_s, mic_loud = describe_stream(folder, "mic")

    print("\nVerdict:")
    ok = True
    if sys_loud == 0:
        print("  FAIL  the loopback stream captured no audio at all.")
        print("        Check that Teams outputs to the same device Windows")
        print("        treats as default, and that sound was actually playing.")
        ok = False
    else:
        print(f"  PASS  loopback captured audio in {sys_loud} chunk(s):")
        print("        bot-free system-audio capture works.")

    if mic_loud == 0:
        print("  WARN  the microphone captured no audio. Expected only if you")
        print("        never spoke or were muted at the OS level.")

    gaps = data.get("gaps") or []
    if gaps:
        print(f"  WARN  {len(gaps)} capture gap(s) recorded:")
        for g in gaps:
            print(f"        {g['stream']}: {g['start']} -> {g['end']} ({g['reason']})")

    # Unequal chunk counts are fine; wildly unequal durations are not.
    if sys_n and mic_n and abs(sys_s - mic_s) > 60:
        print(f"  WARN  stream lengths differ by {abs(sys_s - mic_s):.0f}s. Some is")
        print("        expected (sys may wait for an idle device), but a large")
        print("        gap suggests one stream stalled.")

    print()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
