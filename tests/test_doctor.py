"""Doctor tests.

Doctor exists for the new-laptop case, so the contract is: every failing check
must carry an actionable fix. A check that says FAIL without saying what to
type has not helped anybody.
"""

from __future__ import annotations

import pytest

from scribe.doctor import Check, Level, _api_key, _endpoint, _python, _vault, report


class FakeCfg:
    def __init__(self, endpoint="https://x.openai.azure.com", folder=None):
        self.azure_openai = {"endpoint": endpoint}
        self.output = {"folder": folder} if folder is not None else {}
        self.pipeline: dict = {}
        self.ui: dict = {}


def test_python_version_is_reported():
    assert _python().level is Level.OK


# -- the contract ---------------------------------------------------------


def test_every_failing_check_offers_a_fix():
    """The whole point of doctor: never report a problem without a next step."""
    failures = [
        _endpoint(FakeCfg(endpoint="https://<resource>.openai.azure.com")),
        _vault(FakeCfg(folder="")),
    ]
    for check in failures:
        assert check.level is Level.FAIL
        assert check.fix, f"{check.name} failed without telling the user what to do"


# -- endpoint -------------------------------------------------------------


def test_placeholder_endpoint_fails():
    assert _endpoint(FakeCfg(endpoint="https://<resource>.openai.azure.com")).level \
        is Level.FAIL


def test_empty_endpoint_fails():
    assert _endpoint(FakeCfg(endpoint="")).level is Level.FAIL


def test_real_endpoint_passes():
    assert _endpoint(FakeCfg()).level is Level.OK


# -- api key --------------------------------------------------------------


def test_missing_key_fails(monkeypatch):
    for name in ("AZURE_OPENAI_API_KEY", "AZURE_API_KEY", "AZURE_OPENAI_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("scribe.envfile.env_search_path", lambda: [])
    check = _api_key()
    assert check.level is Level.FAIL
    assert "AZURE_OPENAI_API_KEY" in check.fix


def test_a_url_pasted_as_the_key_is_caught(monkeypatch):
    """The exact mistake made on this machine: endpoint URL in the key slot."""
    monkeypatch.setattr("scribe.envfile.env_search_path", lambda: [])
    monkeypatch.setenv("AZURE_OPENAI_API_KEY",
                       "https://x.cognitiveservices.azure.com/openai/...")
    check = _api_key()
    assert check.level is Level.FAIL
    assert "looks like a URL" in check.detail


def test_a_plausible_key_passes(monkeypatch):
    monkeypatch.setattr("scribe.envfile.env_search_path", lambda: [])
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "a" * 84)
    check = _api_key()
    assert check.level is Level.OK
    assert "84 chars" in check.detail


def test_the_key_value_is_never_printed(monkeypatch):
    """A secret must not leak into terminal output or a pasted bug report."""
    secret = "s3cr3t-key-value-" + "b" * 60
    monkeypatch.setattr("scribe.envfile.env_search_path", lambda: [])
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", secret)
    check = _api_key()
    assert secret not in check.detail
    assert secret not in check.fix


# -- vault ----------------------------------------------------------------


def test_unset_notes_folder_fails():
    assert _vault(FakeCfg(folder="")).level is Level.FAIL


def test_writable_folder_passes_and_is_created(tmp_path):
    target = tmp_path / "Vault" / "Meetings"
    check = _vault(FakeCfg(folder=str(target)))
    assert check.level is Level.OK
    assert target.exists()


def test_write_probe_leaves_nothing_behind(tmp_path):
    target = tmp_path / "Meetings"
    _vault(FakeCfg(folder=str(target)))
    assert list(target.iterdir()) == []


# -- reporting ------------------------------------------------------------


def test_report_returns_nonzero_when_anything_failed(capsys):
    code = report([Check("A", Level.OK, "fine"),
                   Check("B", Level.FAIL, "broken", "do the thing")])
    assert code == 1
    assert "do the thing" in capsys.readouterr().out


def test_warnings_alone_still_succeed(capsys):
    assert report([Check("A", Level.WARN, "meh", "optional")]) == 0


def test_all_ok_reports_success(capsys):
    assert report([Check("A", Level.OK, "fine")]) == 0
    assert "Everything checks out" in capsys.readouterr().out


def test_fixes_are_not_printed_for_passing_checks(capsys):
    report([Check("A", Level.OK, "fine", "should not appear")])
    assert "should not appear" not in capsys.readouterr().out


# -- azure checks pick the probe for the configured engine -------------------

def test_doctor_azure_option_probes_speech_when_that_is_the_engine(monkeypatch):
    from types import SimpleNamespace

    from scribe import doctor

    cfg = FakeCfg()
    cfg.transcription = SimpleNamespace(engine="azure_speech")
    monkeypatch.setattr(doctor, "_config", lambda: (Check("Config", Level.OK, "x"), cfg))
    monkeypatch.setattr(doctor, "_devices", lambda: Check("Audio devices", Level.OK, ""))
    monkeypatch.setattr(doctor, "_api_key", lambda: Check("API key", Level.OK, ""))
    monkeypatch.setattr(doctor, "_vault", lambda c: Check("Notes folder", Level.OK, ""))
    monkeypatch.setattr(doctor, "_disk", lambda: Check("Disk space", Level.OK, ""))
    monkeypatch.setattr(doctor, "_autostart", lambda: Check("Autostart", Level.OK, ""))
    monkeypatch.setattr("scribe.speech_transcriber.check_connectivity",
                        lambda c: "OK - speech stub")

    names = [c.name for c in doctor.run_checks(check_azure=True)]
    assert "Azure Speech reachable" in names
    assert "Azure reachable" not in names
    # Without the option, no live call is made.
    assert "Azure Speech reachable" not in [
        c.name for c in doctor.run_checks(check_azure=False)]
