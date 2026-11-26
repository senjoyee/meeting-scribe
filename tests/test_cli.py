"""CLI smoke tests.

These exist because a malformed help string once broke *every* command while
the whole suite stayed green: argparse treats '%' in help text as a format
specifier, so a bare "%LOCALAPPDATA%" raised "badly formed help string" the
moment the parser was constructed. Nothing else touched build_parser(), so
nothing caught it.

Anything that builds the parser or dispatches a command belongs here.
"""

from __future__ import annotations

import pytest

from scribe.__main__ import build_parser, main

COMMANDS = (
    "record", "devices", "process", "check-azure", "check-speech", "tray",
    "status", "name-speakers",
    "costs", "init-config",
)


def test_the_parser_can_be_built():
    """The regression: this raised ValueError and broke every command."""
    assert build_parser() is not None


def test_help_renders_without_error():
    """format_help() is what actually evaluates the help strings."""
    assert "Meeting Scribe" in build_parser().format_help()


@pytest.mark.parametrize("command", COMMANDS)
def test_every_command_is_registered(command):
    assert command in build_parser().format_help()


@pytest.mark.parametrize("command", COMMANDS)
def test_every_subcommand_help_renders(command):
    """Each subparser's own help text must also be well formed."""
    parser = build_parser()
    action = next(
        a for a in parser._subparsers._group_actions if hasattr(a, "choices")
    )
    assert action.choices[command].format_help()


def test_a_command_is_required():
    with pytest.raises(SystemExit):
        build_parser().parse_args([])


def test_unknown_command_exits():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["nonsense"])


def test_record_accepts_a_title():
    assert build_parser().parse_args(["record", "--title", "X"]).title == "X"


def test_process_folder_is_optional():
    assert build_parser().parse_args(["process"]).folder is None
    assert build_parser().parse_args(["process", "somewhere"]).folder == "somewhere"


def test_global_flags_parse():
    args = build_parser().parse_args(["-v", "--config", "c.yaml", "devices"])
    assert args.verbose is True
    assert args.config == "c.yaml"


def test_help_exits_cleanly(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0


def test_bad_config_path_returns_an_error_code(tmp_path):
    """A missing config must be a clean exit code, not a traceback."""
    assert main(["--config", str(tmp_path / "nope.yaml"), "devices"]) == 2


# -- check-speech ----------------------------------------------------------

def _write_cfg(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "azure_openai:\n  endpoint: https://example.openai.azure.com\n",
        encoding="utf-8",
    )
    return str(path)


def test_check_speech_prints_ok_and_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("scribe.speech_transcriber.check_connectivity",
                        lambda cfg: "OK - stub")
    assert main(["--config", _write_cfg(tmp_path), "check-speech"]) == 0
    assert "OK - stub" in capsys.readouterr().out


def test_check_speech_failure_exits_one(tmp_path, monkeypatch):
    from scribe.transcriber import AuthError

    def boom(cfg):
        raise AuthError("key rejected")

    monkeypatch.setattr("scribe.speech_transcriber.check_connectivity", boom)
    assert main(["--config", _write_cfg(tmp_path), "check-speech"]) == 1


def test_check_speech_save_without_diarization_errors(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["--config", _write_cfg(tmp_path), "check-speech",
              "--save", str(tmp_path / "out.json")])
    assert exc.value.code == 2


def test_check_speech_diarization_missing_wav_exits_nonzero(tmp_path):
    assert main(["--config", _write_cfg(tmp_path), "check-speech",
                 "--diarization", str(tmp_path / "nope.wav")]) != 0


def test_check_speech_diarization_happy_path_saves_json(
        tmp_path, monkeypatch, capsys):
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    out = tmp_path / "resp.json"
    monkeypatch.setattr("scribe.speech_transcriber.probe_diarization",
                        lambda cfg, w: {"phrases": [{"speaker": 0, "text": "x"}]})
    code = main(["--config", _write_cfg(tmp_path), "check-speech",
                 "--diarization", str(wav), "--save", str(out)])
    assert code == 0
    assert "with_speaker_count: 1" in capsys.readouterr().out
    import json
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "phrases": [{"speaker": 0, "text": "x"}]}


# -- name-speakers -----------------------------------------------------------

def test_name_speakers_arguments():
    args = build_parser().parse_args(["name-speakers"])
    assert args.folder is None and args.set_items is None
    assert args.no_play is False
    args = build_parser().parse_args(
        ["name-speakers", "somewhere", "--set", "S1=Albert", "--set", "2=Beth",
         "--no-play"])
    assert args.folder == "somewhere"
    assert args.set_items == ["S1=Albert", "2=Beth"]
    assert args.no_play is True


def names_fp(names):
    from scribe.speakers import names_fp as real
    return real(names)


def _waiting_session(raw, name, speakers=2, **extra):
    import json
    d = raw / name
    d.mkdir(parents=True)
    manifest = {"status": "done", "diarization_status": "ok",
                "speakers": {f"S{i}": {} for i in range(1, speakers + 1)}}
    manifest.update(extra)
    (d / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    return d


def test_name_speakers_defaults_to_newest_waiting_meeting(
        tmp_path, monkeypatch, capsys):
    raw = tmp_path / "raw"
    _waiting_session(raw, "2026-07-01T100000")
    newest = _waiting_session(raw, "2026-07-02T100000")
    _waiting_session(raw, "2026-07-03T100000",
                     speakers_named_at="2026-07-03T11:00:00",
                     note_speaker_names_fp=names_fp({}))
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: raw)
    seen = {}

    def fake_run(folder, cfg, set_items=None, play=True, **kw):
        seen.update(folder=folder, set_items=set_items, play=play)
        return 0

    monkeypatch.setattr("scribe.naming.run", fake_run)
    code = main(["--config", _write_cfg(tmp_path), "name-speakers",
                 "--set", "S1=Albert", "--no-play"])
    assert code == 0
    assert seen == {"folder": newest, "set_items": ["S1=Albert"], "play": False}


def test_name_speakers_uses_the_folder_it_is_given(tmp_path, monkeypatch):
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: tmp_path / "raw")
    seen = {}
    monkeypatch.setattr(
        "scribe.naming.run",
        lambda folder, cfg, **kw: seen.setdefault("folder", folder) and 7)
    code = main(["--config", _write_cfg(tmp_path), "name-speakers",
                 str(tmp_path / "x")])
    assert seen["folder"] == tmp_path / "x"
    assert code == 7


def test_name_speakers_with_nothing_waiting(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: tmp_path / "raw")
    monkeypatch.setattr(
        "scribe.naming.run",
        lambda *a, **k: pytest.fail("should not run with nothing waiting"))
    code = main(["--config", _write_cfg(tmp_path), "name-speakers"])
    assert code == 0
    assert "No meetings are waiting for speaker names." in capsys.readouterr().out


def test_status_lists_meetings_waiting_for_names(tmp_path, monkeypatch, capsys):
    raw = tmp_path / "raw"
    _waiting_session(raw, "2026-07-02T100000", speakers=3)
    _waiting_session(raw, "2026-07-01T100000",
                     speakers_named_at="2026-07-01T11:00:00",
                     note_speaker_names_fp=names_fp({}))
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: raw)
    code = main(["--config", _write_cfg(tmp_path), "status"])
    out = capsys.readouterr().out
    assert code == 0
    # Still shows the "nothing unprocessed" line AND the waiting list.
    assert "No active or unprocessed recordings." in out
    assert "Waiting for speaker names:" in out
    assert "2026-07-02T100000 (3 speakers)" in out
    assert "2026-07-01T100000" not in out
    assert "Run: python -m scribe name-speakers" in out


def test_status_without_waiting_meetings_has_no_waiting_heading(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: tmp_path / "raw")
    assert main(["--config", _write_cfg(tmp_path), "status"]) == 0
    assert "Waiting for speaker names" not in capsys.readouterr().out


def test_status_labels_meetings_whose_note_was_not_rebuilt(
        tmp_path, monkeypatch, capsys):
    raw = tmp_path / "raw"
    # Names were saved, but the note still shows the fingerprint of "no names".
    _waiting_session(raw, "2026-07-02T100000",
                     speakers_named_at="2026-07-02T11:00:00",
                     speaker_names={"S1": "Albert"},
                     note_speaker_names_fp=names_fp({}))
    _waiting_session(raw, "2026-07-01T100000")
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: raw)
    assert main(["--config", _write_cfg(tmp_path), "status"]) == 0
    out = capsys.readouterr().out
    assert ("2026-07-02T100000 (2 speakers) "
            "(names saved, note not updated yet)") in out
    assert "2026-07-01T100000 (2 speakers)\n" in out


# -- name-speakers --window ----------------------------------------------------

def _fake_window(monkeypatch):
    seen = {"messages": []}

    def fake_run(folder, cfg, waiting_more=0):
        seen.update(folder=folder, waiting_more=waiting_more)
        return 5

    monkeypatch.setattr("scribe.naming_window.run_window", fake_run)
    monkeypatch.setattr(
        "scribe.naming_window.show_message",
        lambda title, text, error=False: seen["messages"].append(text))
    monkeypatch.setattr(
        "scribe.naming.run",
        lambda *a, **k: pytest.fail("the terminal flow must not run"))
    return seen


def test_window_with_a_folder_dispatches(tmp_path, monkeypatch):
    seen = _fake_window(monkeypatch)
    code = main(["--config", _write_cfg(tmp_path), "name-speakers",
                 "--window", str(tmp_path / "x")])
    assert code == 5
    assert seen["folder"] == tmp_path / "x" and seen["waiting_more"] == 0


def test_window_without_a_folder_picks_the_newest(tmp_path, monkeypatch):
    raw = tmp_path / "raw"
    _waiting_session(raw, "2026-07-01T100000")
    _waiting_session(raw, "2026-07-02T100000")
    newest = _waiting_session(raw, "2026-07-03T100000")
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: raw)
    seen = _fake_window(monkeypatch)
    code = main(["--config", _write_cfg(tmp_path), "name-speakers", "--window"])
    assert code == 5
    assert seen["folder"] == newest and seen["waiting_more"] == 2


def test_window_with_nothing_waiting_shows_a_message(tmp_path, monkeypatch):
    monkeypatch.setattr("scribe.paths.raw_dir", lambda: tmp_path / "raw")
    seen = _fake_window(monkeypatch)
    code = main(["--config", _write_cfg(tmp_path), "name-speakers", "--window"])
    assert code == 0
    assert seen["messages"] == ["No meetings are waiting for speaker names."]
    assert "folder" not in seen


def test_set_and_window_together_are_rejected(tmp_path, monkeypatch):
    _fake_window(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        main(["--config", _write_cfg(tmp_path), "name-speakers",
              "--window", "--set", "S1=Albert"])
    assert exc.value.code == 2
