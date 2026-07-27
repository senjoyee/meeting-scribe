"""CLI entry point (spec FR-12).

v0.1 implements `record` and `devices`. `process` arrives with the pipeline in
v0.2 and is stubbed here so the command surface is visible.
"""

from __future__ import annotations

import argparse
import logging
import sys

from .config import ConfigError, load_config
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
    sub.add_parser("process", help="(v0.2) process a recorded session")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(verbose=args.verbose)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("Config error: %s", exc)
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

    if args.command == "process":
        log.error("`process` arrives in v0.2 (spec section 9). v0.1 is capture only.")
        return 2

    return 2


if __name__ == "__main__":
    sys.exit(main())
