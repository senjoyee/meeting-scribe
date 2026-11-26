"""Summariser tests: path selection, block splitting, section parsing, caching.

All offline — the chat call is stubbed. What matters here is the routing logic
and the map-reduce bookkeeping, not the model's prose.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from scribe.merger import SPEAKER_ME, SPEAKER_OTHERS, Utterance
from scribe.summariser import (
    SECTIONS,
    ChatConfig,
    SummaryError,
    estimate_tokens,
    extract_sections,
    split_into_blocks,
    summarise,
)

T0 = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)

GOOD_SUMMARY = """## Summary

We discussed the rollout.

## Key points

- Point one
- Point two

## Decisions

- Go ahead on Friday

## Action items

- [ ] Raj - update the NSG rules - by Tuesday

## Open questions

- Who owns the runbook?
"""


class FakeCfg:
    def __init__(self, budget=60000, block_minutes=30):
        self.azure_openai = {
            "endpoint": "https://example.openai.azure.com",
            "api_version": "2024-06-01",
            "chat_deployment": "gpt-5.4",
        }
        self.pipeline = {
            "summary_context_budget_tokens": budget,
            "map_block_minutes": block_minutes,
        }
        self.output: dict = {}


def utts(count: int, spacing_s: float = 60.0, text: str = "some words here"):
    return [
        Utterance(
            start=T0 + timedelta(seconds=i * spacing_s),
            end=T0 + timedelta(seconds=i * spacing_s + 5),
            speaker=SPEAKER_ME if i % 2 else SPEAKER_OTHERS,
            text=f"{text} {i}",
        )
        for i in range(count)
    ]


@pytest.fixture
def calls(monkeypatch):
    """Record every chat call and return a canned summary."""
    seen = []

    def fake_chat(chat_cfg, system, user):
        seen.append({"system": system, "user": user})
        return GOOD_SUMMARY, {"prompt_tokens": 100, "completion_tokens": 50,
                              "total_tokens": 150}

    monkeypatch.setattr("scribe.summariser.chat", fake_chat)
    return seen


# -- path selection -------------------------------------------------------


def test_short_transcript_uses_a_single_call(tmp_path, calls):
    result = summarise(utts(5), FakeCfg(budget=60000), tmp_path)
    assert len(calls) == 1
    assert result.blocks == 0


def test_long_transcript_switches_to_map_reduce(tmp_path, calls):
    # Tiny budget forces the hierarchical path regardless of real length.
    result = summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    assert result.blocks > 1
    # One call per block, plus the reduce call.
    assert len(calls) == result.blocks + 1


def test_map_calls_tell_the_model_it_is_a_fragment(tmp_path, calls):
    """Otherwise the model invents a conclusion for every block (§5.6)."""
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    assert "ONE PART of a longer meeting" in calls[0]["system"]


def test_reduce_call_asks_for_deduplication_and_latest_state(tmp_path, calls):
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    reduce_system = calls[-1]["system"]
    assert "Deduplicate" in reduce_system
    assert "LATEST" in reduce_system


def test_empty_transcript_is_an_error(tmp_path):
    with pytest.raises(SummaryError, match="empty"):
        summarise([], FakeCfg(), tmp_path)


# -- block summary caching (§5.6 step 3) ---------------------------------


def test_block_summaries_are_cached_to_disk(tmp_path, calls):
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    cached = sorted((tmp_path / "summaries").glob("block_*.md"))
    assert cached, "no block summaries were cached"
    assert list((tmp_path / "summaries").glob("*.tmp")) == []


def test_rerun_reuses_cached_blocks_and_only_redoes_the_reduce(tmp_path, calls):
    """A failed final call must not re-summarise hours of content."""
    first = summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    calls.clear()
    second = summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    assert second.blocks == first.blocks
    assert len(calls) == 1, "cached block summaries were re-generated"


# -- block splitting ------------------------------------------------------


def test_blocks_respect_the_configured_length():
    blocks = split_into_blocks(utts(90, spacing_s=60), block_minutes=30)
    assert len(blocks) == 3
    for b in blocks:
        span = (b[-1].start - b[0].start).total_seconds() / 60
        assert span < 30 + 1


def test_no_utterance_is_lost_or_duplicated_when_splitting():
    original = utts(90, spacing_s=60)
    blocks = split_into_blocks(original, block_minutes=30)
    flat = [u for b in blocks for u in b]
    assert len(flat) == len(original)
    assert [u.text for u in flat] == [u.text for u in original]


def test_blocks_never_start_mid_utterance():
    """Boundaries land between utterances, which is §5.6's natural boundary."""
    blocks = split_into_blocks(utts(90, spacing_s=60), block_minutes=30)
    for b in blocks:
        assert b[0].text.endswith(tuple("0123456789"))


def test_a_short_meeting_is_one_block():
    assert len(split_into_blocks(utts(5, spacing_s=60), block_minutes=30)) == 1


def test_splitting_nothing_yields_nothing():
    assert split_into_blocks([], 30) == []


# -- section parsing ------------------------------------------------------


def test_all_template_sections_are_extracted():
    got = extract_sections(GOOD_SUMMARY)
    assert set(got) == set(SECTIONS)
    assert "Go ahead on Friday" in got["Decisions"]


def test_bold_headings_are_tolerated():
    md = "**Summary**\nText here\n\n**Key points**\n- a\n"
    got = extract_sections(md)
    assert got["Summary"] == "Text here"
    assert got["Key points"] == "- a"


def test_colon_headings_are_tolerated():
    got = extract_sections("Summary:\nText\n\nDecisions:\nNone recorded\n")
    assert got["Summary"] == "Text"


def test_unparseable_output_is_returned_whole_not_dropped():
    """Losing the model's output entirely would be worse than odd formatting."""
    got = extract_sections("The meeting went well and here are some notes.")
    assert "" in got
    assert got[""].startswith("The meeting went well")


def test_action_items_keep_their_checkbox_syntax():
    got = extract_sections(GOOD_SUMMARY)
    assert got["Action items"].startswith("- [ ]")


# -- misc -----------------------------------------------------------------


def test_token_estimate_uses_four_chars_per_token():
    assert estimate_tokens("a" * 400) == 100


def test_chat_url_targets_the_chat_completions_route():
    cfg = ChatConfig.from_config(FakeCfg())
    assert cfg.url == (
        "https://example.openai.azure.com/openai/deployments/gpt-5.4"
        "/chat/completions?api-version=2024-06-01"
    )


def test_missing_chat_deployment_is_rejected():
    cfg = FakeCfg()
    cfg.azure_openai["chat_deployment"] = ""
    with pytest.raises(SummaryError, match="chat_deployment"):
        ChatConfig.from_config(cfg)


# -- block cache fingerprints --------------------------------------------


def _parts(user_text):
    import re
    return re.findall(r"### Part \d+ \([0-9:\-]+\)", user_text)


def test_changing_block_size_never_mixes_old_and_new_blocks(tmp_path, calls):
    summarise(utts(120), FakeCfg(budget=10, block_minutes=60), tmp_path)
    calls.clear()
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)

    # Every block changed range, so all 4 were re-summarised, then the reduce.
    assert len(calls) == 5
    assert _parts(calls[-1]["user"]) == [
        "### Part 1 (09:40-10:09)", "### Part 2 (10:10-10:39)",
        "### Part 3 (10:40-11:09)", "### Part 4 (11:10-11:39)",
    ]


def test_shrinking_block_count_removes_leftover_block_files(tmp_path, calls):
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    summarise(utts(120), FakeCfg(budget=10, block_minutes=60), tmp_path)
    files = sorted(p.name for p in (tmp_path / "summaries").glob("block_*.md"))
    assert files == ["block_001.md", "block_002.md"]
    assert len(_parts(calls[-1]["user"])) == 2


def test_cached_block_has_header_and_is_reused_without_it(tmp_path, calls):
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    first = (tmp_path / "summaries" / "block_001.md").read_text(encoding="utf-8")
    assert first.startswith("<!-- scribe-cache: ")
    calls.clear()
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    assert len(calls) == 1  # reduce only
    assert "scribe-cache" not in calls[0]["user"]


def test_changed_transcript_re_summarises_that_block(tmp_path, calls):
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    calls.clear()
    summarise(utts(120, text="different words"),
              FakeCfg(budget=10, block_minutes=30), tmp_path)
    assert len(calls) == 5


def test_headerless_legacy_block_is_re_summarised(tmp_path, calls):
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    block = tmp_path / "summaries" / "block_002.md"
    text = block.read_text(encoding="utf-8")
    block.write_text(text.split("\n", 1)[1], encoding="utf-8")  # drop header
    calls.clear()
    summarise(utts(120), FakeCfg(budget=10, block_minutes=30), tmp_path)
    assert len(calls) == 2  # block 2 again + reduce


# -- speaker labels in the prompt (speaker naming) ---------------------------


def test_prompt_explains_speaker_labels_and_owner_rule():
    from scribe.summariser import MAP_SYSTEM_PROMPT, SYSTEM_PROMPT

    for prompt in (SYSTEM_PROMPT, MAP_SYSTEM_PROMPT):
        for word in ('"Me"', '"Speaker 1"', '"Others"', '"unassigned"',
                     'Never use "Others" as an owner'):
            assert word in prompt
        for section in SECTIONS:
            assert f"**{section}**" in prompt
        assert 'level-2 Markdown heading exactly as written above' in prompt
        assert "never invent facts" in prompt


def test_reduce_prompt_protects_speaker_labels_and_owners():
    from scribe.summariser import REDUCE_SYSTEM_PROMPT

    assert '"Speaker N"' in REDUCE_SYSTEM_PROMPT
    assert '"unassigned"' in REDUCE_SYSTEM_PROMPT
    assert 'Never use "Others" as an owner' in REDUCE_SYSTEM_PROMPT
