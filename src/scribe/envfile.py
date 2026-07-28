"""Load secrets from a local `.env` file (NFR-2).

The spec says secrets come from the environment, never from config.yaml or
code. A `.env` file next to the project is a convenient way to set that
environment without exporting variables in every shell, and it is already
covered by `.gitignore` so it cannot be committed by accident.

Deliberately hand-rolled rather than pulling in `python-dotenv`: the format we
need is a dozen lines of parsing, and CLAUDE.md ground rule 8 asks for
dependencies to be proposed rather than assumed.

Nothing in this module logs a value. Only key *names* are ever logged.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

# The spec's canonical name (NFR-2) comes first; the rest are accepted because
# the Azure portal and its samples label the same secret differently.
API_KEY_NAMES = (
    "AZURE_OPENAI_API_KEY",
    "AZURE_API_KEY",
    "AZURE_OPENAI_KEY",
)


def default_env_path() -> Path:
    """`.env` in the project root, next to config.yaml."""
    return Path(__file__).resolve().parents[2] / ".env"


def load_env_file(path: Path | str | None = None) -> list[str]:
    """Load KEY=VALUE pairs into os.environ. Returns the key names loaded.

    Real environment variables always win: an explicitly exported value should
    beat a stale line in a file.
    """
    path = Path(path) if path else default_env_path()
    if not path.exists():
        return []

    loaded: list[str] = []
    # utf-8-sig: files saved by Notepad carry a BOM that would otherwise end up
    # inside the first key name.
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        # Strip matching surrounding quotes, but nothing else -- a key may
        # legitimately contain '=' or trailing '=' padding.
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not key:
            continue
        if key in os.environ:
            continue
        os.environ[key] = value
        loaded.append(key)

    if loaded:
        # Names only. Never values.
        log.debug("Loaded %d value(s) from %s: %s", len(loaded), path.name,
                  ", ".join(loaded))
    return loaded


def resolve_api_key() -> tuple[str | None, str | None]:
    """Find the Azure key under any of its accepted names.

    Returns (key, name_it_was_found_under), or (None, None).
    """
    for name in API_KEY_NAMES:
        value = os.environ.get(name)
        if value:
            return value, name
    return None, None
