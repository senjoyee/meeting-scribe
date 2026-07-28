"""AudioContext rebuild tests (NFR-4).

PortAudio enumerates devices once at Pa_Initialize, so picking up a newly
default device after a headset swap needs a full re-init. Two properties must
hold, and both are the kind that fail as a segfault rather than an exception:

* every open stream is closed *before* terminate() — terminating underneath a
  live stream is what crashed the interpreter during v0.1;
* one unplug rebuilds once, not once per capture thread.

PyAudio is stubbed, so this runs without an audio device.
"""

from __future__ import annotations

import threading

import pytest

import scribe.capture as capture


class FakeStream:
    def __init__(self):
        self.stopped = False
        self.closed = False

    def stop_stream(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def is_active(self):
        return not self.closed


class FakePyAudio:
    instances: list["FakePyAudio"] = []

    def __init__(self):
        self.terminated = False
        self.streams: list[FakeStream] = []
        self.open_calls = 0
        FakePyAudio.instances.append(self)

    def open(self, **kwargs):
        self.open_calls += 1
        s = FakeStream()
        self.streams.append(s)
        return s

    def terminate(self):
        # The property under test: nothing may still be open at this point.
        assert all(s.closed for s in self.streams), \
            "terminate() called with a live stream - this segfaults for real"
        self.terminated = True


@pytest.fixture
def ctx(monkeypatch):
    FakePyAudio.instances = []
    monkeypatch.setattr(capture.pyaudio, "PyAudio", FakePyAudio)
    return capture.AudioContext()


def device():
    return capture.DeviceInfo(index=1, name="Test", sample_rate=48000, channels=2)


def test_open_returns_the_current_generation(ctx):
    _, gen = ctx.open_input(device(), lambda *a: None)
    assert gen == 0


def test_rebuild_advances_the_generation(ctx):
    assert ctx.rebuild(0) == 1
    assert ctx.generation == 1


def test_rebuild_creates_a_new_pyaudio_instance(ctx):
    ctx.rebuild(0)
    assert len(FakePyAudio.instances) == 2
    assert FakePyAudio.instances[0].terminated


def test_rebuild_closes_every_open_stream_first(ctx):
    """The segfault guard: no stream may survive into terminate()."""
    s1, _ = ctx.open_input(device(), lambda *a: None)
    s2, _ = ctx.open_input(device(), lambda *a: None)
    ctx.rebuild(0)
    assert s1.closed and s2.closed


def test_a_stale_rebuild_request_is_a_no_op(ctx):
    """The second capture thread must not rebuild again after the first did."""
    ctx.rebuild(0)
    assert ctx.rebuild(0) == 1          # stale generation
    assert len(FakePyAudio.instances) == 2, "one unplug rebuilt twice"


def test_the_second_thread_gets_the_current_generation_back(ctx):
    ctx.rebuild(0)
    assert ctx.rebuild(0) == ctx.generation


def test_concurrent_rebuild_requests_rebuild_once(ctx):
    """Both capture threads notice the unplug at roughly the same moment."""
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        results.append(ctx.rebuild(0))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert results == [1, 1]
    assert len(FakePyAudio.instances) == 2


def test_streams_opened_after_a_rebuild_carry_the_new_generation(ctx):
    ctx.rebuild(0)
    _, gen = ctx.open_input(device(), lambda *a: None)
    assert gen == 1


def test_closing_a_stream_unregisters_it(ctx):
    s, _ = ctx.open_input(device(), lambda *a: None)
    ctx.close_stream(s)
    assert s.closed
    # A later rebuild must not trip over the already-closed stream.
    ctx.rebuild(0)


def test_terminate_closes_streams_before_shutting_down(ctx):
    s, _ = ctx.open_input(device(), lambda *a: None)
    ctx.terminate()
    assert s.closed
    assert FakePyAudio.instances[0].terminated
