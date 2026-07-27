"""Config loading and validation.

The first test is the important one: it pins the spec §6 bug fix so a future
edit cannot reintroduce a duplicate `capture:` block and silently drop the
sample rate.
"""

from __future__ import annotations

import pytest
import yaml

from scribe.config import ConfigError, default_config_path, load_config


def test_shipped_config_has_no_duplicate_top_level_keys():
    """Spec §6 listed `capture:` twice; YAML would silently keep only the last."""
    text = default_config_path().read_text(encoding="utf-8")
    seen: list[str] = []
    for line in text.splitlines():
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            seen.append(line.split(":")[0])
    assert len(seen) == len(set(seen)), f"duplicate top-level keys: {seen}"


def test_shipped_config_loads_and_keeps_capture_values():
    cfg = load_config()
    assert cfg.capture.chunk_seconds == 60
    assert cfg.capture.sample_rate_out == 16000
    assert cfg.capture.keep_awake is True
    assert cfg.capture.min_free_disk_gb_warn == 5


def test_shipped_config_defines_no_secret_bearing_keys():
    """NFR-2: keys live in the environment, never in this file.

    Comments are stripped first — the file legitimately *talks* about secrets
    in order to say it does not contain any. Only actual YAML keys count.
    """
    cfg = load_config()
    sections = [cfg.azure_openai, cfg.pipeline, cfg.output, cfg.ui]
    banned = {"key", "secret", "password", "token", "credential"}
    for section in sections:
        for name in section:
            # Match whole underscore-separated words, so `..._budget_tokens`
            # is fine but `api_key` is not.
            words = set(name.lower().split("_"))
            assert not (words & banned), (
                f"config.yaml defines a secret-bearing key: {name}"
            )


def write(tmp_path, data):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_defaults_apply_when_capture_absent(tmp_path):
    cfg = load_config(write(tmp_path, {"output": {}}))
    assert cfg.capture.chunk_seconds == 60
    assert cfg.capture.sample_rate_out == 16000


def test_rejects_absurd_chunk_seconds(tmp_path):
    with pytest.raises(ConfigError, match="chunk_seconds"):
        load_config(write(tmp_path, {"capture": {"chunk_seconds": 0}}))


def test_rejects_unsupported_sample_rate(tmp_path):
    with pytest.raises(ConfigError, match="sample_rate_out"):
        load_config(write(tmp_path, {"capture": {"sample_rate_out": 12345}}))


def test_rejects_stop_threshold_above_warn_threshold(tmp_path):
    with pytest.raises(ConfigError, match="min_free_disk_gb_stop"):
        load_config(
            write(tmp_path, {"capture": {"min_free_disk_gb_warn": 1,
                                         "min_free_disk_gb_stop": 5}})
        )
