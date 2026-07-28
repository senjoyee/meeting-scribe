"""Config and .env discovery (v1.0 packaging).

Once installed via pipx the package lives in site-packages, so the old
`__file__.parents[2] / "config.yaml"` pointed at a directory that does not
exist. Both files are now searched for in several places, user copy first.
"""

from __future__ import annotations

import os

import pytest
import yaml

from scribe.config import (
    CONFIG_NAME,
    ConfigError,
    config_search_path,
    load_config,
    repo_config_path,
    user_config_path,
)
from scribe.envfile import env_search_path, load_env_file


def test_user_config_is_searched_before_the_repo_copy():
    assert config_search_path().index(user_config_path()) < \
        config_search_path().index(repo_config_path())


def test_user_config_lives_under_appdata():
    path = user_config_path()
    assert path.name == CONFIG_NAME
    assert "MeetingScribe" in str(path)


def test_repo_config_is_the_checkout_copy():
    assert repo_config_path().name == CONFIG_NAME
    assert repo_config_path().parent.name == "meeting-scribe"


def test_an_explicit_path_is_used_verbatim(tmp_path):
    p = tmp_path / "custom.yaml"
    p.write_text(yaml.safe_dump({"capture": {"chunk_seconds": 30}}), encoding="utf-8")
    assert load_config(p).capture.chunk_seconds == 30


def test_an_explicit_missing_path_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_no_config_anywhere_lists_where_it_looked(monkeypatch, tmp_path):
    """The error must tell the user what to do, not just that it failed."""
    monkeypatch.setattr("scribe.config.config_search_path",
                        lambda: [tmp_path / "a.yaml", tmp_path / "b.yaml"])
    with pytest.raises(ConfigError, match="init-config"):
        load_config()


# -- .env -----------------------------------------------------------------


def test_env_is_searched_in_cwd_appdata_and_repo():
    names = [str(p) for p in env_search_path()]
    assert len(names) == 3
    assert all(n.endswith(".env") for n in names)


def test_env_values_are_loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("SCRIBE_TEST_VALUE", raising=False)
    p = tmp_path / ".env"
    p.write_text("SCRIBE_TEST_VALUE=hello\n", encoding="utf-8")
    assert "SCRIBE_TEST_VALUE" in load_env_file(p)
    assert os.environ["SCRIBE_TEST_VALUE"] == "hello"


def test_a_real_environment_variable_wins_over_the_file(tmp_path, monkeypatch):
    """An exported value must beat a stale line in a file."""
    monkeypatch.setenv("SCRIBE_TEST_VALUE", "from-environment")
    p = tmp_path / ".env"
    p.write_text("SCRIBE_TEST_VALUE=from-file\n", encoding="utf-8")
    load_env_file(p)
    assert os.environ["SCRIBE_TEST_VALUE"] == "from-environment"


def test_missing_env_file_is_not_an_error(tmp_path):
    assert load_env_file(tmp_path / "absent.env") == []


def test_comments_quotes_and_export_are_handled(tmp_path, monkeypatch):
    for name in ("SCRIBE_A", "SCRIBE_B", "SCRIBE_C"):
        monkeypatch.delenv(name, raising=False)
    p = tmp_path / ".env"
    p.write_text(
        '# a comment\n'
        'SCRIBE_A="quoted"\n'
        "export SCRIBE_B=exported\n"
        "\n"
        "SCRIBE_C=has=equals=signs\n",
        encoding="utf-8",
    )
    load_env_file(p)
    assert os.environ["SCRIBE_A"] == "quoted"
    assert os.environ["SCRIBE_B"] == "exported"
    # Only the first '=' separates key from value; keys often end in padding.
    assert os.environ["SCRIBE_C"] == "has=equals=signs"


def test_a_notepad_bom_does_not_corrupt_the_first_key(tmp_path, monkeypatch):
    monkeypatch.delenv("SCRIBE_BOM", raising=False)
    p = tmp_path / ".env"
    p.write_text("SCRIBE_BOM=ok\n", encoding="utf-8-sig")
    assert "SCRIBE_BOM" in load_env_file(p)
