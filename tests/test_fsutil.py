"""Tests for the retrying atomic rename (scribe.fsutil).

No real waiting: the sleep is stubbed out, and the "antivirus is holding the
file" failure is faked by wrapping os.replace.
"""

import json
import os

import pytest

from scribe import fsutil, pipeline


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(fsutil, "_sleep", lambda _s: None)


def fail_first(monkeypatch, n, exc_factory=lambda: PermissionError(5, "Access is denied")):
    """Make os.replace raise `n` times, then behave normally. Returns a counter."""
    real = os.replace
    calls = {"n": 0}

    def wrapper(src, dst):
        calls["n"] += 1
        if calls["n"] <= n:
            raise exc_factory()
        return real(src, dst)

    monkeypatch.setattr("scribe.fsutil.os.replace", wrapper)
    return calls


def test_retries_then_succeeds(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.txt"
    src.write_text("new", encoding="utf-8")
    dst.write_text("old", encoding="utf-8")
    calls = fail_first(monkeypatch, 3)

    fsutil.replace_with_retry(src, dst)

    assert calls["n"] == 4
    assert dst.read_text(encoding="utf-8") == "new"
    assert not src.exists()


def test_gives_up_after_all_retries(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.txt"
    src.write_text("new", encoding="utf-8")
    calls = fail_first(monkeypatch, 10_000)

    with pytest.raises(PermissionError):
        fsutil.replace_with_retry(src, dst)

    assert calls["n"] == fsutil._RETRIES


def test_other_errors_are_not_retried(tmp_path, monkeypatch):
    calls = fail_first(monkeypatch, 10_000, lambda: FileNotFoundError(2, "gone"))

    with pytest.raises(FileNotFoundError):
        fsutil.replace_with_retry(tmp_path / "missing.tmp", tmp_path / "x.txt")

    assert calls["n"] == 1


def test_set_status_survives_transient_lock_and_leaves_no_tmp(tmp_path, monkeypatch):
    session = tmp_path / "sess"
    session.mkdir()
    manifest = {"session_id": "sess", "status": "recorded"}
    (session / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    fail_first(monkeypatch, 2)

    pipeline._set_status(session, manifest, "done")

    saved = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert saved["status"] == "done"
    assert list(session.glob("*.tmp")) == []
