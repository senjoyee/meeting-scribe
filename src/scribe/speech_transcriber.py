"""Azure AI Speech "fast transcription" (replaces the retiring whisper model).

Each long window WAV (see windows.py) is uploaded in ONE request and the JSON
answer is cached next to the WAV. It follows the same rules as transcriber.py:

* the cache makes the pipeline resumable (re-running uploads nothing that
  already succeeded);
* the cache is keyed by a fingerprint of everything that decides the text, so
  a stale file is never reused;
* the API key comes only from the environment and is never logged.

Retry/backoff helpers are reused from transcriber.py rather than copied.

Response shape assumed (Speech fast transcription, api-version 2025-10-15):

    {"durationMilliseconds": 123,
     "combinedPhrases": [{"channel": 0, "text": "..."}],
     "phrases": [{"channel": 0, "offsetMilliseconds": 1000,
                  "durationMilliseconds": 2500, "text": "...",
                  "words": [...], "locale": "en-GB", "confidence": 0.9,
                  "speaker": 1}]}

`speaker` is present only when diarization was requested. Per-word `words`
arrays are huge and unused, so they are dropped before the result is cached.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from . import transcriber as _t
from .chunker import Segment
from .transcriber import (
    API_KEY_ENV,
    AuthError,
    TranscriptionError,
    fingerprint,
    get_api_key,
)

log = logging.getLogger(__name__)

ENGINE_NAME = "azure_speech"
_BLOCK = 1024 * 1024  # upload read size: 1 MiB at a time keeps memory flat


# -- request building ------------------------------------------------------


def _phrases(cfg) -> list[str]:
    """Vocabulary hint split on commas: trimmed, empties dropped."""
    hint = (cfg.pipeline or {}).get("vocabulary_hint") or ""
    return [p.strip() for p in str(hint).split(",") if p.strip()]


def build_definition(stream: str, cfg) -> dict:
    """The `definition` JSON part of the request. Pure, so easy to test.

    Diarization (who spoke) is only asked for on the "sys" stream: the mic
    stream is one person by construction, so it would only add cost.
    """
    definition: dict = {
        "locales": [cfg.azure_speech.locale],
        "profanityFilterMode": "None",  # never censor a meeting transcript
    }
    phrases = _phrases(cfg)
    if phrases:
        definition["phraseList"] = {"phrases": phrases}
    if stream == "sys" and cfg.diarization.enabled:
        definition["diarization"] = {
            "enabled": True,
            "maxSpeakers": int(cfg.diarization.max_speakers),
        }
    return definition


def speech_url(cfg) -> str:
    return (
        f"{cfg.effective_speech_endpoint}/speechtotext/transcriptions:transcribe"
        f"?api-version={cfg.azure_speech.api_version}"
    )


def check_endpoint(cfg) -> str:
    endpoint = cfg.effective_speech_endpoint
    if not endpoint or "<" in endpoint:
        raise TranscriptionError(
            "No Speech endpoint: set azure_speech.endpoint (or "
            f"azure_openai.endpoint) in config.yaml (found {endpoint!r})."
        )
    return endpoint


class _MultipartReader:
    """A file-like multipart/form-data body that streams the WAV from disk.

    Why: a 2-hour window is ~230 MB. `requests`' `files=` would be fine on
    memory for the file itself but cannot give us the exact Content-Length
    for a hand-ordered body, and building the body as bytes would load all of
    it. This object yields: preamble bytes, then the file in blocks, then the
    closing bytes. Parts are `audio` first, then `definition`.

    `requests` needs `__len__` (to send Content-Length), `__iter__` (to treat
    it as a stream) and `read`.
    """

    def __init__(self, audio_path: Path, definition: dict,
                 boundary: str | None = None):
        self.audio_path = Path(audio_path)
        self.boundary = boundary or uuid.uuid4().hex
        self.content_type = f"multipart/form-data; boundary={self.boundary}"
        b = self.boundary
        name = self.audio_path.name.replace('"', "")
        self._head = (
            f"--{b}\r\n"
            f'Content-Disposition: form-data; name="audio"; filename="{name}"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        self._tail = (
            f"\r\n--{b}\r\n"
            'Content-Disposition: form-data; name="definition"\r\n'
            "Content-Type: application/json\r\n\r\n"
            f"{json.dumps(definition, ensure_ascii=False)}"
            f"\r\n--{b}--\r\n"
        ).encode("utf-8")
        self._file_size = self.audio_path.stat().st_size
        self._total = len(self._head) + self._file_size + len(self._tail)
        self._pos = 0          # bytes handed out so far
        self._fh = None

    def __len__(self) -> int:
        return self._total

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = self._total - self._pos
        out = bytearray()
        head_len = len(self._head)
        file_end = head_len + self._file_size
        while len(out) < n and self._pos < self._total:
            want = n - len(out)
            if self._pos < head_len:
                piece = self._head[self._pos:self._pos + want]
            elif self._pos < file_end:
                if self._fh is None:
                    self._fh = self.audio_path.open("rb")
                piece = self._fh.read(min(want, file_end - self._pos))
                if not piece:
                    # File shrank under us: fail loudly instead of sending a
                    # body shorter than the Content-Length we promised.
                    raise OSError(f"{self.audio_path.name} ended early")
                if self._pos + len(piece) >= file_end:
                    self.close()
            else:
                piece = self._tail[self._pos - file_end:self._pos - file_end + want]
            out += piece
            self._pos += len(piece)
        return bytes(out)

    def __iter__(self):
        while True:
            block = self.read(_BLOCK)
            if not block:
                return
            yield block

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


# -- cache -----------------------------------------------------------------

_META_KEYS = ("_source", "_fingerprint")


def cache_path(segment: Segment) -> Path:
    """`<window>.json` beside the window WAV in segments_speech/."""
    return segment.path.with_suffix(".json")


def source_description(segment: Segment, cfg) -> dict:
    """Everything that decides what this window's transcript says."""
    return {
        "engine": ENGINE_NAME,
        "api_version": cfg.azure_speech.api_version,
        "locale": cfg.azure_speech.locale,
        # Only the sys stream is ever diarized (see build_definition). The mic
        # stream therefore always records False, so toggling diarization
        # never invalidates (and re-bills) the mic cache. With diarization
        # off, both fingerprints are identical to before this change.
        "diarization": (bool(cfg.diarization.enabled)
                        if segment.stream == "sys" else False),
        "max_speakers": int(cfg.diarization.max_speakers),
        "phrases": _phrases(cfg),
        "chunks": list(segment.sources),
        "start": segment.start_abs.isoformat(),
        "duration_s": round(segment.duration_s, 3),
        "window_minutes": float(cfg.azure_speech.window_minutes),
        "window_overlap_minutes": float(cfg.azure_speech.window_overlap_minutes),
    }


def _strip_words(value):
    """Remove every "words" key at any depth (they dwarf the useful text)."""
    if isinstance(value, dict):
        return {k: _strip_words(v) for k, v in value.items() if k != "words"}
    if isinstance(value, list):
        return [_strip_words(v) for v in value]
    return value


def _read_cache(segment: Segment, cfg) -> dict | None:
    """Cached result if valid for this window and config, else None.

    Unlike transcriber.py there is no "legacy file, trust once" rule: no Speech
    cache existed before fingerprints did, so a file without one is invalid.
    """
    path = cache_path(segment)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.info("cache unreadable for %s, re-transcribing", segment.name)
        return None
    if not isinstance(payload, dict) or "_source" not in payload:
        return None
    if payload.get("_fingerprint") != fingerprint(source_description(segment, cfg)):
        log.info("cache stale for %s, re-transcribing", segment.name)
        return None
    return {k: v for k, v in payload.items() if k not in _META_KEYS}


def has_valid_cache(segment: Segment, cfg) -> bool:
    return _read_cache(segment, cfg) is not None


# -- transcription ---------------------------------------------------------


def _post_once(url: str, api_key: str, wav: Path, definition: dict,
               timeout: float):
    """One upload attempt. A fresh reader each time: a reader is single-use."""
    reader = _MultipartReader(wav, definition)
    try:
        return requests.post(
            url,
            data=reader,
            headers={
                "Ocp-Apim-Subscription-Key": api_key,
                "Content-Type": reader.content_type,
                "Content-Length": str(len(reader)),
            },
            timeout=timeout,
        )
    finally:
        reader.close()


def _raise_for_status(response, name: str, cfg) -> None:
    """Non-retryable HTTP outcomes. Returns normally for ok/retryable ones."""
    code = response.status_code
    if code in (401, 403):
        raise AuthError(
            f"Azure Speech rejected the credentials ({code}). "
            f"Check {API_KEY_ENV} and that the endpoint is correct."
        )
    if code == 404:
        raise TranscriptionError(
            f"Speech endpoint or api-version not found (404) at "
            f"{cfg.effective_speech_endpoint}. Check azure_speech.endpoint and "
            "api_version, and that the resource is AIServices/Speech."
        )


def transcribe_window(
    segment: Segment, cfg, api_key: str, force: bool = False
) -> dict:
    """Transcribe one window, using the on-disk cache when possible."""
    if not force:
        hit = _read_cache(segment, cfg)
        if hit is not None:
            log.debug("%s: using cached transcription", segment.name)
            return hit

    url = speech_url(cfg)
    definition = build_definition(segment.stream, cfg)
    timeout = float(cfg.azure_speech.request_timeout_s)

    last_error: Exception | None = None
    for attempt in range(1, _t.MAX_ATTEMPTS + 1):
        try:
            response = _post_once(url, api_key, segment.path, definition, timeout)
        except (requests.RequestException, OSError) as exc:
            last_error = exc
            log.warning("%s: network error (%s), attempt %d/%d",
                        segment.name, exc, attempt, _t.MAX_ATTEMPTS)
            _t._sleep_backoff(attempt)
            continue

        _raise_for_status(response, segment.name, cfg)
        if response.status_code == 429 or response.status_code >= 500:
            retry_after = _t._retry_after_seconds(response)
            log.warning("%s: HTTP %d, attempt %d/%d, waiting %.0fs",
                        segment.name, response.status_code, attempt,
                        _t.MAX_ATTEMPTS, retry_after or _t._backoff(attempt))
            _t._sleep_backoff(attempt, retry_after)
            last_error = TranscriptionError(f"HTTP {response.status_code}")
            continue
        if not response.ok:
            raise TranscriptionError(
                f"{segment.name}: HTTP {response.status_code} {response.text[:300]}"
            )

        result = _strip_words(response.json())
        # Cache before returning: a crash after this point must not cost a
        # paid upload.
        source = source_description(segment, cfg)
        _t._write_cache_file(cache_path(segment), {
            **result, "_source": source, "_fingerprint": fingerprint(source)})
        log.info("%s: transcribed (%.1fs audio)", segment.name, segment.duration_s)
        return result

    raise TranscriptionError(
        f"{segment.name}: giving up after {_t.MAX_ATTEMPTS} attempts ({last_error})"
    )


def transcribe_all_speech(
    segments: list[Segment], cfg, parallel: int = 2
) -> dict[str, dict]:
    """Transcribe every non-silent window. Returns {segment.name: response}.

    Same contract as transcriber.transcribe_all: silent windows are skipped,
    individual failures are logged and left out, and only "everything failed"
    raises.
    """
    check_endpoint(cfg)
    api_key = get_api_key()
    todo = [s for s in segments if not s.is_silent]
    skipped = len(segments) - len(todo)
    if skipped:
        log.info("Skipping %d silent window(s)", skipped)
    if not todo:
        return {}

    cached = sum(1 for s in todo if has_valid_cache(s, cfg))
    if cached:
        log.info("Resuming: %d/%d window(s) already transcribed",
                 cached, len(todo))

    results: dict[str, dict] = {}
    errors: list[Exception] = []

    def work(seg: Segment):
        try:
            results[seg.name] = transcribe_window(seg, cfg, api_key)
        except AuthError:
            raise  # no point retrying the rest
        except TranscriptionError as exc:
            log.error("%s", exc)
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=max(1, int(parallel))) as pool:
        list(pool.map(work, todo))

    if errors and not results:
        raise TranscriptionError(
            f"All {len(todo)} window(s) failed. Audio is retained; "
            "fix the problem and re-run `scribe process` to resume."
        )
    if errors:
        log.warning("%d window(s) failed; transcript will have gaps. "
                    "Re-run `scribe process` to retry just those.", len(errors))
    return results


def probe_diarization(cfg, wav: Path) -> dict:
    """ONE paid upload of `wav` with diarization forced on; returns the reply.

    Why: before relying on speaker labels we want to see the real response
    shape from Azure. Nothing is cached and there are no retries, so it can
    never cost more than one request. Config is not modified.
    """
    endpoint = check_endpoint(cfg)
    api_key = get_api_key()
    definition = build_definition("sys", cfg)
    # Same key shape build_definition uses, but on regardless of config.
    definition["diarization"] = {
        "enabled": True,
        "maxSpeakers": int(cfg.diarization.max_speakers),
    }
    try:
        response = _post_once(speech_url(cfg), api_key, Path(wav), definition,
                              float(cfg.azure_speech.request_timeout_s))
    except (requests.RequestException, OSError) as exc:
        raise TranscriptionError(f"Could not reach {endpoint}: {exc}") from exc
    _raise_for_status(response, Path(wav).name, cfg)
    if not response.ok:
        raise TranscriptionError(
            f"HTTP {response.status_code} {response.text[:300]}")
    return _strip_words(response.json())


def describe_phrases(resp: dict) -> dict:
    """Summarise the speaker labels in a Speech response. Pure function.

    Speaker ids start at 0, so "has a speaker" means "key present and not
    None" - never a truthiness test, which would drop speaker 0.
    """
    phrases = resp.get("phrases") if isinstance(resp, dict) else None
    if not isinstance(phrases, list):
        phrases = []
    speakers = []
    for p in phrases:
        if isinstance(p, dict) and p.get("speaker") is not None:
            speakers.append(p["speaker"])
    first = phrases[0] if phrases else None
    try:
        distinct = sorted(set(speakers))
    except TypeError:  # mixed types that cannot be ordered
        distinct = sorted(set(speakers), key=repr)
    numeric = [x for x in speakers
               if isinstance(x, (int, float)) and not isinstance(x, bool)]
    return {
        "phrase_count": len(phrases),
        "with_speaker_count": len(speakers),
        "distinct_speakers": distinct,
        "speaker_types": sorted({type(x).__name__ for x in speakers}),
        "min_speaker": min(numeric) if numeric else None,
        "first_phrase_keys": sorted(first) if isinstance(first, dict) else [],
    }


def check_connectivity(cfg) -> str:
    """Verify endpoint + key with a one-second silent WAV (no real meeting).

    Returns an OK message; raises AuthError / TranscriptionError otherwise
    (same convention as transcriber.check_connectivity).
    """
    endpoint = check_endpoint(cfg)
    api_key = get_api_key()

    fd, name = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    probe = Path(name)
    try:
        with wave.open(str(probe), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(bytes(32000))
        try:
            response = _post_once(
                speech_url(cfg), api_key, probe,
                build_definition("mic", cfg), 60,
            )
        except requests.RequestException as exc:
            raise TranscriptionError(f"Could not reach {endpoint}: {exc}") from exc
    finally:
        probe.unlink(missing_ok=True)

    if response.status_code in (401, 403):
        raise AuthError(
            f"Speech key rejected ({response.status_code}). Check {API_KEY_ENV}."
        )
    if response.status_code == 404:
        raise TranscriptionError(
            "Speech endpoint/api-version not found (404) - is the resource "
            "AIServices? Check azure_speech.endpoint and api_version."
        )
    if not response.ok:
        raise TranscriptionError(f"HTTP {response.status_code}: {response.text[:300]}")
    return (f"OK - reached Azure Speech at {endpoint} "
            f"(api-version {cfg.azure_speech.api_version})")
