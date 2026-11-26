"""Note writer tests: filenames, the §7 template, transcript appendix."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scribe.merger import SPEAKER_ME, SPEAKER_OTHERS, Utterance
from scribe.note_writer import build_note, note_filename, sanitise_title, write_note

T0 = datetime(2026, 7, 28, 9, 40, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(minutes=32)

SUMMARY = """## Summary

It went well.

## Key points

- One

## Decisions

- None recorded

## Action items

- [ ] Raj - update NSG rules - Tuesday

## Open questions

- Who owns the runbook?
"""


def utt(offset, speaker, text):
    return Utterance(
        start=T0 + timedelta(seconds=offset),
        end=T0 + timedelta(seconds=offset + 2),
        speaker=speaker,
        text=text,
    )


# -- filenames ------------------------------------------------------------


def test_filename_matches_the_spec_pattern():
    assert note_filename(T0, "Avantra sync") == "2026-07-28 0940 Avantra sync.md"


def test_missing_title_falls_back_to_meeting():
    assert note_filename(T0, None) == "2026-07-28 0940 Meeting.md"


def test_illegal_windows_characters_are_removed():
    name = note_filename(T0, 'Q3: rollout/plan "final" <draft>')
    for ch in '<>:"/\\|?*':
        assert ch not in name
    assert name.endswith(".md")


def test_very_long_titles_are_truncated():
    name = note_filename(T0, "x" * 300)
    assert len(name) < 130


def test_title_of_only_illegal_characters_still_yields_a_name():
    assert sanitise_title("///:::") == "Meeting"


def test_trailing_dots_are_stripped():
    """Windows silently drops trailing dots, which breaks the written path."""
    assert not sanitise_title("Planning...").endswith(".")


# -- the note template (§7) ----------------------------------------------


def test_frontmatter_is_dataview_friendly():
    note = build_note("Sync", T0, T1, SUMMARY, [], False)
    head = note.split("---")[1]
    assert "type: meeting" in head
    assert "date: 2026-07-28" in head
    assert "duration_min: 32" in head
    assert "tags: [meeting]" in head


def test_all_template_sections_are_present_in_order():
    note = build_note("Sync", T0, T1, SUMMARY, [], False)
    positions = [note.index(f"## {s}") for s in
                 ("Summary", "Key points", "Decisions", "Action items",
                  "Open questions")]
    assert positions == sorted(positions)


def test_action_items_survive_as_checkboxes():
    note = build_note("Sync", T0, T1, SUMMARY, [], False)
    assert "- [ ] Raj - update NSG rules - Tuesday" in note


def test_missing_section_becomes_a_placeholder_not_a_gap():
    note = build_note("Sync", T0, T1, "## Summary\n\nJust a summary.", [], False)
    assert "## Decisions" in note
    assert "_None recorded_" in note


def test_unparseable_summary_is_inserted_verbatim():
    """§5.6 says the summary goes in verbatim; never silently drop it."""
    note = build_note("Sync", T0, T1, "Freeform notes with no headings.", [], False)
    assert "Freeform notes with no headings." in note


def test_no_end_time_does_not_crash():
    note = build_note("Sync", T0, None, SUMMARY, [], False)
    assert "duration_min: 0" in note


# -- transcript appendix --------------------------------------------------


def test_transcript_is_excluded_by_default():
    note = build_note("Sync", T0, T1, SUMMARY,
                      [utt(0, SPEAKER_ME, "hello")], include_transcript=False)
    assert "## Transcript" not in note
    assert "hello" not in note


def test_transcript_is_appended_when_enabled():
    note = build_note("Sync", T0, T1, SUMMARY,
                      [utt(0, SPEAKER_ME, "hello"),
                       utt(5, SPEAKER_OTHERS, "hi there")],
                      include_transcript=True)
    assert "## Transcript" in note
    assert "**[09:40:00] Me:** hello" in note
    # The appendix comes after the summary sections, not before.
    assert note.index("## Summary") < note.index("## Transcript")


# -- writing --------------------------------------------------------------


def test_note_is_written_into_the_folder(tmp_path):
    path = write_note(tmp_path / "Meetings", "note.md", "content")
    assert path.read_text(encoding="utf-8") == "content"
    assert path.parent.name == "Meetings"


def test_missing_folder_is_created(tmp_path):
    path = write_note(tmp_path / "a" / "b" / "Meetings", "n.md", "x")
    assert path.exists()


def test_no_temp_file_is_left_in_the_vault(tmp_path):
    """A stray .tmp would get indexed by Obsidian."""
    write_note(tmp_path, "note.md", "content")
    assert list(tmp_path.glob("*.tmp")) == []


def test_existing_note_is_never_overwritten(tmp_path):
    """Re-processing a session must not clobber a note the user has edited."""
    first = write_note(tmp_path, "note.md", "original")
    second = write_note(tmp_path, "note.md", "reprocessed")
    assert first.read_text(encoding="utf-8") == "original"
    assert second.name == "note (2).md"


def test_repeated_writes_keep_incrementing(tmp_path):
    write_note(tmp_path, "n.md", "a")
    write_note(tmp_path, "n.md", "b")
    third = write_note(tmp_path, "n.md", "c")
    assert third.name == "n (3).md"


def test_overwrite_replaces_the_given_note_in_place(tmp_path):
    """A retry of the same session replaces its earlier note, no "(2)"."""
    first = write_note(tmp_path, "note.md", "partial")
    again = write_note(tmp_path, "note.md", "complete", overwrite=first)
    assert again == first
    assert first.read_text(encoding="utf-8") == "complete"
    assert [p.name for p in tmp_path.iterdir()] == ["note.md"]


def test_overwrite_of_a_missing_file_falls_back_to_normal_naming(tmp_path):
    gone = tmp_path / "gone.md"
    path = write_note(tmp_path, "note.md", "x", overwrite=gone)
    assert path.name == "note.md"


def test_build_note_shows_warning_under_the_title():
    note = build_note("T", T0, T1, SUMMARY, [], include_transcript=False,
                      warning="Incomplete: 1 of 2")
    lines = note.splitlines()
    assert lines[lines.index("# T") + 2] == "> [!warning] Incomplete: 1 of 2"
    assert "[!warning]" not in build_note("T", T0, T1, SUMMARY, [], False)


# -- safe overwrite of an earlier note ---------------------------------------

def test_untouched_earlier_note_is_reusable(tmp_path):
    from scribe.note_writer import content_sha256, reusable_note
    first = write_note(tmp_path, "n.md", "line1\nline2")
    assert reusable_note(tmp_path, str(first), content_sha256("line1\nline2")) == first


def test_edited_earlier_note_is_not_reusable(tmp_path):
    from scribe.note_writer import content_sha256, reusable_note
    first = write_note(tmp_path, "n.md", "original")
    sha = content_sha256("original")
    first.write_text("original + my edits", encoding="utf-8")
    assert reusable_note(tmp_path, str(first), sha) is None


def test_earlier_note_outside_the_folder_is_not_reusable(tmp_path):
    from scribe.note_writer import content_sha256, reusable_note
    vault = tmp_path / "vault"
    vault.mkdir()
    elsewhere = write_note(tmp_path / "other", "n.md", "x")
    assert reusable_note(vault, str(elsewhere), content_sha256("x")) is None


def test_missing_hash_or_path_is_not_reusable(tmp_path):
    from scribe.note_writer import reusable_note
    first = write_note(tmp_path, "n.md", "x")
    assert reusable_note(tmp_path, str(first), None) is None
    assert reusable_note(tmp_path, None, "abc") is None


# -- info box and speakers line (speaker naming) -----------------------------


def test_new_arguments_default_to_unchanged_output():
    plain = build_note("T", T0, T1, SUMMARY, [], False)
    explicit = build_note("T", T0, T1, SUMMARY, [], False,
                          warning=None, info=None, speakers=None)
    assert plain == explicit
    assert "[!info]" not in plain
    assert "speakers:" not in plain


def test_info_is_shown_as_an_info_callout_before_the_sections():
    note = build_note("T", T0, T1, SUMMARY, [], False, info="Run scribe name-speakers")
    lines = note.splitlines()
    assert lines[lines.index("# T") + 2] == "> [!info] Run scribe name-speakers"
    assert lines[lines.index("# T") + 3] == ""
    assert note.index("[!info]") < note.index("## Summary")


def test_info_comes_right_after_the_warning():
    note = build_note("T", T0, T1, SUMMARY, [], False,
                      warning="Incomplete", info="Name the speakers")
    lines = note.splitlines()
    i = lines.index("# T")
    assert lines[i + 2] == "> [!warning] Incomplete"
    assert lines[i + 4] == "> [!info] Name the speakers"


def test_newline_in_info_is_flattened_to_a_space():
    note = build_note("T", T0, T1, SUMMARY, [], False, info="line one\nline two")
    assert "> [!info] line one line two" in note.splitlines()


def test_speakers_line_follows_tags_and_is_json_quoted():
    note = build_note("T", T0, T1, SUMMARY, [], False,
                      speakers=["Albert", 'Al "Big" Bo', "Zoë", "Speaker 2"])
    lines = note.splitlines()
    i = lines.index("tags: [meeting]")
    assert lines[i + 1] == (
        'speakers: ["Albert", "Al \\"Big\\" Bo", "Zoë", "Speaker 2"]')
    assert lines[i + 2] == "---"


def test_empty_or_missing_speakers_adds_no_line():
    assert "speakers:" not in build_note("T", T0, T1, SUMMARY, [], False, speakers=[])
    assert build_note("T", T0, T1, SUMMARY, [], False, speakers=[]) == \
        build_note("T", T0, T1, SUMMARY, [], False)
