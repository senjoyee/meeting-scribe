"""Azure OpenAI transcription (spec §5.4).

Uploads each segment to the resource's `audio/transcriptions` endpoint and
caches the response next to the segment. The cache is what makes the pipeline
resumable (ground rule 4, FR-11): re-running `scribe process` on a
half-transcribed session re-uploads nothing that already succeeded.

Secrets come only from the environment (NFR-2). Nothing here logs a key, and
the key never touches config.yaml or the manifest.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests

from .chunker import Segment
from .fsutil import replace_with_retry
from .envfile import API_KEY_NAMES, resolve_api_key

log = logging.getLogger(__name__)

API_KEY_ENV = API_KEY_NAMES[0]

# Retry policy for 429s and transient 5xx (§8). Segments are independent, so a
# stalled one never blocks the rest.
MAX_ATTEMPTS = 6
BASE_BACKOFF_S = 2.0
MAX_BACKOFF_S = 60.0
REQUEST_TIMEOUT_S = 300  # a 10-minute segment can take a while to process


class TranscriptionError(Exception):
    """Transcription failed in a way retrying will not fix."""


class AuthError(TranscriptionError):
    """Missing or rejected credentials."""


@dataclass
class AzureConfig:
    endpoint: str
    api_version: str
    deployment: str
    language: str | None = None
    vocabulary_hint: str | None = None

    @classmethod
    def from_config(cls, cfg) -> "AzureConfig":
        az = cfg.azure_openai
        endpoint = str(az.get("endpoint", "")).rstrip("/")
        if not endpoint or "<" in endpoint:
            raise TranscriptionError(
                "azure_openai.endpoint is not set in config.yaml "
                f"(found {endpoint!r}). Set it to your resource URL, e.g. "
                "https://my-resource.openai.azure.com"
            )
        return cls(
            endpoint=endpoint,
            api_version=str(az.get("api_version", "")),
            deployment=str(az.get("audio_deployment", "whisper")),
            language=(cfg.pipeline or {}).get("language") or None,
            vocabulary_hint=(cfg.pipeline or {}).get("vocabulary_hint") or None,
        )

    @property
    def url(self) -> str:
        return (
            f"{self.endpoint}/openai/deployments/{self.deployment}"
            f"/audio/transcriptions?api-version={self.api_version}"
        )


def get_api_key() -> str:
    key, found_as = resolve_api_key()
    if not key:
        raise AuthError(
            f"No Azure API key found. Set {API_KEY_ENV} in your environment, "
            "or put it in a .env file in the project root:\n"
            f"    {API_KEY_ENV}=<your-key>\n"
            f"(also accepted: {', '.join(API_KEY_NAMES[1:])})"
        )
    if found_as != API_KEY_ENV:
        log.debug("Using API key from %s", found_as)
    return key


def cache_path(segment: Segment) -> Path:
    """Where a segment's transcription result is remembered."""
    return segment.path.with_suffix(".json")


# Keys we add to the cached JSON. They are bookkeeping, not part of the API
# response, so they are stripped before anyone else sees the result.
_META_KEYS = ("_source", "_fingerprint")


def source_description(segment: Segment, az: AzureConfig) -> dict:
    """Everything that decides what the transcript of this segment says.

    Segment files are rebuilt and renamed on every run, so "sys_seg_0002" can
    cover different audio next time (after changing segment_max_minutes, or
    when a session gains chunks). The name alone is not a safe cache key; this
    description is. Change any of it and the old result must not be reused.
    """
    return {
        "chunks": list(segment.sources),
        "start": segment.start_abs.isoformat(),
        "duration_s": round(segment.duration_s, 3),
        "deployment": az.deployment,
        "language": az.language or "",
        "prompt": az.vocabulary_hint or "",
    }


def fingerprint(source: dict) -> str:
    """Stable hash of a source description (canonical JSON, sha256)."""
    canonical = json.dumps(source, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_cache_file(path: Path, payload: dict) -> None:
    # Unique temp name + atomic replace, so parallel workers or a crash can
    # never leave a half-written cache file.
    tmp = path.with_suffix(f".json.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_cache(segment: Segment, az: AzureConfig, stamp: bool) -> dict | None:
    """Return the cached result if it is valid for this segment, else None.

    `stamp=True` also upgrades a legacy cache file (see below) in place.
    """
    path = cache_path(segment)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.info("cache unreadable for %s, re-transcribing", segment.name)
        return None
    if not isinstance(payload, dict):
        return None

    current = fingerprint(source_description(segment, az))
    result = {k: v for k, v in payload.items() if k not in _META_KEYS}

    if "_source" not in payload:
        # Legacy file written before fingerprints existed. We cannot tell what
        # audio it came from. Trade-off: trust it once and stamp it with the
        # current fingerprint, so meetings that were already processed (and
        # paid for) are not re-billed. If such a file was already stale, the
        # damage is done; we can only protect from now on.
        if stamp:
            log.info("%s: legacy cache stamped with fingerprint %s",
                     segment.name, current[:12])
            _write_cache_file(path, {**result,
                                     "_source": source_description(segment, az),
                                     "_fingerprint": current})
        return result

    if payload.get("_fingerprint") != current:
        log.info("cache stale for %s, re-transcribing", segment.name)
        return None
    return result


def has_valid_cache(segment: Segment, az: AzureConfig) -> bool:
    """True if a stored result exists AND matches this segment and config.

    Use this instead of `cache_path(...).exists()`: a file can exist and still
    belong to different audio.
    """
    return _read_cache(segment, az, stamp=False) is not None


def transcribe_segment(
    segment: Segment, az: AzureConfig, api_key: str, force: bool = False
) -> dict:
    """Transcribe one segment, using the on-disk cache when possible."""
    cached = cache_path(segment)
    if not force:
        hit = _read_cache(segment, az, stamp=True)
        if hit is not None:
            log.debug("%s: using cached transcription", segment.name)
            return hit

    data = {"response_format": "verbose_json"}
    if az.language:
        data["language"] = az.language
    if az.vocabulary_hint:
        # Seeding domain vocabulary measurably reduces mis-transcribed jargon.
        data["prompt"] = az.vocabulary_hint

    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with segment.path.open("rb") as fh:
                response = requests.post(
                    az.url,
                    headers={"api-key": api_key},
                    files={"file": (segment.path.name, fh, "audio/wav")},
                    data=data,
                    timeout=REQUEST_TIMEOUT_S,
                )
        except requests.RequestException as exc:
            last_error = exc
            log.warning("%s: network error (%s), attempt %d/%d",
                        segment.name, exc, attempt, MAX_ATTEMPTS)
            _sleep_backoff(attempt)
            continue

        if response.status_code in (401, 403):
            raise AuthError(
                f"Azure rejected the credentials ({response.status_code}). "
                f"Check {API_KEY_ENV} and that the endpoint is correct."
            )
        if response.status_code == 404:
            raise TranscriptionError(
                f"Deployment '{az.deployment}' not found at {az.endpoint} "
                f"(404). Check azure_openai.audio_deployment and api_version."
            )
        if response.status_code == 429 or response.status_code >= 500:
            retry_after = _retry_after_seconds(response)
            log.warning("%s: HTTP %d, attempt %d/%d, waiting %.0fs",
                        segment.name, response.status_code, attempt,
                        MAX_ATTEMPTS, retry_after or _backoff(attempt))
            _sleep_backoff(attempt, retry_after)
            last_error = TranscriptionError(f"HTTP {response.status_code}")
            continue
        if not response.ok:
            raise TranscriptionError(
                f"{segment.name}: HTTP {response.status_code} {response.text[:300]}"
            )

        result = response.json()
        # Write the cache before returning: a crash after this point must not
        # cost a paid upload.
        source = source_description(segment, az)
        _write_cache_file(cached, {**result, "_source": source,
                                   "_fingerprint": fingerprint(source)})
        log.info("%s: transcribed (%.1fs audio)", segment.name, segment.duration_s)
        return result

    raise TranscriptionError(
        f"{segment.name}: giving up after {MAX_ATTEMPTS} attempts ({last_error})"
    )


def transcribe_all(
    segments: list[Segment], az: AzureConfig, workers: int = 4
) -> dict[str, dict]:
    """Transcribe every non-silent segment, in parallel.

    Returns {segment.name: response}. Silent segments are skipped entirely —
    they cost money and produce hallucinated text (§8).
    """
    api_key = get_api_key()
    todo = [s for s in segments if not s.is_silent]
    skipped = len(segments) - len(todo)
    if skipped:
        log.info("Skipping %d silent segment(s)", skipped)
    if not todo:
        return {}

    cached = sum(1 for s in todo if has_valid_cache(s, az))
    if cached:
        log.info("Resuming: %d/%d segment(s) already transcribed",
                 cached, len(todo))

    results: dict[str, dict] = {}
    errors: list[Exception] = []

    def work(seg: Segment):
        try:
            results[seg.name] = transcribe_segment(seg, az, api_key)
        except AuthError:
            raise  # no point retrying the rest
        except TranscriptionError as exc:
            log.error("%s", exc)
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(work, todo))

    if errors and not results:
        raise TranscriptionError(
            f"All {len(todo)} segment(s) failed. Audio is retained; "
            "fix the problem and re-run `scribe process` to resume."
        )
    if errors:
        log.warning("%d segment(s) failed; transcript will have gaps. "
                    "Re-run `scribe process` to retry just those.", len(errors))
    return results


def estimate_minutes(segments: list[Segment]) -> float:
    """Billable audio minutes, for the cost log (NFR-5)."""
    return sum(s.duration_s for s in segments if not s.is_silent) / 60


def check_connectivity(az: AzureConfig) -> str:
    """Verify endpoint + key without uploading a real meeting.

    Sends a one-second silent WAV. A 200 or a 400-level complaint about the
    audio both prove we reached the right deployment with valid credentials.
    """
    import io
    import wave as wave_mod

    api_key = get_api_key()
    buf = io.BytesIO()
    with wave_mod.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(32000))
    buf.seek(0)

    try:
        response = requests.post(
            az.url,
            headers={"api-key": api_key},
            files={"file": ("probe.wav", buf, "audio/wav")},
            data={"response_format": "verbose_json"},
            timeout=60,
        )
    except requests.RequestException as exc:
        raise TranscriptionError(f"Could not reach {az.endpoint}: {exc}") from exc

    if response.status_code in (401, 403):
        raise AuthError(f"Credentials rejected ({response.status_code}).")
    if response.status_code == 404:
        raise TranscriptionError(
            f"Deployment '{az.deployment}' not found (404). Check "
            "audio_deployment and api_version in config.yaml."
        )
    if not response.ok:
        raise TranscriptionError(f"HTTP {response.status_code}: {response.text[:300]}")
    return f"OK - reached deployment '{az.deployment}' at {az.endpoint}"


def _backoff(attempt: int) -> float:
    # Exponential with jitter, so parallel workers do not retry in lockstep.
    return min(MAX_BACKOFF_S, BASE_BACKOFF_S * 2 ** (attempt - 1)) * (
        0.5 + random.random() / 2
    )


def _retry_after_seconds(response) -> float | None:
    value = response.headers.get("Retry-After")
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _sleep_backoff(attempt: int, retry_after: float | None = None) -> None:
    time.sleep(retry_after if retry_after is not None else _backoff(attempt))
