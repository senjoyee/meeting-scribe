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
