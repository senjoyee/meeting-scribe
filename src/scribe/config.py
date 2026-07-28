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


CONFIG_NAME = "config.yaml"


def repo_config_path() -> Path:
    """config.yaml at the project root, used when running from a checkout."""
    # src/scribe/config.py -> src/scribe -> src -> <repo root>
    return Path(__file__).resolve().parents[2] / CONFIG_NAME


def user_config_path() -> Path:
    """%LOCALAPPDATA%\\MeetingScribe\\config.yaml.

    This is where config lives once the tool is installed (pipx, or a frozen
    exe), because the repo root does not exist then — the package sits in
    site-packages and `parents[2]` would point somewhere meaningless.
    """
    from .paths import app_data_dir

    return app_data_dir() / CONFIG_NAME


def config_search_path() -> list[Path]:
    """Where config.yaml is looked for, in order of precedence.

    The user copy wins so an installed tool can be reconfigured without
    touching the checkout, but a checkout still works with no setup at all.
    """
    return [user_config_path(), repo_config_path()]


def default_config_path() -> Path:
    """The config that would be loaded now, or where to create one."""
    for candidate in config_search_path():
        if candidate.exists():
            return candidate
    return user_config_path()


def load_config(path: Path | str | None = None) -> Config:
    if path:
        path = Path(path)
        if not path.exists():
            raise ConfigError(f"config.yaml not found at {path}")
    else:
        path = next((p for p in config_search_path() if p.exists()), None)
        if path is None:
            searched = "\n  ".join(str(p) for p in config_search_path())
            raise ConfigError(
                f"No {CONFIG_NAME} found. Looked in:\n  {searched}\n"
                "Run `scribe init-config` to create one."
            )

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

    cfg = Config(
        capture=cap,
        azure_openai=raw.get("azure_openai") or {},
        pipeline=raw.get("pipeline") or {},
        output=raw.get("output") or {},
        ui=raw.get("ui") or {},
        source_path=path,
    )
    _validate_pipeline(cfg.pipeline)
    _validate_ui(cfg.ui)
    return cfg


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


def _number(pipe: dict[str, Any], key: str, default: float) -> float:
    """Read a numeric setting, defaulting only when it is absent or null.

    Deliberately not `pipe.get(key, default) or default`: that treats 0 as
    absent, so `parallel_uploads: 0` would be silently rewritten to 4 instead
    of being reported as invalid. Silently ignoring what someone wrote in a
    config file is worse than refusing to start.
    """
    value = pipe.get(key)
    if value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"pipeline.{key} must be a number (got {value!r})") from exc


def _validate_pipeline(pipe: dict[str, Any]) -> None:
    """Catch typos at startup rather than 30 minutes into a meeting."""
    minutes = _number(pipe, "segment_max_minutes", 10)
    if not 0.05 <= minutes <= 60:
        raise ConfigError(
            f"pipeline.segment_max_minutes must be between 0.05 and 60 "
            f"(got {minutes})"
        )

    max_mb = _number(pipe, "segment_max_mb", 20)
    # Azure's audio endpoint rejects requests above 25 MB, so a larger value
    # here would produce uploads that always fail.
    if not 1 <= max_mb <= 24:
        raise ConfigError(
            f"pipeline.segment_max_mb must be between 1 and 24 - Azure rejects "
            f"requests over 25 MB (got {max_mb})"
        )

    uploads = _number(pipe, "parallel_uploads", 4)
    if not 1 <= uploads <= 16:
        raise ConfigError(
            f"pipeline.parallel_uploads must be between 1 and 16 (got {uploads})"
        )

    budget = _number(pipe, "summary_context_budget_tokens", 60000)
    if budget < 1000:
        raise ConfigError(
            f"pipeline.summary_context_budget_tokens is implausibly low "
            f"({budget:.0f}); every meeting would pay the map-reduce premium"
        )

    block = _number(pipe, "map_block_minutes", 30)
    if not 1 <= block <= 120:
        raise ConfigError(
            f"pipeline.map_block_minutes must be between 1 and 120 (got {block})"
        )


def _validate_ui(ui: dict[str, Any]) -> None:
    hotkey = ui.get("hotkey")
    if not hotkey:
        return
    # Parsing here means a bad hotkey is reported on startup by every command,
    # not only when the tray happens to run.
    from .hotkey import HotkeyError, parse_hotkey

    try:
        parse_hotkey(str(hotkey))
    except HotkeyError as exc:
        raise ConfigError(f"ui.hotkey is invalid: {exc}") from exc
