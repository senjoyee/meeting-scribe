"""Config validation for the pipeline and UI sections (v1.0 hardening).

The point is to fail at startup, not 30 minutes into a meeting or on the first
upload of a 56-minute call.
"""

from __future__ import annotations

import pytest
import yaml

from scribe.config import ConfigError, load_config


def write(tmp_path, data):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def pipeline(tmp_path, **kwargs):
    return load_config(write(tmp_path, {"pipeline": kwargs}))


def test_defaults_are_valid(tmp_path):
    assert load_config(write(tmp_path, {})) is not None


def test_segment_size_above_the_azure_limit_is_rejected(tmp_path):
    """Azure rejects requests over 25 MB, so 30 would fail every upload."""
    with pytest.raises(ConfigError, match="segment_max_mb"):
        pipeline(tmp_path, segment_max_mb=30)


def test_segment_size_at_the_edge_is_accepted(tmp_path):
    assert pipeline(tmp_path, segment_max_mb=24) is not None


def test_absurd_segment_length_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="segment_max_minutes"):
        pipeline(tmp_path, segment_max_minutes=600)


def test_zero_parallel_uploads_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="parallel_uploads"):
        pipeline(tmp_path, parallel_uploads=0)


def test_excessive_parallel_uploads_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="parallel_uploads"):
        pipeline(tmp_path, parallel_uploads=100)


def test_implausibly_low_summary_budget_is_rejected(tmp_path):
    """Too low and every meeting silently pays the map-reduce premium."""
    with pytest.raises(ConfigError, match="summary_context_budget_tokens"):
        pipeline(tmp_path, summary_context_budget_tokens=10)


def test_bad_map_block_minutes_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="map_block_minutes"):
        pipeline(tmp_path, map_block_minutes=0)


# -- hotkey ---------------------------------------------------------------


def test_invalid_hotkey_is_caught_at_load(tmp_path):
    with pytest.raises(ConfigError, match="ui.hotkey"):
        load_config(write(tmp_path, {"ui": {"hotkey": "ctrl+alt+banana"}}))


def test_modifierless_hotkey_is_caught_at_load(tmp_path):
    with pytest.raises(ConfigError, match="ui.hotkey"):
        load_config(write(tmp_path, {"ui": {"hotkey": "r"}}))


def test_valid_hotkey_passes(tmp_path):
    assert load_config(write(tmp_path, {"ui": {"hotkey": "ctrl+shift+f9"}}))


def test_absent_hotkey_is_fine(tmp_path):
    assert load_config(write(tmp_path, {"ui": {}})) is not None


# -- zero is a value, not "absent" ---------------------------------------


def test_zero_is_not_silently_replaced_by_the_default(tmp_path):
    """`x or default` would turn 0 into 4 and hide the user's mistake."""
    with pytest.raises(ConfigError, match="parallel_uploads"):
        pipeline(tmp_path, parallel_uploads=0)


def test_null_falls_back_to_the_default(tmp_path):
    """An explicitly empty value is 'unset', unlike 0."""
    assert pipeline(tmp_path, parallel_uploads=None) is not None


def test_non_numeric_value_is_reported_clearly(tmp_path):
    with pytest.raises(ConfigError, match="must be a number"):
        pipeline(tmp_path, segment_max_mb="twenty")


def test_the_shipped_config_passes_every_check():
    """The config we actually ship must satisfy its own validation."""
    assert load_config() is not None


# ------------------------------------------------- speech engine settings

def cfg(tmp_path, **sections):
    return load_config(write(tmp_path, sections))


def test_speech_defaults_match_the_design(tmp_path):
    c = cfg(tmp_path)
    assert c.transcription.engine == "azure_speech"
    assert c.azure_speech.api_version == "2025-10-15"
    assert c.azure_speech.locale == "en-GB"
    assert c.azure_speech.window_minutes == 120
    assert c.azure_speech.window_overlap_minutes == 3
    assert c.azure_speech.request_timeout_s == 900
    assert c.diarization.enabled is True
    assert c.diarization.max_speakers == 8
    assert c.diarization.min_speaker_seconds == 5


def test_shipped_config_has_diarization_off_and_speech_engine(tmp_path):
    from scribe.config import repo_config_path

    c = load_config(repo_config_path())
    assert c.transcription.engine == "azure_speech"
    assert c.diarization.enabled is False


def test_engine_can_be_switched_back_to_whisper(tmp_path):
    assert cfg(tmp_path, transcription={"engine": "azure_openai"}).transcription.engine \
        == "azure_openai"


def test_unknown_engine_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="transcription.engine"):
        cfg(tmp_path, transcription={"engine": "whisper"})


@pytest.mark.parametrize("value", [9, 241, 0, -5])
def test_window_minutes_out_of_range_is_rejected(tmp_path, value):
    with pytest.raises(ConfigError, match="window_minutes"):
        cfg(tmp_path, azure_speech={"window_minutes": value})


@pytest.mark.parametrize("value", [10, 240])
def test_window_minutes_edges_are_accepted(tmp_path, value):
    c = cfg(tmp_path, azure_speech={"window_minutes": value,
                                    "window_overlap_minutes": 0})
    assert c.azure_speech.window_minutes == value


@pytest.mark.parametrize("value", [-1, 11])
def test_overlap_out_of_range_is_rejected(tmp_path, value):
    with pytest.raises(ConfigError, match="window_overlap_minutes"):
        cfg(tmp_path, azure_speech={"window_overlap_minutes": value})


def test_overlap_not_smaller_than_window_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="smaller"):
        cfg(tmp_path, azure_speech={"window_minutes": 10,
                                    "window_overlap_minutes": 10})


def test_zero_overlap_is_kept_not_replaced_by_the_default(tmp_path):
    assert cfg(tmp_path, azure_speech={"window_overlap_minutes": 0}) \
        .azure_speech.window_overlap_minutes == 0


def test_null_numbers_fall_back_to_defaults(tmp_path):
    c = cfg(tmp_path, azure_speech={"window_minutes": None})
    assert c.azure_speech.window_minutes == 120


@pytest.mark.parametrize("value", [1, 36, 0])
def test_max_speakers_out_of_range_is_rejected(tmp_path, value):
    with pytest.raises(ConfigError, match="max_speakers"):
        cfg(tmp_path, diarization={"max_speakers": value})


@pytest.mark.parametrize("value", [2, 35])
def test_max_speakers_edges_are_accepted(tmp_path, value):
    assert cfg(tmp_path, diarization={"max_speakers": value}) \
        .diarization.max_speakers == value


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_locale_is_rejected(tmp_path, value):
    with pytest.raises(ConfigError, match="locale"):
        cfg(tmp_path, azure_speech={"locale": value})


@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_timeout_is_rejected(tmp_path, value):
    with pytest.raises(ConfigError, match="request_timeout_s"):
        cfg(tmp_path, azure_speech={"request_timeout_s": value})


def test_negative_min_speaker_seconds_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="min_speaker_seconds"):
        cfg(tmp_path, diarization={"min_speaker_seconds": -1})


def test_zero_min_speaker_seconds_is_kept(tmp_path):
    assert cfg(tmp_path, diarization={"min_speaker_seconds": 0}) \
        .diarization.min_speaker_seconds == 0


def test_non_numeric_value_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="request_timeout_s"):
        cfg(tmp_path, azure_speech={"request_timeout_s": "soon"})


def test_section_that_is_not_a_mapping_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="diarization"):
        cfg(tmp_path, diarization=["x"])


def test_blank_speech_endpoint_reuses_the_openai_endpoint(tmp_path):
    c = cfg(tmp_path, azure_openai={"endpoint": "https://x.example.com/"},
            azure_speech={"endpoint": ""})
    assert c.effective_speech_endpoint == "https://x.example.com"


def test_speech_endpoint_wins_when_set(tmp_path):
    c = cfg(tmp_path, azure_openai={"endpoint": "https://x.example.com"},
            azure_speech={"endpoint": "https://speech.example.com/"})
    assert c.effective_speech_endpoint == "https://speech.example.com"


def test_no_endpoints_gives_empty_string(tmp_path):
    assert cfg(tmp_path).effective_speech_endpoint == ""
