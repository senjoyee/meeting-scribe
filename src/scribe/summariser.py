"""Summarise a merged transcript into meeting notes (spec §5.6).

Two paths, and the long one is mandatory rather than an afterthought:

* **Short meeting** — one call with the whole transcript.
* **Long meeting** — hierarchical map-reduce. Split into ~30-minute blocks,
  summarise each one (telling the model it is looking at part of a longer
  meeting, so it does not invent closure), then reduce the block summaries
  into a single meeting-level note.

Block summaries are cached to disk. A failed reduce call then costs one retry
rather than re-summarising eight hours of conversation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import requests

from .envfile import resolve_api_key
from .fsutil import replace_with_retry
from .merger import Utterance, to_transcript_lines
from .transcriber import (
    MAX_ATTEMPTS,
    AuthError,
    TranscriptionError,
    _backoff,
    _retry_after_seconds,
)

log = logging.getLogger(__name__)

# Spec §5.6: estimate tokens at ~4 characters, deliberately conservative so
# quality never degrades from a stuffed context window.
CHARS_PER_TOKEN = 4

TEMPERATURE = 0.2
REQUEST_TIMEOUT_S = 300

# The sections the note template (§7) expects, in order.
SECTIONS = ("Summary", "Key points", "Decisions", "Action items", "Open questions")

# Verbatim from spec §5.6, plus an explicit heading-level instruction so the
# output drops straight into the §7 template without post-processing.
SYSTEM_PROMPT = """\
You are producing meeting notes from a transcript. The note-taker is "Me". \
Other people appear in one of three ways: by a name (the note-taker named \
them), as "Speaker 1", "Speaker 2" and so on (an automatic label for one \
distinct remote voice), or as "Others" (remote voices that were not \
identified, or were too brief to separate). Speaker labels come from \
automatic voice separation and may occasionally be wrong (two people merged, \
or one person split in two), so do not draw conclusions from who-said-what \
alone when the content contradicts it. Use the labels exactly as written \
when attributing; do not invent real names for "Speaker N". Be faithful to \
the transcript; never invent facts, names, or commitments. If something is \
unclear, list it under Open questions rather than guessing.
Return Markdown with exactly these sections: **Summary** (3-6 sentences), \
**Key points** (bullets), **Decisions** (bullets; "None recorded" if empty), \
**Action items** (bullets as `- [ ] owner - action - due date if stated`), \
**Open questions** (bullets).
For action-item owners, use a name or team mentioned in the conversation \
itself, or the speaker's label ("Me", a name, or "Speaker N") ONLY if that \
speaker clearly committed to the task themselves. Otherwise write \
"unassigned". Never use "Others" as an owner.

Format each section as a level-2 Markdown heading exactly as written above, \
for example "## Summary". Output nothing before the first heading and nothing \
after the last section."""

# Map step: the model must know it is seeing a fragment.
MAP_SYSTEM_PROMPT = SYSTEM_PROMPT + """

IMPORTANT: this is only ONE PART of a longer meeting, not the whole thing. Do \
not write a conclusion or imply the meeting ended. Summarise only what happens \
in this excerpt. If a discussion is clearly unfinished at the end of the \
excerpt, record it under Open questions."""

REDUCE_SYSTEM_PROMPT = """\
You are consolidating section-by-section summaries of consecutive parts of a \
single meeting into one final set of meeting notes. Each part is labelled with \
its time range.

Rules:
- Deduplicate action items and key points that appear in several parts.
- When something evolved during the meeting, prefer the LATEST state and say \
so where it matters (for example "decision at 14:20 superseded at 16:05").
- Drop open questions that were answered in a later part.
- Never invent facts, names, or commitments that do not appear in the parts.
- Keep speaker labels ("Me", names, "Speaker N", "Others") and action-item owners exactly as written in the parts. Do not merge "Speaker N" into a real name or guess who they are. An owner that is "unassigned" stays "unassigned". Never use "Others" as an owner.

Return Markdown with exactly these level-2 sections: "## Summary" (3-6 \
sentences covering the whole meeting), "## Key points", "## Decisions" \
("None recorded" if empty), "## Action items" (bullets as \
`- [ ] owner - action - due date if stated`), "## Open questions". Output \
nothing before the first heading and nothing after the last section."""


class SummaryError(Exception):
    """Summarisation failed."""


@dataclass
class SummaryResult:
    markdown: str
    blocks: int = 0                    # 0 means the single-call path was used
    prompt_tokens_est: int = 0
    usage: dict = field(default_factory=dict)


@dataclass
class ChatConfig:
    endpoint: str
    api_version: str
    deployment: str

    @classmethod
    def from_config(cls, cfg) -> "ChatConfig":
        az = cfg.azure_openai
        endpoint = str(az.get("endpoint", "")).rstrip("/")
        if not endpoint or "<" in endpoint:
            raise SummaryError("azure_openai.endpoint is not set in config.yaml")
        deployment = str(az.get("chat_deployment", "")).strip()
        if not deployment:
            raise SummaryError("azure_openai.chat_deployment is not set")
        return cls(endpoint, str(az.get("api_version", "")), deployment)

    @property
    def url(self) -> str:
        return (
            f"{self.endpoint}/openai/deployments/{self.deployment}"
            f"/chat/completions?api-version={self.api_version}"
        )


def estimate_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN


def chat(chat_cfg: ChatConfig, system: str, user: str) -> tuple[str, dict]:
    """One chat completion, with the same retry policy as transcription."""
    key, _ = resolve_api_key()
    if not key:
        raise AuthError("No Azure API key found (see .env or the environment).")

    payload = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": TEMPERATURE,
    }

    last: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = requests.post(
                chat_cfg.url,
                headers={"api-key": key, "Content-Type": "application/json"},
                json=payload,
                timeout=REQUEST_TIMEOUT_S,
            )
        except requests.RequestException as exc:
            last = exc
            log.warning("Chat request failed (%s), attempt %d/%d",
                        exc, attempt, MAX_ATTEMPTS)
            _sleep(attempt)
            continue

        if response.status_code in (401, 403):
            raise AuthError(f"Azure rejected the credentials ({response.status_code}).")
        if response.status_code == 404:
            raise SummaryError(
                f"Chat deployment '{chat_cfg.deployment}' not found (404). "
                "Check azure_openai.chat_deployment in config.yaml."
            )
        if response.status_code == 400 and "temperature" in response.text.lower():
            # Some newer deployments accept only the default temperature.
            # Drop the parameter and retry rather than failing the run.
            if "temperature" in payload:
                log.info("Deployment rejected temperature; retrying with default")
                payload.pop("temperature")
                continue
        if response.status_code == 429 or response.status_code >= 500:
            log.warning("Chat HTTP %d, attempt %d/%d",
                        response.status_code, attempt, MAX_ATTEMPTS)
            _sleep(attempt, _retry_after_seconds(response))
            last = SummaryError(f"HTTP {response.status_code}")
            continue
        if not response.ok:
            raise SummaryError(f"HTTP {response.status_code}: {response.text[:400]}")

        body = response.json()
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as exc:
            raise SummaryError(f"Unexpected chat response shape: {body}") from exc
        if not content or not content.strip():
            raise SummaryError("Chat deployment returned empty content")
        return content.strip(), body.get("usage", {})

    raise SummaryError(f"Chat failed after {MAX_ATTEMPTS} attempts ({last})")


def split_into_blocks(
    utterances: list[Utterance], block_minutes: float
) -> list[list[Utterance]]:
    """Group utterances into ~N-minute blocks, cutting on utterance boundaries.

    Cutting between utterances rather than at a fixed offset is the "natural
    boundaries" part of §5.6 — a block never begins mid-sentence.
    """
    if not utterances:
        return []
    blocks: list[list[Utterance]] = []
    current: list[Utterance] = []
    block_start = utterances[0].start

    for u in utterances:
        elapsed = (u.start - block_start).total_seconds() / 60
        if current and elapsed >= block_minutes:
            blocks.append(current)
            current = []
            block_start = u.start
        current.append(u)
    if current:
        blocks.append(current)
    return blocks


def _block_text(block: list[Utterance]) -> str:
    return "\n".join(to_transcript_lines(block))


def _time_range(block: list[Utterance]) -> str:
    return (
        f"{block[0].start.strftime('%H:%M')}-{block[-1].end.strftime('%H:%M')}"
    )


_CACHE_TAG = "<!-- scribe-cache: "


def _block_fingerprint(i: int, rng: str, block_text: str, chat_cfg: ChatConfig) -> str:
    """Hash of everything that decides what a block summary says.

    Blocks are cached by number, but "block 2" covers different minutes if
    map_block_minutes changes or the transcript changes (e.g. a partial
    session retried). So the cache is keyed on the content, not the number.
    """
    payload = json.dumps(
        {"index": i, "range": rng, "text": block_text,
         "prompt": MAP_SYSTEM_PROMPT, "deployment": chat_cfg.deployment,
         "temperature": TEMPERATURE},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_block_cache(path: Path, fp: str) -> str | None:
    """Return the cached block body if its header matches `fp`, else None.

    Files with no header (written before fingerprints existed) count as stale
    and are re-summarised. Unlike transcription, a summary is cheap, and the
    old numbering demonstrably mixed up time ranges, so we do not trust them.
    """
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    first, _, rest = text.partition("\n")
    if not (first.startswith(_CACHE_TAG) and first.endswith(" -->")):
        return None
    if first[len(_CACHE_TAG):-len(" -->")].strip() != fp:
        return None
    return rest


def summarise(
    utterances: list[Utterance], cfg, session_dir: Path
) -> SummaryResult:
    """Produce the meeting note body, choosing single-call or map-reduce."""
    if not utterances:
        raise SummaryError("Nothing to summarise - the transcript is empty.")

    chat_cfg = ChatConfig.from_config(cfg)
    pipe = cfg.pipeline or {}
    budget = int(pipe.get("summary_context_budget_tokens", 60000))
    block_minutes = float(pipe.get("map_block_minutes", 30))

    transcript = "\n".join(to_transcript_lines(utterances))
    tokens = estimate_tokens(transcript)
    log.info("Transcript is ~%d token(s) against a budget of %d", tokens, budget)

    if tokens <= budget:
        log.info("Summarising in a single call")
        markdown, usage = chat(chat_cfg, SYSTEM_PROMPT, transcript)
        _log_usage(usage)
        return SummaryResult(markdown=markdown, blocks=0,
                             prompt_tokens_est=tokens, usage=usage)

    # -- map-reduce -----------------------------------------------------
    blocks = split_into_blocks(utterances, block_minutes)
    log.info("Transcript exceeds the budget; using map-reduce over %d block(s) "
             "of ~%.0f minute(s)", len(blocks), block_minutes)

    cache_dir = session_dir / "summaries"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Block files beyond the current count are leftovers from an earlier run
    # with different settings. Remove them so they can never be read.
    for old in cache_dir.glob("block_*.md"):
        stem = old.stem.split("_", 1)[-1]
        if stem.isdigit() and int(stem) > len(blocks):
            old.unlink(missing_ok=True)

    block_summaries: list[str] = []
    total_usage: dict = {}
    for i, block in enumerate(blocks, start=1):
        rng = _time_range(block)
        cache = cache_dir / f"block_{i:03d}.md"
        fp = _block_fingerprint(i, rng, _block_text(block), chat_cfg)
        cached_body = _read_block_cache(cache, fp)
        if cached_body is not None:
            log.info("Block %d/%d (%s): using cached summary", i, len(blocks), rng)
            block_summaries.append(cached_body)
            continue

        log.info("Block %d/%d (%s): summarising", i, len(blocks), rng)
        text, usage = chat(
            chat_cfg,
            MAP_SYSTEM_PROMPT,
            f"Meeting excerpt, {rng}:\n\n{_block_text(block)}",
        )
        _accumulate(total_usage, usage)
        body = f"### Part {i} ({rng})\n\n{text}"
        # Cache before continuing: a failure later must not re-bill this block.
        tmp = cache.with_suffix(f".md.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(f"{_CACHE_TAG}{fp} -->\n{body}", encoding="utf-8")
            replace_with_retry(tmp, cache)
        finally:
            tmp.unlink(missing_ok=True)
        block_summaries.append(body)

    log.info("Reducing %d block summaries into the final note", len(blocks))
    markdown, usage = chat(
        chat_cfg, REDUCE_SYSTEM_PROMPT, "\n\n---\n\n".join(block_summaries)
    )
    _accumulate(total_usage, usage)
    _log_usage(total_usage)
    return SummaryResult(markdown=markdown, blocks=len(blocks),
                         prompt_tokens_est=tokens, usage=total_usage)


def extract_sections(markdown: str) -> dict[str, str]:
    """Split the model's Markdown into the §7 template's sections.

    Tolerant of `## Summary`, `**Summary**` and `Summary:` because model output
    formatting drifts. Anything unparseable is returned under "" so the caller
    can fall back to inserting the whole response verbatim.
    """
    sections: dict[str, str] = {}
    pattern = re.compile(
        r"^\s*(?:#{1,4}\s*|\*\*)?(" + "|".join(re.escape(s) for s in SECTIONS) + r")"
        r"(?:\*\*)?\s*:?\s*$",
        re.IGNORECASE | re.MULTILINE,
    )
    matches = list(pattern.finditer(markdown))
    if not matches:
        return {"": markdown.strip()}

    for i, match in enumerate(matches):
        name = next(s for s in SECTIONS if s.lower() == match.group(1).lower())
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        sections[name] = markdown[match.end():end].strip()
    return sections


def _sleep(attempt: int, retry_after: float | None = None) -> None:
    import time

    time.sleep(retry_after if retry_after is not None else _backoff(attempt))


def _accumulate(total: dict, usage: dict) -> None:
    for key, value in (usage or {}).items():
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value


def _log_usage(usage: dict) -> None:
    if usage:
        # NFR-5: cost transparency.
        log.info("Chat tokens - prompt: %s, completion: %s, total: %s",
                 usage.get("prompt_tokens", "?"),
                 usage.get("completion_tokens", "?"),
                 usage.get("total_tokens", "?"))
