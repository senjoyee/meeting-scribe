"""Load and validate config.yaml (spec §6, NFR-6).

Config holds tunables only. Secrets come from the environment (NFR-2) and are
deliberately not represented here, so there is no code path that could ever
write a key into a file or a log line.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigError(Exception):
    """Raised when config.yaml is missing, malformed, or has bad values."""


@dataclass
class CaptureConfig:
    chunk_seconds: int = 60
    sample_rate_out: int = 16000
    keep_awake: bool = True
    min_free_disk_gb_warn: float = 5.0
    min_free_disk_gb_stop: float = 1.0


@dataclass
class Config:
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    # v0.1 only consumes `capture`. The remaining sections are kept as raw
    # dicts so nothing is lost on load/save, and get typed as each milestone
    # starts using them.
    azure_openai: dict[str, Any] = field(default_factory=dict)
    pipeline: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    ui: dict[str, Any] = field(default_factory=dict)
    source_path: Path | None = None


def default_config_path() -> Path:
    """config.yaml sits next to the project root (NFR-6: one file of truth)."""
    # src/scribe/config.py -> src/scribe -> src -> <repo root>
    return Path(__file__).resolve().parents[2] / "config.yaml"


def load_config(path: Path | str | None = None) -> Config:
    path = Path(path) if path else default_config_path()
    if not path.exists():
        raise ConfigError(f"config.yaml not found at {path}")

    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level")

    cap_raw = raw.get("capture") or {}
    if not isinstance(cap_raw, dict):
        raise ConfigError("`capture:` must be a mapping")

    cap = CaptureConfig(
        chunk_seconds=int(cap_raw.get("chunk_seconds", 60)),
        sample_rate_out=int(cap_raw.get("sample_rate_out", 16000)),
        keep_awake=bool(cap_raw.get("keep_awake", True)),
        min_free_disk_gb_warn=float(cap_raw.get("min_free_disk_gb_warn", 5)),
        min_free_disk_gb_stop=float(cap_raw.get("min_free_disk_gb_stop", 1)),
    )
    _validate_capture(cap)

    return Config(
        capture=cap,
        azure_openai=raw.get("azure_openai") or {},
        pipeline=raw.get("pipeline") or {},
        output=raw.get("output") or {},
        ui=raw.get("ui") or {},
        source_path=path,
    )


def _validate_capture(cap: CaptureConfig) -> None:
    """Fail loudly at startup rather than producing a broken 8-hour recording."""
    if not 5 <= cap.chunk_seconds <= 600:
        raise ConfigError(
            f"capture.chunk_seconds must be between 5 and 600 (got {cap.chunk_seconds})"
        )
    if cap.sample_rate_out not in (8000, 16000, 22050, 24000, 44100, 48000):
        raise ConfigError(
            f"capture.sample_rate_out {cap.sample_rate_out} is not a supported rate"
        )
    if cap.min_free_disk_gb_stop > cap.min_free_disk_gb_warn:
        raise ConfigError(
            "capture.min_free_disk_gb_stop must not exceed min_free_disk_gb_warn"
        )
