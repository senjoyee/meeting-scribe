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
    "status",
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
