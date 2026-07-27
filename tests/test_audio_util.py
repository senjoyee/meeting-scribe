"""Tests for the capture-time downmix and resample helpers.

These are the pure functions in the capture path, and a bug in either would
quietly corrupt every recording, so they get real assertions rather than
smoke tests.
"""

from __future__ import annotations

import array
import math

import pytest

from scribe.audio_util import (
    Resampler,
    StarvationTracker,
    bytes_to_seconds,
    seconds_to_bytes,
    silence,
    to_mono,
)


def pcm(samples: list[int]) -> bytes:
    return array.array("h", samples).tobytes()


def samples(data: bytes) -> list[int]:
    a = array.array("h")
    a.frombytes(data)
    return list(a)


def test_mono_passthrough():
    data = pcm([1, 2, 3])
    assert to_mono(data, 1) == data


def test_stereo_averages_channels():
    # L=1000 R=0 should land halfway, not be dropped or doubled.
    out = samples(to_mono(pcm([1000, 0, -1000, 0]), 2))
    assert out == [500, -500]


def test_stereo_identical_channels_preserves_level():
    out = samples(to_mono(pcm([800, 800, -800, -800]), 2))
    assert out == [800, -800]


def test_generic_downmix_handles_more_than_two_channels():
    # 4-channel frame averages to 250.
    out = samples(to_mono(pcm([100, 200, 300, 400]), 4))
    assert out == [250]


def test_resampler_is_a_passthrough_at_equal_rates():
    r = Resampler(16000, 16000)
    data = pcm([1, 2, 3, 4])
    assert r.process(data) == data


def test_resampler_reduces_sample_count_by_the_rate_ratio():
    r = Resampler(48000, 16000)
    out = r.process(pcm([0] * 4800))  # 0.1 s at 48 kHz
    assert len(samples(out)) == pytest.approx(1600, abs=2)


def test_resampler_state_persists_across_buffers():
    """The critical property: split input must resample the same as whole input.

    If ratecv state were reset per buffer we would lose a fractional sample at
    every boundary — inaudible per chunk, but a growing timestamp drift over an
    8-hour recording.
    """
    tone = [int(10000 * math.sin(i * 2 * math.pi * 440 / 48000)) for i in range(9600)]

    whole = Resampler(48000, 16000).process(pcm(tone))

    split = Resampler(48000, 16000)
    parts = b"".join(
        split.process(pcm(tone[i : i + 1024])) for i in range(0, len(tone), 1024)
    )

    assert len(parts) == len(whole)
    assert parts == whole


def test_resampler_handles_non_integer_ratio():
    # 44.1 kHz mic -> 16 kHz is not a clean divisor; it must still work.
    r = Resampler(44100, 16000)
    out = r.process(pcm([0] * 44100))  # 1 second
    assert len(samples(out)) == pytest.approx(16000, abs=5)


def test_bytes_to_seconds():
    # 16 kHz mono 16-bit => 32000 bytes per second.
    assert bytes_to_seconds(32000, 16000) == 1.0
    assert bytes_to_seconds(16000, 16000) == 0.5


def test_seconds_to_bytes_round_trips():
    assert seconds_to_bytes(1.0, 16000) == 32000
    assert bytes_to_seconds(seconds_to_bytes(2.5, 16000), 16000) == 2.5


def test_silence_is_the_right_length_and_actually_silent():
    data = silence(0.5, 16000)
    assert len(data) == 16000
    assert set(samples(data)) == {0}


# -- starvation padding ---------------------------------------------------
#
# A WASAPI loopback delivers nothing at all while the speakers are idle, so
# without padding a quiet chunk would span hours of wall clock holding seconds
# of audio, and every transcript timestamp derived from it would be wrong.


def test_no_padding_below_the_threshold():
    t = StarvationTracker(threshold_s=0.5)
    assert t.idle(0.1) == 0.0
    assert t.idle(0.1) == 0.0


def test_pads_once_the_threshold_is_crossed():
    t = StarvationTracker(threshold_s=0.5)
    for _ in range(4):
        assert t.idle(0.1) == 0.0
    assert t.idle(0.1) == pytest.approx(0.5)


def test_accumulator_resets_after_padding():
    t = StarvationTracker(threshold_s=0.5)
    for _ in range(5):
        t.idle(0.1)
    # Next cycle starts from zero, so we do not double-count.
    assert t.idle(0.1) == 0.0


def test_incoming_audio_clears_the_accumulator():
    """A short gap between buffers is normal and must not accrue toward a pad."""
    t = StarvationTracker(threshold_s=0.5)
    for _ in range(4):
        t.idle(0.1)
    t.data_received()
    assert t.idle(0.1) == 0.0


def test_total_padding_tracks_total_idle_time():
    """Over a long silence, padding must equal elapsed idle time — no drift."""
    t = StarvationTracker(threshold_s=0.5)
    padded = sum(t.idle(0.1) for _ in range(600))  # 60 s of silence
    assert padded == pytest.approx(60.0)
