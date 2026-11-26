"""CLI entry point (spec FR-12).

v0.1 implements `record` and `devices`. `process` arrives with the pipeline in
v0.2 and is stubbed here so the command surface is visible.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import ConfigError, load_config
from .envfile import load_env_file
from .logging_setup import setup_logging

log = logging.getLogger("scribe")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scribe", description="Meeting Scribe — bot-free meeting recorder"
    )
    p.add_argument("--config", help="path to config.yaml (default: repo root)")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")

    sub = p.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("record", help="record until Ctrl+C")
    rec.add_argument("--title", help="meeting title (used for the note filename)")

    sub.add_parser("devices", help="show the loopback and microphone that would be used")

    proc = sub.add_parser(
        "process",
        help="transcribe and summarise a session into a note in your vault",
    )
    proc.add_argument(
        "folder", nargs="?",
        help="session folder (default: the most recent recording)",
    )

    sub.add_parser(
        "check-azure",
        help="verify the Azure endpoint, deployment and API key without "
             "uploading a meeting",
    )

    speech = sub.add_parser(
        "check-speech",
        help="verify the Azure Speech endpoint, api-version and API key "
             "without uploading a meeting",
    )
    speech.add_argument(
        "--diarization", metavar="WAV",
        help="instead of the normal check, make ONE paid upload of this WAV "
             "with speaker labels on and print what Azure returned",
    )
    speech.add_argument(
        "--save", metavar="PATH",
        help="with --diarization: also save the full JSON reply here",
    )

    sub.add_parser("tray", help="run the system-tray app (hotkey + menu)")

    doc = sub.add_parser(
        "doctor", help="check this machine is set up correctly (use on a new laptop)"
    )
    doc.add_argument(
        "--azure", action="store_true",
        help="also make a live call to verify credentials",
    )

    auto = sub.add_parser(
        "autostart", help="start the tray automatically when Windows logs in"
    )
    auto_group = auto.add_mutually_exclusive_group()
    auto_group.add_argument("--enable", action="store_true",
                            help="create the Startup shortcut")
    auto_group.add_argument("--disable", action="store_true",
                            help="remove the Startup shortcut")
    sub.add_parser("costs", help="show transcription usage totals (NFR-5)")
    # NOTE: argparse treats '%' in help text as a format specifier, so a bare
    # %LOCALAPPDATA% here raises "badly formed help string" and takes down
    # every command, not just this one. Escape it as '%%'.
    sub.add_parser(
        "init-config",
        help="copy config.yaml into %%LOCALAPPDATA%% so an installed "
             "scribe can be configured",
    )
    sub.add_parser(
        "status", help="show active and unprocessed recordings"
    )

    names = sub.add_parser(
        "name-speakers",
        help="give the remote \"Speaker N\" voices real names and rebuild "
             "the note",
    )
    names.add_argument(
        "folder", nargs="?",
        help="meeting folder (default: the newest meeting waiting for names)",
    )
    names.add_argument(
        "--set", action="append", metavar="S1=NAME", dest="set_items",
        help="set a name without any questions, for example --set S1=Albert "
             "(repeat it for more speakers)",
    )
    names.add_argument(
        "--no-play", action="store_true",
        help="do not play the voice clips; just ask for names "
             "(ignored with --window)",
    )
    names.add_argument(
        "--window", action="store_true",
        help="open a window instead of asking questions in the terminal",
    )

    return p


def _speaker_count(folder: Path) -> int:
    """How many remote speakers a session has (for the `status` list)."""
    from .session import MANIFEST_NAME, load_manifest

    try:
        return len(load_manifest(folder / MANIFEST_NAME).get("speakers") or {})
    except (OSError, ValueError):
        return 0


def _names_saved_not_applied(folder: Path) -> bool:
    """True if names were saved for this session but the note is out of date."""
    from .naming import needs_rebuild
    from .session import MANIFEST_NAME, load_manifest

    try:
        return needs_rebuild(load_manifest(folder / MANIFEST_NAME))
    except (OSError, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(verbose=args.verbose)

    # --set means "no questions, no screen"; a window would contradict it.
    if args.command == "name-speakers" and args.window and args.set_items:
        parser.error("--set cannot be used together with --window")

    # Secrets live in the environment (NFR-2); a .env file is a convenient way
    # to populate it. Real environment variables take precedence.
    load_env_file()

    # These run before config is loaded: doctor's whole job is diagnosing a
    # broken config, and autostart does not need one at all.
    if args.command == "doctor":
        from .doctor import report, run_checks

        # The checks probe devices and config, which log as they go. That
        # chatter interleaved with the report makes it hard to read, so quieten
        # everything except real problems unless -v was asked for.
        if not args.verbose:
            logging.getLogger().setLevel(logging.WARNING)
        print("\nMeeting Scribe - checking this machine\n")
        return report(run_checks(check_azure=args.azure))

    if args.command == "autostart":
        from .autostart import (
            AutostartError,
            disable,
            enable,
            is_enabled,
            resolve_target,
            shortcut_path,
        )

        try:
            if args.enable:
                path = enable()
                print(f"Autostart enabled.\n  {path}")
                target = resolve_target()
                if not target.console_free:
                    log.warning("This launcher opens a console window. "
                                "Re-run `pip install -e .` to get scribe-tray.exe.")
                return 0
            if args.disable:
                print("Autostart disabled." if disable()
                      else "Autostart was not enabled.")
                return 0
        except AutostartError as exc:
            log.error("%s", exc)
            return 1

        # No flag: report current state.
        if is_enabled():
            print(f"Autostart is ENABLED\n  {shortcut_path()}")
        else:
            print("Autostart is DISABLED\n  Enable with: scribe autostart --enable")
        print(f"\nWould launch: {resolve_target().describe()}")
        return 0

    # Runs before config is loaded, since its whole job is creating one.
    if args.command == "init-config":
        import shutil

        from .config import repo_config_path, user_config_path

        target = user_config_path()
        if target.exists():
            print(f"Config already exists: {target}")
            return 0
        source = repo_config_path()
        if not source.exists():
            log.error("No template config.yaml found at %s", source)
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        print(f"Created {target}\nEdit it to set your endpoint and vault path.")
        return 0

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("Config error: %s", exc)
        if args.command == "name-speakers" and args.window:
            # Started from the tray (no console): a message box is the only
            # way the user can see what is wrong.
            try:
                from .naming_window import show_message

                show_message("Meeting Scribe",
                             f"The settings file has a problem: {exc}",
                             error=True)
            except Exception:  # noqa: BLE001 - e.g. no screen; the log has it
                log.warning("Could not show the config error in a window.")
        return 2

    if args.command == "devices":
        from .devices import describe_devices

        print(describe_devices())
        return 0

    if args.command == "record":
        from .recorder import RecordingAborted, record

        try:
            folder = record(cfg, title=args.title)
        except RecordingAborted as exc:
            log.error("%s", exc)
            return 1
        print(f"\nRaw audio and session.json are in:\n  {folder}")
        return 0

    if args.command == "tray":
        from .tray import run_tray

        return run_tray(cfg)

    if args.command == "costs":
        from .costlog import cost_log_path, summarise_costs

        totals = summarise_costs()
        if not totals["meetings"]:
            print("No meetings processed yet.")
            return 0
        print(f"Meetings processed:      {totals['meetings']}")
        print(f"Meeting time:            {totals['meeting_minutes']:.0f} min")
        print(f"Billable audio:          {totals['billable_audio_minutes']:.0f} min")
        print(f"Chat tokens:             {totals['chat_total_tokens']:,}")
        print(f"\nPer-meeting detail: {cost_log_path()}")
        print("Multiply billable minutes by your resource's per-minute audio "
              "rate for the transcription cost.")
        return 0

    if args.command == "status":
        from .naming import find_unnamed_sessions
        from .orphans import find_orphans
        from .paths import raw_dir

        # include_locked: show sessions being processed right now, labelled so.
        orphans = find_orphans(raw_dir(), include_locked=True)
        if not orphans:
            print("No active or unprocessed recordings.")

        busy = [o for o in orphans if o.processing]
        active = [o for o in orphans if o.looks_active and not o.processing]
        pending = [
            o for o in orphans if not o.looks_active and not o.processing
        ]
        if busy:
            print("PROCESSING NOW (another job is working on these):")
            for o in busy:
                print(f"  {o.label}")
            print()
        if active:
            print("RECORDING NOW (a scribe process is still writing chunks):")
            for o in active:
                print(f"  {o.label}")
                print(f"    {o.path}")
            print()
        if pending:
            print(f"Unprocessed ({len(pending)}):")
            for o in pending:
                print(f"  {o.label}")
            print("\nRun `python -m scribe process` to finish the most recent.")

        # Finished meetings whose remote voices still say "Speaker N".
        waiting = find_unnamed_sessions(raw_dir())
        if waiting:
            print("\nWaiting for speaker names:")
            for folder in waiting:
                note = (" (names saved, note not updated yet)"
                        if _names_saved_not_applied(folder) else "")
                print(f"  {folder.name} ({_speaker_count(folder)} speakers){note}")
            print("Run: python -m scribe name-speakers")
        return 0

    if args.command == "name-speakers":
        from . import naming
        from .paths import raw_dir

        if args.window:
            from . import naming_window

            if args.folder:
                return naming_window.run_window(
                    Path(args.folder), cfg, waiting_more=0)
            found = naming.find_unnamed_sessions(raw_dir())
            if not found:
                naming_window.show_message(
                    "Meeting Scribe",
                    "No meetings are waiting for speaker names.")
                return 0
            return naming_window.run_window(
                found[0], cfg, waiting_more=len(found) - 1)

        if args.folder:
            folder = Path(args.folder)
        else:
            waiting = naming.find_unnamed_sessions(raw_dir())
            if not waiting:
                print("No meetings are waiting for speaker names.")
                return 0
            folder = waiting[0]
            print(f"Using the newest meeting waiting for names: {folder.name}")
        return naming.run(folder, cfg, set_items=args.set_items,
                          play=not args.no_play)

    if args.command == "check-azure":
        from .transcriber import AzureConfig, TranscriptionError, check_connectivity

        try:
            print(check_connectivity(AzureConfig.from_config(cfg)))
        except TranscriptionError as exc:
            log.error("%s", exc)
            return 1
        return 0

    if args.command == "check-speech":
        from .speech_transcriber import check_connectivity as check_speech
        from .transcriber import TranscriptionError

        if args.save and not args.diarization:
            parser.error("--save needs --diarization WAV")
        if args.diarization:
            import json

            from .speech_transcriber import describe_phrases, probe_diarization

            wav = Path(args.diarization)
            if not wav.is_file():
                log.error("WAV file not found: %s", wav)
                return 1
            try:
                resp = probe_diarization(cfg, wav)
            except TranscriptionError as exc:  # AuthError is a subclass
                log.error("%s", exc)
                return 1
            for key, value in describe_phrases(resp).items():
                print(f"{key}: {value}")
            if args.save:
                Path(args.save).write_text(
                    json.dumps(resp, indent=2, ensure_ascii=False),
                    encoding="utf-8")
                print(f"saved full response to {args.save}")
            return 0

        try:
            print(check_speech(cfg))
        except TranscriptionError as exc:
            log.error("%s", exc)
            return 1
        return 0

    if args.command == "process":
        from .paths import raw_dir
        from .pipeline import (
            PipelineError,
            find_latest_session,
            process_session,
            session_looks_active,
        )
        from .summariser import SummaryError
        from .transcriber import TranscriptionError

        folder = Path(args.folder) if args.folder else find_latest_session(raw_dir())
        if folder is None:
            print("No unprocessed recordings. To reprocess a specific one, "
                  "pass its folder.")
            return 1
        if args.folder:
            if session_looks_active(folder):
                print(f"{folder.name} looks like it is still recording "
                      "(files were written in the last few minutes). "
                      "Stop the recording first, then process it.")
                return 1
        else:
            log.info("Processing most recent unprocessed session: %s", folder.name)

        try:
            result = process_session(folder, cfg)
        except (PipelineError, TranscriptionError, SummaryError) as exc:
            log.error("%s", exc)
            log.error("Raw audio is retained. Fix the problem and re-run to resume.")
            return 1
        print(f"\nNote:\n  {result.note_path}")
        if not result.complete:
            print(
                f"\nIncomplete: {result.failed_segments} of "
                f"{result.total_segments} audio segments could not be "
                "transcribed. Audio is kept. Re-run `python -m scribe process` "
                "to retry."
            )
            return 2
        return 0

    return 2


def tray_main() -> int:
    """Entry point for `scribe-tray.exe` (gui-scripts, no console window).

    Autostart points here. There is no console, so sys.stderr is None and
    logging_setup deliberately attaches only the file handler.
    """
    return main(["tray"])


if __name__ == "__main__":
    sys.exit(main())
