"""Azure Speech transcriber: request body, definition, cache and retries.

All offline: `requests.post` is replaced by a stub that reads the streamed
body the same way a real HTTP client would.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from scribe.chunker import Segment
from scribe.config import AzureSpeechConfig, Config, DiarizationConfig
from scribe.speech_transcriber import (
    _MultipartReader,
    build_definition,
    cache_path,
    describe_phrases,
    has_valid_cache,
    probe_diarization,
    source_description,
    transcribe_all_speech,
    transcribe_window,
)
from scribe.transcriber import AuthError, TranscriptionError

T0 = datetime(2026, 11, 26, 9, 0, 0, tzinfo=timezone.utc)


def make_cfg(**kw):
    cfg = Config(
        azure_openai={"endpoint": "https://example.cognitiveservices.azure.com"},
        pipeline=kw.pop("pipeline", {}),
        azure_speech=AzureSpeechConfig(),
        diarization=DiarizationConfig(enabled=False),
    )
    for key, value in kw.items():
        section, attr = key.split("__")
        setattr(getattr(cfg, section), attr, value)
    return cfg


def make_window(tmp_path, chunks=("sys_0001.wav",), stream="sys", payload=None):
    path = tmp_path / f"{stream}_win_0001.wav"
    path.write_bytes(payload if payload is not None else b"RIFF fake wav payload")
    return Segment(index=1, stream=stream, path=path, start_abs=T0,
                   duration_s=60.0, peak_rms=2000, sources=list(chunks))


def reference_body(boundary, filename, audio, definition):
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="audio"; filename="{filename}"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode() + audio + (
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="definition"\r\n'
        "Content-Type: application/json\r\n\r\n"
        f"{json.dumps(definition, ensure_ascii=False)}"
        f"\r\n--{boundary}--\r\n"
    ).encode()


# -- multipart reader --------------------------------------------------------


def test_reader_bytes_equal_reference_body_and_len_is_right(tmp_path):
    audio = bytes(range(256)) * 50
    wav = tmp_path / "w.wav"
    wav.write_bytes(audio)
    definition = {"locales": ["en-GB"]}
    reader = _MultipartReader(wav, definition, boundary="BOUND")

    expected = reference_body("BOUND", "w.wav", audio, definition)
    assert len(reader) == len(expected)
    assert reader.read() == expected
    assert reader.content_type == "multipart/form-data; boundary=BOUND"


@pytest.mark.parametrize("block", [1, 7, 100, 4096, 10**6])
def test_reading_in_any_block_size_gives_identical_bytes(tmp_path, block):
    audio = bytes(range(256)) * 40
    wav = tmp_path / "w.wav"
    wav.write_bytes(audio)
    reader = _MultipartReader(wav, {"a": 1}, boundary="B")
    chunks = []
    while True:
        piece = reader.read(block)
        if not piece:
            break
        chunks.append(piece)
    assert b"".join(chunks) == reference_body("B", "w.wav", audio, {"a": 1})


def test_iterating_the_reader_gives_the_same_body(tmp_path):
    wav = tmp_path / "w.wav"
    wav.write_bytes(b"x" * 5000)
    reader = _MultipartReader(wav, {}, boundary="B")
    assert b"".join(reader) == reference_body("B", "w.wav", b"x" * 5000, {})


def test_reader_does_not_hold_the_file_open_after_the_end(tmp_path):
    wav = tmp_path / "w.wav"
    wav.write_bytes(b"x" * 100)
    reader = _MultipartReader(wav, {})
    reader.read()
    assert reader._fh is None
    wav.unlink()  # would fail on Windows if the handle were still open


# -- definition --------------------------------------------------------------


def test_definition_basics_and_locale():
    cfg = make_cfg(azure_speech__locale="en-US")
    assert build_definition("mic", cfg) == {
        "locales": ["en-US"], "profanityFilterMode": "None"}


def test_definition_phrase_list_from_vocabulary_hint():
    cfg = make_cfg(pipeline={"vocabulary_hint": " Kubernetes, ,Azure ,SAP,"})
    assert build_definition("sys", cfg)["phraseList"] == {
        "phrases": ["Kubernetes", "Azure", "SAP"]}


def test_definition_omits_phrase_list_when_hint_empty():
    assert "phraseList" not in build_definition("sys", make_cfg())
    assert "phraseList" not in build_definition(
        "sys", make_cfg(pipeline={"vocabulary_hint": " , "}))


def test_diarization_only_for_sys_and_only_when_enabled():
    on = make_cfg(diarization__enabled=True, diarization__max_speakers=5)
    assert build_definition("sys", on)["diarization"] == {
        "enabled": True, "maxSpeakers": 5}
    assert "diarization" not in build_definition("mic", on)
    assert "diarization" not in build_definition("sys", make_cfg())


# -- HTTP stub ---------------------------------------------------------------


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.ok = status < 400
        self._body = body if body is not None else {"phrases": []}
        self.headers = headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class Http:
    def __init__(self):
        self.script: list = []   # Resp or Exception, returned in order
        self.calls: list = []


@pytest.fixture
def http(monkeypatch):
    """Stub requests.post, reading the streamed body like a real client."""
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key-not-real")
    monkeypatch.setattr("scribe.transcriber.time.sleep", lambda *_: None)
    h = Http()

    def fake_post(url, data=None, headers=None, timeout=None, **kw):
        assert "files" not in kw
        h.calls.append({"url": url, "headers": dict(headers), "timeout": timeout,
                        "body": data.read()})
        item = h.script.pop(0) if h.script else Resp()
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("scribe.speech_transcriber.requests.post", fake_post)
    return h


def test_request_shape(tmp_path, http):
    cfg = make_cfg(azure_speech__request_timeout_s=123)
    seg = make_window(tmp_path)
    transcribe_window(seg, cfg, "k")

    call = http.calls[0]
    assert call["url"] == (
        "https://example.cognitiveservices.azure.com/speechtotext/"
        "transcriptions:transcribe?api-version=2025-10-15")
    assert call["headers"]["Ocp-Apim-Subscription-Key"] == "k"
    assert call["headers"]["Content-Length"] == str(len(call["body"]))
    assert call["headers"]["Content-Type"].startswith(
        "multipart/form-data; boundary=")
    assert call["timeout"] == 123
    assert b'name="audio"; filename="sys_win_0001.wav"' in call["body"]
    assert b'"locales": ["en-GB"]' in call["body"]


def test_own_endpoint_is_preferred(tmp_path, http):
    cfg = make_cfg(azure_speech__endpoint="https://speech.example.com/")
    transcribe_window(make_window(tmp_path), cfg, "k")
    assert http.calls[0]["url"].startswith(
        "https://speech.example.com/speechtotext")


def test_words_are_stripped_at_every_level_before_caching(tmp_path, http):
    http.script.append(Resp(body={
        "phrases": [{"text": "hi", "offsetMilliseconds": 0,
                     "words": [{"text": "hi"}],
                     "nested": [{"words": [1], "keep": 2}]}],
        "combinedPhrases": [{"text": "hi"}],
    }))
    seg = make_window(tmp_path)
    result = transcribe_window(seg, make_cfg(), "k")

    on_disk = json.loads(cache_path(seg).read_text(encoding="utf-8"))
    for data in (result, on_disk):
        assert "words" not in json.dumps(data)
    assert result["phrases"][0]["nested"] == [{"keep": 2}]
    assert on_disk["_fingerprint"]
    assert on_disk["_source"]["engine"] == "azure_speech"


def test_second_call_uses_the_cache(tmp_path, http):
    seg = make_window(tmp_path)
    cfg = make_cfg()
    transcribe_window(seg, cfg, "k")
    transcribe_window(seg, cfg, "k")
    assert len(http.calls) == 1
    assert has_valid_cache(seg, cfg)


@pytest.mark.parametrize("change", [
    {"azure_speech__locale": "en-US"},
    {"diarization__enabled": True},
    {"diarization__max_speakers": 3},
    {"azure_speech__api_version": "2099-01-01"},
    {"azure_speech__window_minutes": 60},
    {"azure_speech__window_overlap_minutes": 2},
    {"pipeline": {"vocabulary_hint": "Kubernetes"}},
])
def test_fingerprint_changes_with_settings(tmp_path, http, change):
    seg = make_window(tmp_path)
    transcribe_window(seg, make_cfg(), "k")
    assert has_valid_cache(seg, make_cfg())
    assert not has_valid_cache(seg, make_cfg(**change))


def test_fingerprint_changes_with_chunk_list(tmp_path, http):
    seg = make_window(tmp_path)
    transcribe_window(seg, make_cfg(), "k")
    seg.sources = ["sys_0001.wav", "sys_0002.wav"]
    assert not has_valid_cache(seg, make_cfg())


def test_a_cache_without_a_fingerprint_is_not_trusted(tmp_path):
    """No legacy trust-once rule here: no unstamped Speech caches exist."""
    seg = make_window(tmp_path)
    cache_path(seg).write_text(json.dumps({"phrases": []}), encoding="utf-8")
    assert not has_valid_cache(seg, make_cfg())


# -- retries -----------------------------------------------------------------


def test_429_is_retried_then_succeeds(tmp_path, http):
    http.script += [Resp(429, headers={"Retry-After": "1"}), Resp(503), Resp()]
    transcribe_window(make_window(tmp_path), make_cfg(), "k")
    assert len(http.calls) == 3
    # Every attempt sent a complete body (a fresh reader each time).
    assert len({len(c["body"]) for c in http.calls}) == 1


def test_network_error_is_retried(tmp_path, http):
    import requests

    http.script += [requests.ConnectionError("boom"), Resp()]
    transcribe_window(make_window(tmp_path), make_cfg(), "k")
    assert len(http.calls) == 2


@pytest.mark.parametrize("code", [401, 403])
def test_auth_failure_does_not_retry(tmp_path, http, code):
    http.script += [Resp(code), Resp()]
    with pytest.raises(AuthError):
        transcribe_window(make_window(tmp_path), make_cfg(), "k")
    assert len(http.calls) == 1


def test_404_fails_without_retry(tmp_path, http):
    http.script += [Resp(404)]
    with pytest.raises(TranscriptionError, match="not found"):
        transcribe_window(make_window(tmp_path), make_cfg(), "k")
    assert len(http.calls) == 1


def test_gives_up_after_max_attempts(tmp_path, http):
    http.script += [Resp(500)] * 10
    with pytest.raises(TranscriptionError, match="giving up"):
        transcribe_window(make_window(tmp_path), make_cfg(), "k")


# -- transcribe_all_speech ---------------------------------------------------


def test_transcribe_all_skips_silent_and_keys_by_name(tmp_path, http):
    loud = make_window(tmp_path)
    silent = make_window(tmp_path, stream="mic")
    silent.peak_rms = 0
    out = transcribe_all_speech([loud, silent], make_cfg(), 2)
    assert list(out) == [loud.name]
    assert len(http.calls) == 1


def test_transcribe_all_keeps_partial_results(tmp_path, http):
    a = make_window(tmp_path)
    b = make_window(tmp_path, stream="mic")
    http.script += [Resp(404), Resp()]   # first fails hard, second succeeds
    out = transcribe_all_speech([a, b], make_cfg(), 1)
    assert list(out) == [b.name]


def test_transcribe_all_raises_if_every_window_fails(tmp_path, http):
    http.script += [Resp(404)]
    with pytest.raises(TranscriptionError, match="All 1 window"):
        transcribe_all_speech([make_window(tmp_path)], make_cfg(), 1)


def test_missing_endpoint_is_a_clear_error(tmp_path, http):
    cfg = make_cfg()
    cfg.azure_openai = {}
    with pytest.raises(TranscriptionError, match="No Speech endpoint"):
        transcribe_all_speech([make_window(tmp_path)], cfg, 1)


def test_the_key_is_never_logged(tmp_path, http, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    http.script += [Resp(429), Resp()]
    transcribe_window(make_window(tmp_path), make_cfg(), "SECRET-KEY-VALUE")
    assert "SECRET-KEY-VALUE" not in caplog.text


# -- connectivity probe ------------------------------------------------------


def test_check_connectivity_ok_and_error_mapping(http):
    from scribe.speech_transcriber import check_connectivity

    assert check_connectivity(make_cfg()).startswith("OK")
    http.script += [Resp(401)]
    with pytest.raises(AuthError, match="key rejected"):
        check_connectivity(make_cfg())
    http.script += [Resp(404)]
    with pytest.raises(TranscriptionError, match="AIServices"):
        check_connectivity(make_cfg())


# -- diarization probe + fingerprint ----------------------------------------


def test_describe_phrases_counts_speaker_zero():
    """The trap: speaker ids start at 0, which is falsy."""
    d = describe_phrases({"phrases": [{"speaker": 0, "text": "a"}]})
    assert d["with_speaker_count"] == 1
    assert d["distinct_speakers"] == [0]
    assert d["min_speaker"] == 0


def test_describe_phrases_mixed_and_values():
    d = describe_phrases({"phrases": [
        {"speaker": 2, "text": "a", "channel": 0},
        {"text": "no speaker"},
        {"speaker": None},
        {"speaker": 1},
        {"speaker": 2},
    ]})
    assert d["phrase_count"] == 5
    assert d["with_speaker_count"] == 3
    assert d["distinct_speakers"] == [1, 2]
    assert d["speaker_types"] == ["int"]
    assert d["min_speaker"] == 1
    assert d["first_phrase_keys"] == ["channel", "speaker", "text"]


@pytest.mark.parametrize("resp", [{}, {"phrases": None}, {"phrases": []}])
def test_describe_phrases_empty(resp):
    d = describe_phrases(resp)
    assert d["phrase_count"] == 0
    assert d["with_speaker_count"] == 0
    assert d["distinct_speakers"] == []
    assert d["min_speaker"] is None
    assert d["first_phrase_keys"] == []


def test_describe_phrases_survives_odd_input():
    d = describe_phrases({"phrases": ["junk", 5, None, {"speaker": 3}]})
    assert d["phrase_count"] == 4
    assert d["with_speaker_count"] == 1
    assert d["first_phrase_keys"] == []
    assert describe_phrases(None)["phrase_count"] == 0


def test_source_description_mic_never_records_diarization(tmp_path):
    on = make_cfg(diarization__enabled=True)
    mic = make_window(tmp_path, stream="mic")
    sys_ = make_window(tmp_path, stream="sys")
    assert source_description(mic, on)["diarization"] is False
    assert source_description(sys_, on)["diarization"] is True


def test_source_description_unchanged_when_diarization_off(tmp_path):
    off = make_cfg()
    for stream in ("mic", "sys"):
        desc = source_description(make_window(tmp_path, stream=stream), off)
        assert desc["diarization"] is False
        assert desc["max_speakers"] == int(off.diarization.max_speakers)
        assert set(desc) == {
            "engine", "api_version", "locale", "diarization", "max_speakers",
            "phrases", "chunks", "start", "duration_s", "window_minutes",
            "window_overlap_minutes"}


def test_mic_fingerprint_same_whether_diarization_on_or_off(tmp_path):
    mic = make_window(tmp_path, stream="mic")
    assert (source_description(mic, make_cfg())
            == source_description(mic, make_cfg(diarization__enabled=True)))


def test_probe_forces_diarization_and_strips_words(tmp_path, http):
    cfg = make_cfg()  # diarization disabled in config
    http.script.append(Resp(body={"phrases": [
        {"speaker": 0, "text": "hi", "words": [{"text": "hi"}]}]}))
    wav = tmp_path / "probe.wav"
    wav.write_bytes(b"RIFF fake wav payload")

    out = probe_diarization(cfg, wav)

    assert out == {"phrases": [{"speaker": 0, "text": "hi"}]}
    body = http.calls[0]["body"]
    assert b'"diarization": {"enabled": true, "maxSpeakers"' in body
    assert cfg.diarization.enabled is False  # config not mutated


def test_probe_non_ok_raises(tmp_path, http):
    http.script.append(Resp(status=400, body={"error": "bad"}))
    wav = tmp_path / "probe.wav"
    wav.write_bytes(b"RIFF")
    with pytest.raises(TranscriptionError, match="400"):
        probe_diarization(make_cfg(), wav)
