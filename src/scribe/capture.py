"""Dual-stream capture engine (spec §5.1, §5.1a) — the heart of v0.1.

One thread per stream. Each thread consumes buffers that PortAudio hands us on
its own callback thread, downmixes to mono and resamples to 16 kHz
*immediately*, and appends to the WAV chunk currently open. Nothing is ever
held beyond a bounded queue, so RAM use is flat whether the call runs 20
minutes or 8 hours.

Two hard-won design points, both discovered during v0.1 bring-up:

1. **Callback mode, not blocking reads.** `stream.read()` on a WASAPI loopback
   blocks *forever* while the output device is idle — measured: zero reads in
   five seconds with nothing playing. A blocking reader therefore wedges on
   every silent stretch and cannot honour a stop request, and terminating
   PortAudio underneath a wedged thread segfaults the interpreter. In callback
   mode the consumer waits on a queue with a timeout, so it always wakes.

2. **One PortAudio instance, shared.** See AudioContext.

Why one thread per stream rather than one loop over both: the loopback and the
mic run off different device clocks at different rates. Interleaving them in a
single loop would make each stream's timing hostage to the other's buffer
availability.
"""

from __future__ import annotations

import logging
import queue
import threading
import wave
from datetime import datetime
from typing import Callable

import pyaudiowpatch as pyaudio

from .audio_util import (
    SAMPLE_WIDTH,
    Resampler,
    StarvationTracker,
    bytes_to_seconds,
    silence,
    to_mono,
)
from .devices import DeviceError, DeviceInfo
from .session import ChunkRecord, Gap, Session

log = logging.getLogger(__name__)

# ~23 ms at 44.1 kHz — small enough to stop promptly, large enough that we are
# not paying Python call overhead thousands of times a second.
FRAMES_PER_BUFFER = 1024

# Bounded queue: roughly 5 seconds of buffers. §5.1a requires flat memory, so
# an unbounded queue behind a stalled consumer is not an option.
QUEUE_MAXSIZE = 256

# How long the consumer blocks waiting for audio before checking stop_event.
DRAIN_TIMEOUT_S = 0.1

# Pad with silence once a stream has delivered nothing for this long.
STARVATION_THRESHOLD_S = 0.5

# Reopen policy after device loss (headset unplugged mid-call — NFR-4).
REOPEN_MAX_ATTEMPTS = 30
REOPEN_BACKOFF_S = 2.0


class AudioContext:
    """A single PortAudio instance, shared by both capture threads.

    This is not an optimisation, it is a correctness requirement. PortAudio's
    Pa_Initialize/Pa_Terminate are globally refcounted but *not* thread-safe:
    constructing a PyAudio object in each capture thread races inside the
    library and segfaults the interpreter (observed reliably during v0.1
    bring-up). One instance, created and destroyed on the main thread, with a
    lock around every PortAudio call.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pa = pyaudio.PyAudio()
        # PortAudio enumerates devices once, at Pa_Initialize. After a headset
        # is unplugged the cached list still names the old device, so picking
        # up a *newly default* one needs a full re-init (NFR-4). `generation`
        # lets both capture threads agree on whether that has already happened,
        # so a single unplug rebuilds once rather than twice.
        self._generation = 0
        self._streams: set = set()

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def lookup(self, find_device: Callable[[pyaudio.PyAudio], DeviceInfo]) -> DeviceInfo:
        with self._lock:
            return find_device(self._pa)

    def open_input(self, device: DeviceInfo, callback) -> tuple:
        """Open a stream. Returns (stream, generation) so the caller can tell
        whether its handle predates a rebuild."""
        with self._lock:
            stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=device.channels,
                rate=device.sample_rate,
                input=True,
                input_device_index=device.index,
                frames_per_buffer=FRAMES_PER_BUFFER,
                stream_callback=callback,
            )
            self._streams.add(stream)
            return stream, self._generation

    def close_stream(self, stream) -> None:
        with self._lock:
            self._streams.discard(stream)
            self._close(stream)

    def _close(self, stream) -> None:
        try:
            stream.stop_stream()
            stream.close()
        except OSError as exc:
            log.debug("error closing stream: %s", exc)

    def rebuild(self, seen_generation: int) -> int:
        """Re-initialise PortAudio so a new default device becomes visible.

        Every open stream is closed first. Terminating PortAudio underneath a
        live stream is the same class of bug that segfaulted the interpreter in
        v0.1, so it is not optional. The other capture thread will notice its
        stream went inactive and reopen against the new instance.

        Returns the current generation. If it already moved past
        `seen_generation`, another thread rebuilt and this call does nothing.
        """
        with self._lock:
            if self._generation != seen_generation:
                log.debug("Device list already rebuilt (generation %d)",
                          self._generation)
                return self._generation

            log.warning("Re-initialising audio to pick up device changes")
            for stream in list(self._streams):
                self._close(stream)
            self._streams.clear()
            try:
                self._pa.terminate()
            except Exception:  # noqa: BLE001
                log.debug("terminate during rebuild failed", exc_info=True)
            self._pa = pyaudio.PyAudio()
            self._generation += 1
            return self._generation

    def terminate(self) -> None:
        with self._lock:
            for stream in list(self._streams):
                self._close(stream)
            self._streams.clear()
            self._pa.terminate()

    def __enter__(self) -> "AudioContext":
        return self

    def __exit__(self, *exc_info) -> None:
        self.terminate()


class StreamRecorder(threading.Thread):
    """Records one stream ("sys" or "mic") to a sequence of WAV chunks."""

    def __init__(
        self,
        stream_name: str,
        find_device: Callable[[pyaudio.PyAudio], DeviceInfo],
        session: Session,
        out_rate: int,
        chunk_seconds: int,
        stop_event: threading.Event,
        ctx: AudioContext,
    ):
        super().__init__(name=f"recorder-{stream_name}", daemon=True)
        self.stream_name = stream_name
        self.find_device = find_device
        self.session = session
        self.out_rate = out_rate
        self.chunk_seconds = chunk_seconds
        self.stop_event = stop_event
        self.ctx = ctx

        self.error: BaseException | None = None
        self.dropped_buffers = 0
        self.padded_seconds = 0.0

        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=QUEUE_MAXSIZE)
        self._stream = None
        self._generation = 0
        self._device: DeviceInfo | None = None
        self._resampler: Resampler | None = None
        self._starvation = StarvationTracker(STARVATION_THRESHOLD_S)

        # Current chunk state
        self._wav: wave.Wave_write | None = None
        self._chunk_index = 0
        self._chunk_start: datetime | None = None
        self._chunk_bytes = 0

    # -- lifecycle -------------------------------------------------------

    def run(self) -> None:
        try:
            # The loopback device cannot be opened at all while the output
            # endpoint is completely idle — Windows returns -9999
            # "Unanticipated host error". That is the normal state when you hit
            # Start before the meeting has any audio, so we wait for the device
            # to become available rather than failing the session.
            if not self._open_with_retry(forever=True):
                return
            self.session.register_stream(
                self.stream_name,
                self._device.name,
                self._device.sample_rate,
                self._device.channels,
            )
            self._consume_loop()
        except BaseException as exc:  # noqa: BLE001 — surfaced to the caller
            self.error = exc
            log.exception("[%s] capture thread failed", self.stream_name)
        finally:
            # The shared AudioContext is torn down by the orchestrator, after
            # both threads have joined — never from inside a thread.
            self._close_stream()
            self._close_chunk()

    def _callback(self, in_data, frame_count, time_info, status):
        """Runs on PortAudio's thread. Does the minimum and never raises.

        An exception escaping into PortAudio's callback is undefined behaviour,
        so everything here is wrapped. All real work happens on our thread.
        """
        try:
            self._queue.put_nowait(in_data)
        except queue.Full:
            # Consumer stalled. Dropping is the only option that keeps memory
            # bounded; it is counted so the session report can show it.
            self.dropped_buffers += 1
        except BaseException:  # noqa: BLE001
            pass
        return (None, pyaudio.paContinue)

    def _consume_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                raw = self._queue.get(timeout=DRAIN_TIMEOUT_S)
            except queue.Empty:
                if not self._handle_starvation():
                    return
                continue

            self._starvation.data_received()
            mono = to_mono(raw, self._device.channels)
            pcm = self._resampler.process(mono)
            if pcm:
                self._write(pcm)

        self._drain_remaining()

    def _handle_starvation(self) -> bool:
        """No audio arrived. Decide between "silent" and "device is gone".

        Returns False if the thread should stop.
        """
        # Our handle is stale if another thread re-initialised PortAudio to
        # pick up a device change. Reopen against the new instance.
        if self.ctx.generation != self._generation:
            log.info("[%s] audio was re-initialised; reopening", self.stream_name)
            return self._recover(reason="device list rebuilt")

        # A live-but-idle loopback stream still reports active; an unplugged
        # device does not. That distinction is the only reliable way to tell
        # genuine silence from device loss now that blocking reads are gone.
        #
        # is_active() *raises* OSError("Stream not open") on a stream that has
        # been closed underneath us - which is exactly what a rebuild does.
        # Letting that propagate killed both capture threads outright, so a
        # dead handle is treated as device loss, not as a crash.
        try:
            active = self._stream is not None and self._stream.is_active()
        except OSError as exc:
            log.debug("[%s] stream handle is dead: %s", self.stream_name, exc)
            active = False

        if not active:
            log.warning("[%s] stream became inactive - device lost?",
                        self.stream_name)
            return self._recover(reason="stream inactive")

        pad_s = self._starvation.idle(DRAIN_TIMEOUT_S)
        if pad_s > 0:
            self._write(silence(pad_s, self.out_rate))
            self.padded_seconds += pad_s
        return True

    def _drain_remaining(self) -> None:
        """On stop, write whatever PortAudio already handed us."""
        while True:
            try:
                raw = self._queue.get_nowait()
            except queue.Empty:
                return
            pcm = self._resampler.process(to_mono(raw, self._device.channels))
            if pcm:
                self._write(pcm)

    # -- chunk handling --------------------------------------------------

    def _write(self, pcm: bytes) -> None:
        if self._wav is None:
            self._open_chunk()
        self._wav.writeframes(pcm)
        self._chunk_bytes += len(pcm)

        # Rotate on *audio* duration, not wall clock. Combined with silence
        # padding this keeps byte position inside a chunk linear in elapsed
        # time, which is what the v0.2 merger needs to place transcript
        # segments on the timeline.
        if self._chunk_duration() >= self.chunk_seconds:
            self._close_chunk()

    def _chunk_duration(self) -> float:
        return bytes_to_seconds(self._chunk_bytes, self.out_rate)

    def _open_chunk(self) -> None:
        self._chunk_index += 1
        filename = f"{self.stream_name}_{self._chunk_index:04d}.wav"
        wav = wave.open(str(self.session.dir / filename), "wb")
        wav.setnchannels(1)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(self.out_rate)
        self._wav = wav
        self._chunk_start = datetime.now().astimezone()
        self._chunk_bytes = 0
        log.debug("[%s] opened %s", self.stream_name, filename)

    def _close_chunk(self) -> None:
        if self._wav is None:
            return
        duration = self._chunk_duration()
        filename = f"{self.stream_name}_{self._chunk_index:04d}.wav"
        try:
            self._wav.close()
        finally:
            self._wav = None

        if self._chunk_bytes == 0:
            # An empty chunk helps nobody downstream; drop the file.
            (self.session.dir / filename).unlink(missing_ok=True)
            self._chunk_index -= 1
            return

        self.session.add_chunk(
            self.stream_name,
            ChunkRecord(
                index=self._chunk_index,
                file=filename,
                start=self._chunk_start.isoformat(),
                duration_s=round(duration, 3),
            ),
        )
        log.info("[%s] wrote %s (%.1fs)", self.stream_name, filename, duration)

    # -- device handling -------------------------------------------------

    def _open_device(self) -> None:
        device = self.ctx.lookup(self.find_device)
        self._device = device
        # A fresh device means a fresh clock, so the resampler starts clean.
        self._resampler = Resampler(device.sample_rate, self.out_rate, channels=1)
        self._stream, self._generation = self.ctx.open_input(device, self._callback)
        log.info(
            "[%s] capturing from '%s' at %d Hz -> %d Hz mono",
            self.stream_name, device.name, device.sample_rate, self.out_rate,
        )

    def _close_stream(self) -> None:
        if self._stream is None:
            return
        try:
            self.ctx.close_stream(self._stream)
        except OSError as exc:
            # Already closed by a rebuild; nothing to do.
            log.debug("[%s] close_stream: %s", self.stream_name, exc)
        finally:
            self._stream = None

    def _open_with_retry(self, forever: bool) -> bool:
        """Open the device, waiting for it to become available.

        `forever=True` is used at session start: an idle output endpoint is a
        temporary condition (the meeting has not started yet), not an error.
        We keep waiting until audio appears or the user stops.

        Returns False only if the user stopped, or the attempt budget ran out.
        """
        attempt = 0
        announced = False
        while forever or attempt < REOPEN_MAX_ATTEMPTS:
            attempt += 1
            try:
                self._open_device()
                if announced:
                    log.info("[%s] device became available", self.stream_name)
                return True
            except (DeviceError, OSError) as exc:
                if not announced:
                    log.info(
                        "[%s] device not ready (%s) - waiting for audio; "
                        "recording will begin automatically",
                        self.stream_name, exc,
                    )
                    announced = True
                else:
                    log.debug("[%s] open attempt %d failed: %s",
                              self.stream_name, attempt, exc)
            if self.stop_event.wait(REOPEN_BACKOFF_S):
                return False
        log.error("[%s] gave up opening device after %d attempts",
                  self.stream_name, attempt)
        return False

    def _recover(self, reason: str) -> bool:
        """Reopen after device loss. Returns False if we should give up.

        The audio missed while we were down is recorded as a gap rather than
        silently concatenated — otherwise every timestamp after the unplug
        would be wrong.
        """
        gap_start = datetime.now().astimezone()
        self._close_chunk()   # keep what we already have
        self._close_stream()

        # Re-initialise PortAudio so a *newly default* device becomes visible
        # (NFR-4). Without this the cached device list still names the headset
        # that was just unplugged, and every reopen attempt targets a device
        # that no longer exists. Whichever stream notices first does the
        # rebuild; the other sees the generation has moved and just reopens.
        self._generation = self.ctx.rebuild(self._generation)

        if not self._open_with_retry(forever=False):
            return False

        gap_end = datetime.now().astimezone()
        self.session.add_gap(
            Gap(
                stream=self.stream_name,
                start=gap_start.isoformat(),
                end=gap_end.isoformat(),
                reason=reason,
            )
        )
        log.warning("[%s] recovered after %.1fs gap", self.stream_name,
                    (gap_end - gap_start).total_seconds())
        return True


def build_recorders(
    session: Session,
    out_rate: int,
    chunk_seconds: int,
    stop_event: threading.Event,
    ctx: AudioContext,
) -> list[StreamRecorder]:
    """The two streams, named to match the spec's file prefixes."""
    from .devices import find_loopback_device, find_microphone

    return [
        StreamRecorder("sys", find_loopback_device, session, out_rate,
                       chunk_seconds, stop_event, ctx),
        StreamRecorder("mic", find_microphone, session, out_rate,
                       chunk_seconds, stop_event, ctx),
    ]
