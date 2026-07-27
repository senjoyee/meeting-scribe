"""WASAPI device discovery (spec §5.1).

Two devices matter:
  * the *loopback* companion of the current default output — this is what the
    other participants sound like;
  * the default microphone — this is the user.

Recording them separately is what gives Me/Others speaker labelling for free
(spec §1.2), with no diarisation service involved.

Devices are looked up fresh every time rather than cached, so that reopening
after a headset is unplugged picks up the *new* default (NFR-4).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import pyaudiowpatch as pyaudio

log = logging.getLogger(__name__)


class DeviceError(Exception):
    """No suitable capture device could be found."""


@dataclass
class DeviceInfo:
    index: int
    name: str
    sample_rate: int
    channels: int

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "DeviceInfo":
        return cls(
            index=int(raw["index"]),
            name=str(raw["name"]),
            sample_rate=int(raw["defaultSampleRate"]),
            # Cap at stereo: we downmix to mono anyway, and asking WASAPI for
            # 8 channels of a virtual surround device just wastes bandwidth.
            channels=max(1, min(int(raw["maxInputChannels"]), 2)),
        )


def find_loopback_device(pa: pyaudio.PyAudio) -> DeviceInfo:
    """The loopback input that mirrors the current default output device."""
    try:
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    except OSError as exc:
        raise DeviceError("WASAPI host API not available on this machine") from exc

    default_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])

    # pyaudiowpatch exposes each output device a second time as a "[Loopback]"
    # input. Match on the output's name being a prefix of the loopback's.
    for raw in pa.get_loopback_device_info_generator():
        if default_out["name"] in raw["name"]:
            info = DeviceInfo.from_raw(raw)
            log.info("Loopback device: %s (%d Hz, %d ch)",
                     info.name, info.sample_rate, info.channels)
            return info

    raise DeviceError(
        f"No loopback device found for default output '{default_out['name']}'"
    )


def find_microphone(pa: pyaudio.PyAudio) -> DeviceInfo:
    """The default input device."""
    try:
        raw = pa.get_default_input_device_info()
    except OSError as exc:
        raise DeviceError("No default microphone found") from exc
    info = DeviceInfo.from_raw(raw)
    log.info("Microphone device: %s (%d Hz, %d ch)",
             info.name, info.sample_rate, info.channels)
    return info


def describe_devices() -> str:
    """Human-readable device report, for `scribe devices`."""
    pa = pyaudio.PyAudio()
    lines: list[str] = []
    try:
        try:
            lines.append(f"Loopback (Others): {find_loopback_device(pa)}")
        except DeviceError as exc:
            lines.append(f"Loopback (Others): NOT FOUND — {exc}")
        try:
            lines.append(f"Microphone (Me):   {find_microphone(pa)}")
        except DeviceError as exc:
            lines.append(f"Microphone (Me):   NOT FOUND — {exc}")
    finally:
        pa.terminate()
    return "\n".join(lines)
