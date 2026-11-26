"""Speaker labels for the remote (loopback) stream. Pure logic, no I/O.

Azure Speech tags each phrase on the loopback with a speaker number. Those
numbers are only meaningful inside ONE upload window, so we key a speaker as
(window, raw number). This module turns those keys into friendly labels:
"Speaker 1", "Speaker 2"... numbered by who is heard first. People who barely
spoke are folded into "Others". Later the user can rename labels ("Albert").

Nothing here touches disk or the network, so it is easy to test.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime

from .merger import SPEAKER_OTHERS, Utterance

# Status values stored in session.json.
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_OFF = "off"

# Wording lives in constants so later steps (CLI, note writer) can reuse it.
CALLOUT_ONE = ("1 remote voice labelled Speaker 1. "
               "Use \"Name speakers\" in the tray menu "
               "(or run `scribe name-speakers`) to name it.")
CALLOUT_MANY = ("{n} remote voices labelled Speaker 1–{n}. "
                "Use \"Name speakers\" in the tray menu "
                "(or run `scribe name-speakers`) to name them.")
CALLOUT_PARTIAL = ("{who} not named yet. Use \"Name speakers\" in the tray "
                   "menu (or run `scribe name-speakers`).")
CALLOUT_FAILED = ("Speaker labels were not available for this meeting, "
                  "so remote voices are shown as Others.")

MAX_NAME_LEN = 40
_RESERVED_NAMES = {"me", "others"}
_BAD_NAME_CHARS = set("*[]#`")
_QUOTE_MAX = 100
_QUOTE_MIN_WORDS = 4


@dataclass
class SpeakerInfo:
    label: str                      # "S1", "S2", ...
    talk_s: float                   # total seconds of speech
    first_heard: datetime
    quote: str                      # a short sample sentence, for the naming UI
    keys: list[str] = field(default_factory=list)  # speaker_keys merged in

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "talk_s": round(self.talk_s, 1),
            "first_heard": self.first_heard.isoformat(),
            "quote": self.quote,
            "keys": list(self.keys),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SpeakerInfo":
        return cls(
            label=d["label"],
            talk_s=float(d["talk_s"]),
            first_heard=datetime.fromisoformat(d["first_heard"]),
            quote=d.get("quote", ""),
            keys=list(d.get("keys", [])),
        )


@dataclass
class SpeakerMap:
    status: str = STATUS_OFF        # "ok" | "failed" | "off"
    speakers: list[SpeakerInfo] = field(default_factory=list)
    key_to_label: dict[str, str] = field(default_factory=dict)
    folded: int = 0                 # how many keys were folded into Others

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "speakers": [s.to_dict() for s in self.speakers],
            "key_to_label": dict(self.key_to_label),
            "folded": self.folded,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SpeakerMap":
        return cls(
            status=d.get("status", STATUS_OFF),
            speakers=[SpeakerInfo.from_dict(s) for s in d.get("speakers", [])],
            key_to_label=dict(d.get("key_to_label", {})),
            folded=int(d.get("folded", 0)),
        )


def make_key(u: Utterance) -> str | None:
    """Stable speaker key for one utterance, or None if it has no speaker.

    Only the remote stream is diarized. raw_speaker can legitimately be 0, so
    this must be an `is None` check, never a truthiness check.
    """
    if u.stream != "sys" or u.raw_speaker is None or u.window is None:
        return None
    return f"w{u.window}:{u.raw_speaker}"


def display_label(label: str) -> str:
    """'S2' -> 'Speaker 2'."""
    return f"Speaker {label[1:]}"


def _cut(text: str) -> str:
    """Shorten text for a quote: end at a sentence end, else a word boundary."""
    text = " ".join(text.split())
    for m in re.finditer(r"[.?!]", text[:_QUOTE_MAX]):
        end = m.end()
        # Only count it as a sentence end if followed by a space or the end
        # (so "3.5 million" is not cut after "3.").
        if end == len(text) or text[end].isspace():
            return text[:end]
    if len(text) <= _QUOTE_MAX:
        return text
    head = text[:_QUOTE_MAX]
    if " " in head and not text[_QUOTE_MAX].isspace():
        head = head.rsplit(" ", 1)[0]
    return head.rstrip() + "…"


def _quote_for(utts: list[Utterance]) -> str:
    """First utterance with 4+ words, else just the first one."""
    for u in utts:
        if len(u.text.split()) >= _QUOTE_MIN_WORDS:
            return _cut(u.text)
    return _cut(utts[0].text)


def assign_labels(utterances: list[Utterance],
                  min_speaker_seconds: float) -> SpeakerMap:
    """Work out who is Speaker 1..N and who is folded into Others."""
    sys_utts = [u for u in utterances if u.stream == "sys"]
    by_key: dict[str, list[Utterance]] = {}
    for u in sorted(sys_utts, key=lambda u: u.start):
        key = make_key(u)
        if key is not None:
            by_key.setdefault(key, []).append(u)

    # "failed" = the remote stream has speech but Azure gave no numbers at all.
    status = STATUS_OK
    if sys_utts and all(u.raw_speaker is None for u in sys_utts):
        status = STATUS_FAILED

    smap = SpeakerMap(status=status)
    kept: list[tuple[str, list[Utterance], float]] = []
    for key, utts in by_key.items():
        talk = sum(u.duration_s for u in utts)
        if talk < min_speaker_seconds:
            smap.key_to_label[key] = SPEAKER_OTHERS
            smap.folded += 1
        else:
            kept.append((key, utts, talk))

    # Number by first heard; the key string breaks ties so output is stable.
    kept.sort(key=lambda t: (t[1][0].start, t[0]))
    for n, (key, utts, talk) in enumerate(kept, start=1):
        label = f"S{n}"
        smap.key_to_label[key] = label
        smap.speakers.append(SpeakerInfo(
            label=label, talk_s=talk, first_heard=utts[0].start,
            quote=_quote_for(utts), keys=[key],
        ))
    return smap


def label_utterances(utterances: list[Utterance],
                     smap: SpeakerMap) -> list[Utterance]:
    """Return copies with speaker_key set and remote speakers relabelled."""
    out: list[Utterance] = []
    for u in utterances:
        key = make_key(u)
        if key is None:
            out.append(replace(u))
            continue
        label = smap.key_to_label.get(key, SPEAKER_OTHERS)
        speaker = (SPEAKER_OTHERS if label == SPEAKER_OTHERS
                   else display_label(label))
        out.append(replace(u, speaker_key=key, speaker=speaker))
    return out


def apply_names(utterances: list[Utterance], smap: SpeakerMap,
                names: dict[str, str]) -> list[Utterance]:
    """Swap "Speaker N" for the user's name where one was given."""
    display_to_name = {
        display_label(s.label): names[s.label]
        for s in smap.speakers if names.get(s.label)
    }
    return [
        replace(u, speaker=display_to_name[u.speaker])
        if u.speaker in display_to_name else replace(u)
        for u in utterances
    ]


def _fp(obj) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def map_fp(smap: SpeakerMap) -> str:
    """Fingerprint of label -> keys only (not talk time or quote, which can
    wobble), used to spot that old names no longer fit a rebuilt map."""
    return _fp({s.label: sorted(s.keys) for s in smap.speakers})


def names_fp(names: dict[str, str]) -> str:
    """Fingerprint of the names, used to know when the note needs rebuilding."""
    return _fp(sorted(names.items()))


def strip_invisible(text: str) -> str:
    """Remove invisible "format" characters (Unicode category Cf), such as
    U+FEFF, U+200B and U+200E. Visible text is left alone."""
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def clean_name(raw: str) -> str | None:
    """Tidy a typed name; None if it is not acceptable.

    Invisible "format" characters (byte-order mark, zero-width space, left-to-
    right marks and similar) are silently removed first. Piped input and names
    pasted from Teams or Outlook can carry them, and they would otherwise end
    up in the note without anyone being able to see them.

    Rejected: empty, over 40 characters, control characters (incl. newline),
    any of * [ ] # ` (they would break Markdown), and the reserved labels
    "me" / "others". The checks run after the invisible characters are gone.
    """
    if raw is None:
        return None
    name = strip_invisible(raw).strip()
    if not name or len(name) > MAX_NAME_LEN:
        return None
    # Check control chars BEFORE collapsing whitespace, which would hide them.
    if any(unicodedata.category(c) == "Cc" for c in name):
        return None
    if any(c in _BAD_NAME_CHARS for c in name):
        return None
    name = " ".join(name.split())
    if name.lower() in _RESERVED_NAMES:
        return None
    return name


def parse_set(items: list[str], smap: SpeakerMap) -> dict[str, str]:
    """Parse CLI --set items like "S1=Albert", "s1=Albert" or "1=Albert"."""
    known = {s.label for s in smap.speakers}
    result: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(
                f"Expected LABEL=NAME (for example S1=Albert), got: {item!r}")
        left, right = item.split("=", 1)
        label = left.strip().upper()
        if label.isdigit():
            label = f"S{label}"
        if label not in known:
            raise ValueError(
                f"Unknown speaker {left.strip()!r}. Known speakers: "
                f"{', '.join(sorted(known)) or 'none'}")
        name = clean_name(right)
        if name is None:
            raise ValueError(
                f"Invalid name {right!r} for {label}: use 1-{MAX_NAME_LEN} "
                "characters, no * [ ] # ` and not 'Me' or 'Others'")
        result[label] = name
    return result


def callout_text(smap: SpeakerMap, names: dict[str, str]) -> str | None:
    """Text for the note's info callout, or None when nothing needs saying."""
    if smap.status == STATUS_FAILED:
        return CALLOUT_FAILED
    if smap.status != STATUS_OK or not smap.speakers:
        return None
    unnamed = [s for s in smap.speakers if not names.get(s.label)]
    if not unnamed:
        return None
    if len(unnamed) == len(smap.speakers):
        if len(unnamed) == 1:
            return CALLOUT_ONE
        return CALLOUT_MANY.format(n=len(unnamed))
    labels = [display_label(s.label) for s in unnamed]
    if len(labels) == 1:
        who = f"{labels[0]} is"
    else:
        who = f"{', '.join(labels[:-1])} and {labels[-1]} are"
    return CALLOUT_PARTIAL.format(who=who)
