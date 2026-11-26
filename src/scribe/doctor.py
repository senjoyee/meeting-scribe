"""`scribe doctor` - check that this machine is set up correctly.

Written for the moving-to-a-new-laptop case. Setting this tool up touches five
separate things (Python, audio devices, config, a secret, a vault folder) and
each fails differently. Rather than discovering them one at a time over a
morning, doctor checks all of them and says which are wrong.

Every check returns a status and an actionable next step. A check that says
"FAIL" without telling you what to type is not worth running.
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class Level(Enum):
    OK = "OK"
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass
class Check:
    name: str
    level: Level
    detail: str
    fix: str = ""


def _python() -> Check:
    v = sys.version_info
    version = f"{v.major}.{v.minor}.{v.micro}"
    if v < (3, 11):
        return Check("Python", Level.FAIL, f"{version} is too old",
                     "Install Python 3.11 or newer.")
    return Check("Python", Level.OK, version)


def _dependencies() -> Check:
    missing = []
    for module, package in (
        ("pyaudiowpatch", "pyaudiowpatch"), ("yaml", "pyyaml"),
        ("requests", "requests"), ("pystray", "pystray"), ("PIL", "pillow"),
        ("audioop", "audioop-lts"),
    ):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    if missing:
        return Check("Dependencies", Level.FAIL, f"missing: {', '.join(missing)}",
                     "Run: pip install -e .   (or: pipx install .)")
    return Check("Dependencies", Level.OK, "all present")


def _config() -> tuple[Check, object | None]:
    from .config import ConfigError, config_search_path, load_config

    try:
        cfg = load_config()
    except ConfigError as exc:
        searched = ", ".join(p.name for p in config_search_path())
        return Check("Config", Level.FAIL, str(exc).split("\n")[0],
                     f"Run: scribe init-config   (searched: {searched})"), None
    return Check("Config", Level.OK, str(cfg.source_path)), cfg


def _endpoint(cfg) -> Check:
    endpoint = str((cfg.azure_openai or {}).get("endpoint", ""))
    if not endpoint or "<" in endpoint:
        return Check("Azure endpoint", Level.FAIL, f"not set ({endpoint or 'empty'})",
                     "Set azure_openai.endpoint in config.yaml.")
    return Check("Azure endpoint", Level.OK, endpoint)


def _api_key() -> Check:
    from .envfile import API_KEY_NAMES, env_search_path, load_env_file, resolve_api_key

    load_env_file()
    key, found_as = resolve_api_key()
    if not key:
        places = ", ".join(str(p) for p in env_search_path())
        return Check("API key", Level.FAIL, "not found",
                     f"Set {API_KEY_NAMES[0]} in your environment or a .env "
                     f"file. Looked in: {places}")
    if key.startswith("http"):
        # The exact mistake made on this machine: the endpoint URL pasted in
        # where the key belongs.
        return Check("API key", Level.FAIL,
                     f"{found_as} looks like a URL, not a key",
                     "Paste the key from Azure portal > your resource > "
                     "Keys and Endpoint.")
    return Check("API key", Level.OK, f"found in {found_as} ({len(key)} chars)")


def _devices() -> Check:
    try:
        import pyaudiowpatch as pyaudio

        from .devices import DeviceError, find_loopback_device, find_microphone
    except ImportError:
        return Check("Audio devices", Level.FAIL, "pyaudiowpatch not installed",
                     "Run: pip install -e .")

    pa = pyaudio.PyAudio()
    try:
        try:
            loopback = find_loopback_device(pa)
        except DeviceError as exc:
            return Check("Audio devices", Level.FAIL, f"no loopback: {exc}",
                         "Check a playback device is enabled in Windows sound "
                         "settings.")
        try:
            mic = find_microphone(pa)
        except DeviceError as exc:
            return Check("Audio devices", Level.WARN, f"no microphone: {exc}",
                         "Only the far side would be recorded.")
    finally:
        pa.terminate()
    return Check("Audio devices", Level.OK,
                 f"loopback '{loopback.name}'; mic '{mic.name}'")


def _vault(cfg) -> Check:
    folder = str((cfg.output or {}).get("folder", ""))
    if not folder or "<" in folder:
        return Check("Notes folder", Level.FAIL, f"not set ({folder or 'empty'})",
                     "Set output.folder in config.yaml.")
    path = Path(folder)
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".scribe-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return Check("Notes folder", Level.FAIL, f"{path} is not writable: {exc}",
                     "Point output.folder somewhere writable.")
    return Check("Notes folder", Level.OK, str(path))


def _disk() -> Check:
    from .diskguard import free_gb
    from .paths import raw_dir

    free = free_gb(raw_dir())
    if free < 5:
        return Check("Disk space", Level.WARN, f"{free:.1f} GB free",
                     "An 8-hour recording needs roughly 2 GB.")
    return Check("Disk space", Level.OK, f"{free:.1f} GB free")


def _autostart() -> Check:
    from .autostart import is_enabled, resolve_target

    if not is_enabled():
        return Check("Autostart", Level.WARN, "not enabled",
                     "Run: scribe autostart --enable")
    target = resolve_target()
    if not target.console_free:
        return Check("Autostart", Level.WARN,
                     "enabled, but would open a console window",
                     "Reinstall so scribe-tray.exe exists: pip install -e .")
    return Check("Autostart", Level.OK, target.describe())


def run_checks(check_azure: bool = False) -> list[Check]:
    checks = [_python(), _dependencies()]
    config_check, cfg = _config()
    checks.append(config_check)

    if cfg is not None:
        checks += [_endpoint(cfg), _api_key(), _vault(cfg)]
    checks += [_devices(), _disk(), _autostart()]

    if check_azure and cfg is not None:
        from .transcriber import AzureConfig, TranscriptionError, check_connectivity

        # The whisper probe only matters while whisper is the engine in use
        # (it retires on 2026-12-15); otherwise probe Azure Speech instead.
        engine = getattr(getattr(cfg, "transcription", None), "engine", "azure_openai")
        if engine == "azure_speech":
            from .speech_transcriber import check_connectivity as check_speech

            try:
                checks.append(Check("Azure Speech reachable", Level.OK,
                                    check_speech(cfg)))
            except TranscriptionError as exc:
                checks.append(Check(
                    "Azure Speech reachable", Level.FAIL, str(exc),
                    "Fix azure_speech.endpoint / api_version or the key above."))
        else:
            try:
                detail = check_connectivity(AzureConfig.from_config(cfg))
                checks.append(Check("Azure reachable", Level.OK, detail))
            except TranscriptionError as exc:
                checks.append(Check("Azure reachable", Level.FAIL, str(exc),
                                    "Fix the endpoint, deployment or key above."))
    return checks


def report(checks: list[Check]) -> int:
    """Print the checks. Returns a shell exit code."""
    width = max(len(c.name) for c in checks)
    for check in checks:
        print(f"  [{check.level.value:4}] {check.name:<{width}}  {check.detail}")
        if check.fix and check.level is not Level.OK:
            print(f"         {' ' * width}  -> {check.fix}")

    failures = sum(1 for c in checks if c.level is Level.FAIL)
    warnings = sum(1 for c in checks if c.level is Level.WARN)
    print()
    if failures:
        print(f"{failures} problem(s) to fix, {warnings} warning(s).")
        return 1
    if warnings:
        print(f"Ready, with {warnings} warning(s).")
        return 0
    print("Everything checks out.")
    return 0
