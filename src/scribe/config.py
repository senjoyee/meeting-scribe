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


ENGINES = ("azure_speech", "azure_openai")


@dataclass
class TranscriptionConfig:
    # Which service turns audio into text. `azure_openai` is the old whisper
    # path, which Azure retires on 2026-12-15; kept so it can be switched back
    # to while it still works.
    engine: str = "azure_speech"


@dataclass
class AzureSpeechConfig:
    # Blank means "use azure_openai.endpoint" (same Azure resource).
    endpoint: str = ""
    api_version: str = "2025-10-15"
    locale: str = "en-GB"
    # Fast transcription takes up to 5 h per request, so audio is uploaded in
    # long windows rather than ~8-minute segments.
    window_minutes: float = 120
    # Phase 3 only: how much neighbouring windows share. 0 = no overlap.
    window_overlap_minutes: float = 3
    request_timeout_s: float = 900


@dataclass
class DiarizationConfig:
    # Diarization = labelling who spoke. Arrives in Phase 1b.
    enabled: bool = True
    max_speakers: int = 8          # a hint to the service, not a hard count
    min_speaker_seconds: float = 5  # less talk than this folds into "Others"


@dataclass
class Config:
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    transcription: TranscriptionConfig = field(default_factory=TranscriptionConfig)
    azure_speech: AzureSpeechConfig = field(default_factory=AzureSpeechConfig)
    diarization: DiarizationConfig = field(default_factory=DiarizationConfig)
    # v0.1 only consumes `capture`. The remaining sections are kept as raw
    # dicts so nothing is lost on load/save, and get typed as each milestone
    # starts using them.
    azure_openai: dict[str, Any] = field(default_factory=dict)
    pipeline: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    ui: dict[str, Any] = field(default_factory=dict)
    source_path: Path | None = None

    @property
    def effective_speech_endpoint(self) -> str:
        """The Speech endpoint to call: its own if set, else the OpenAI one.

        Both services usually live on one Azure AI Services resource, so a
        blank `azure_speech.endpoint` reuses `azure_openai.endpoint`.
        """
        own = (self.azure_speech.endpoint or "").strip()
        if own:
            return own.rstrip("/")
        return str(self.azure_openai.get("endpoint") or "").strip().rstrip("/")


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
        transcription=_load_transcription(raw),
        azure_speech=_load_azure_speech(raw),
        diarization=_load_diarization(raw),
        azure_openai=raw.get("azure_openai") or {},
        pipeline=raw.get("pipeline") or {},
        output=raw.get("output") or {},
        ui=raw.get("ui") or {},
        source_path=path,
    )
    _validate_pipeline(cfg.pipeline)
    _validate_ui(cfg.ui)
    return cfg


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"`{name}:` must be a mapping")
    return value


def _num(section: dict[str, Any], name: str, key: str, default: float) -> float:
    """Numeric setting that falls back only when absent or null (never 0)."""
    value = section.get(key)
    if value is None:
        return float(default)
    if isinstance(value, bool):
        raise ConfigError(f"{name}.{key} must be a number (got {value!r})")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name}.{key} must be a number (got {value!r})") from exc


def _load_transcription(raw: dict[str, Any]) -> TranscriptionConfig:
    sec = _section(raw, "transcription")
    engine = sec.get("engine")
    engine = TranscriptionConfig.engine if engine is None else str(engine).strip()
    if engine not in ENGINES:
        raise ConfigError(
            f"transcription.engine must be one of {', '.join(ENGINES)} "
            f"(got {engine!r})"
        )
    return TranscriptionConfig(engine=engine)


def _load_azure_speech(raw: dict[str, Any]) -> AzureSpeechConfig:
    sec = _section(raw, "azure_speech")
    d = AzureSpeechConfig()
    name = "azure_speech"

    def text(key: str, default: str) -> str:
        value = sec.get(key)
        return default if value is None else str(value).strip()

    locale = text("locale", d.locale)
    if not locale:
        raise ConfigError("azure_speech.locale must not be empty")

    window = _num(sec, name, "window_minutes", d.window_minutes)
    if not 10 <= window <= 240:
        raise ConfigError(
            f"azure_speech.window_minutes must be between 10 and 240 (got {window:g})"
        )
    overlap = _num(sec, name, "window_overlap_minutes", d.window_overlap_minutes)
    if not 0 <= overlap <= 10:
        raise ConfigError(
            f"azure_speech.window_overlap_minutes must be between 0 and 10 "
            f"(got {overlap:g})"
        )
    if overlap >= window:
        raise ConfigError(
            f"azure_speech.window_overlap_minutes ({overlap:g}) must be smaller "
            f"than window_minutes ({window:g})"
        )
    timeout = _num(sec, name, "request_timeout_s", d.request_timeout_s)
    if timeout <= 0:
        raise ConfigError(
            f"azure_speech.request_timeout_s must be above 0 (got {timeout:g})"
        )
    return AzureSpeechConfig(
        endpoint=text("endpoint", d.endpoint),
        api_version=text("api_version", d.api_version) or d.api_version,
        locale=locale,
        window_minutes=window,
        window_overlap_minutes=overlap,
        request_timeout_s=timeout,
    )


def _load_diarization(raw: dict[str, Any]) -> DiarizationConfig:
    sec = _section(raw, "diarization")
    d = DiarizationConfig()
    name = "diarization"
    enabled = sec.get("enabled")
    max_speakers = _num(sec, name, "max_speakers", d.max_speakers)
    if not 2 <= max_speakers <= 35 or max_speakers != int(max_speakers):
        raise ConfigError(
            f"diarization.max_speakers must be a whole number between 2 and 35 "
            f"(got {max_speakers:g})"
        )
    min_secs = _num(sec, name, "min_speaker_seconds", d.min_speaker_seconds)
    if min_secs < 0:
        raise ConfigError(
            f"diarization.min_speaker_seconds must not be negative (got {min_secs:g})"
        )
    return DiarizationConfig(
        enabled=d.enabled if enabled is None else bool(enabled),
        max_speakers=int(max_speakers),
        min_speaker_seconds=min_secs,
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
