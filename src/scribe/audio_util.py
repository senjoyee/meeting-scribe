"""Pure audio helpers: downmix to mono and resample to 16 kHz.

These run at *capture* time, not afterwards (spec §5.1a). §5.1 says "resample
on the chunker step" and §5.1a says "downsample at capture time, not
afterwards" — §5.1a wins, because it is what makes an 8-hour recording cost
~230 MB/h instead of ~1.4 GB/h, and because CLAUDE.md ground rule 5 makes the
long-duration constraints mandatory.

Both functions are pure and are covered by tests.
"""

from __future__ import annotations

import array

import audioop  # stdlib <=3.12; provided by the `audioop-lts` shim on 3.13+

SAMPLE_WIDTH = 2  # 16-bit signed PCM, the format we ask WASAPI for


def to_mono(data: bytes, channels: int, width: int = SAMPLE_WIDTH) -> bytes:
    """Average all channels down to one.

    Loopback devices are almost always stereo, so the 2-channel case uses
    audioop (C speed). Anything wider — 5.1 output, say — takes a slower
    generic path rather than failing.
    """
    if channels <= 1:
        return data
    if channels == 2:
        # 0.5/0.5 averages the pair rather than picking a side, so audio panned
        # hard to one speaker isn't halved in volume.
        return audioop.tomono(data, width, 0.5, 0.5)

    if width != SAMPLE_WIDTH:
        raise ValueError(f"generic downmix only supports 16-bit audio, got {width}")
    samples = array.array("h")
    samples.frombytes(data)
    frames = len(samples) // channels
    out = array.array("h", [0]) * frames
    for i in range(frames):
        base = i * channels
        out[i] = sum(samples[base : base + channels]) // channels
    return out.tobytes()


class Resampler:
    """Stateful rate converter for one continuous stream.

    The audioop.ratecv state MUST be carried across successive buffers *and*
    across chunk boundaries. Resetting it per chunk would leave an audible
    click at every 60-second boundary and, worse, drop a fractional sample each
    time — a slow drift that would corrupt the timestamps the merger depends
    on.
    """

    def __init__(self, in_rate: int, out_rate: int, channels: int = 1,
                 width: int = SAMPLE_WIDTH):
        self.in_rate = in_rate
        self.out_rate = out_rate
        self.channels = channels
        self.width = width
        self._state = None

    def process(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self.in_rate == self.out_rate:
            return data
        converted, self._state = audioop.ratecv(
            data, self.width, self.channels, self.in_rate, self.out_rate, self._state
        )
        return converted


def bytes_to_seconds(n_bytes: int, sample_rate: int, channels: int = 1,
                     width: int = SAMPLE_WIDTH) -> float:
    """How much wall-clock audio a PCM buffer represents."""
    return n_bytes / (sample_rate * channels * width)


def seconds_to_bytes(seconds: float, sample_rate: int, channels: int = 1,
                     width: int = SAMPLE_WIDTH) -> int:
    """Byte count for a duration, rounded to whole frames."""
    frames = int(round(seconds * sample_rate))
    return frames * channels * width


def silence(seconds: float, sample_rate: int, channels: int = 1,
            width: int = SAMPLE_WIDTH) -> bytes:
    """Digital silence of the given duration."""
    return bytes(seconds_to_bytes(seconds, sample_rate, channels, width))


class StarvationTracker:
    """Decides when a starved stream should be padded with silence.

    A WASAPI loopback device delivers *nothing at all* while the speakers are
    idle — not silence, no callbacks. Left alone, a quiet stretch would make a
    chunk span hours of wall clock while containing seconds of audio, and the
    manifest's per-chunk start times would stop meaning anything: transcription
    offsets are relative to position within the WAV, so byte position must map
    linearly onto elapsed time.

    So we pad. Crucially, padding is driven by *observed* starvation, not by
    comparing a device clock to the wall clock: audio hardware runs a few parts
    per million off wall time, and over eight hours that difference would have
    us injecting spurious silence into a stream that was working perfectly.
    """

    def __init__(self, threshold_s: float = 0.5):
        self.threshold_s = threshold_s
        self._idle_s = 0.0

    def idle(self, dt: float) -> float:
        """Report `dt` seconds of receiving nothing.

        Returns the number of seconds of silence to write now (0.0 if we have
        not been starved long enough to care yet).
        """
        self._idle_s += dt
        if self._idle_s < self.threshold_s:
            return 0.0
        due, self._idle_s = self._idle_s, 0.0
        return due

    def data_received(self) -> None:
        """Audio arrived — a short gap between buffers is normal, not
        starvation, so the accumulator resets."""
        self._idle_s = 0.0
