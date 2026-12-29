# Phase 1b plan (from tier-opus, 2026-11-26) — APPROVED by user 2026-11-26

## Approved choices (user: "good with your choices, go for it")
1. Unnamed clips kept up to 14 days then swept (option B in step 6b).
2. In name-speakers: Enter replays clip, `-` skips (keeps default label).
3. Pressing Save counts as named → clips deleted.
4. Add read-only `speakers:` frontmatter line (output only).
5. Rename summary tokens logged only, not written to costs.csv.

Source of truth for the feature: `docs/speaker-naming-design.md`. This plan implements it.
Each step: tier-sonnet implements, ≤~3 source files, `python -m pytest -q` green, synthetic test data only.

## Findings that shape the plan
- `build_definition` already sends `"diarization": {"enabled": true, "maxSpeakers": N}` for sys only (speech_transcriber.py:78-82). MS Learn (2025-10-15) confirms the shape; maxSpeakers 2-35; mono only; phrases carry **integer `speaker` starting at 0**. Docs silent on en-GB support and on diarization billing.
- **Speaker 0 trap**: always test `is None`, never truthiness.
- Fingerprint (speech_transcriber.py:194-208) includes diarization flags for BOTH streams → toggling re-bills mic. Step 1 fixes: mic records `"diarization": False` always.
- `utterances_from_speech` (merger.py:145-153) lacks window index and offset; `merge()` (merger.py:169-171) drops raw_speaker → label BEFORE merge.
- Incomplete-warning text built inline (pipeline.py:234-238), not saved → must persist counts for rebuild.
- `SYSTEM_PROMPT` hard-codes Me/Others (summariser.py:55-65); block-cache fp includes prompt + text, so prompt change/rename invalidates correctly (long meetings re-summarise blocks once).
- `build_note` only has `warning` callout, fixed frontmatter (note_writer.py:50-87); edit protection `reusable_note`/`write_note` (122-186).
- `session_lock` (proclock.py:66) must not be taken twice in one flow.
- `DiarizationConfig` default enabled=True in config.py:56-60 but config.yaml false; test_config_validation.py:129-134 checks false.
- Fixture `speech_env` in tests/test_pipeline_speech.py:34-67 can add `speaker`.

## Steps
1. **Probe tool** (speech_transcriber.py, __main__.py, test_speech_transcriber.py): `probe_diarization(cfg, wav)` (one POST, sys definition with diarization forced on, strip `words`); pure `describe_phrases(resp)` (count, with-speaker count incl. 0, distinct values, type names, min, first phrase keys); mic fingerprint always diarization False; `check-speech --diarization WAV --save PATH`. No live call.
1b. **Live check — NEEDS USER OK (~£0.01)**: main session writes PowerShell script in scratchpad using built-in `System.Speech` (2 installed voices, ~12 alternating lines, 16 kHz 16-bit mono, 60-90 s). Run `python -m scribe check-speech --diarization <wav> --save <json>`. Pass = HTTP 200, every phrase has speaker, ints, ≥2 distinct. Record in PROGRESS.md; copy JSON to `tests/fixtures/speech_diarized_tts.json` (synthetic, safe). Mismatch → STOP, back to tier-opus.
2. **Utterance fields** (merger.py, pipeline.py write_utterances, test_merger_speech.py, test_pipeline_speech.py): optional `stream`, `window`, `offset_ms`, `speaker_key`; raw_speaker only for sys.
3. **New pure `speakers.py`** + test_speakers.py: `SpeakerMap`; `assign_labels(utts, min_speaker_seconds)` group by (window, raw_speaker), fold short talkers to Others, number S1..SN by first heard, quote = first ≥4-word utterance cut at sentence end ≤100 chars; status ok/failed (failed if sys utts but none has speaker); `label_utterances`; `apply_names` (dataclasses.replace); `map_fp`; `names_fp`; `clean_name` (trim, ≤40 chars, no `*[]#`/backtick/newline/control, reject "me"); `parse_set` (S1=/s1=/1=); `callout_text` (singular/plural; failed wording).
4. **New `clips.py`** + test_clips.py: `pick_clip` (longest utterance, ≤8 s, ≥0.5 s), `write_clip` via `wave` setpos + atomic replace_with_retry, `delete_clips` (speakers/*.wav).
5. **Prompt + note** (summariser.py, note_writer.py + tests): new prompt wording (Me / names / Speaker N / Others; labels may be wrong; owner = speaker label only if they clearly committed, else "unassigned"); `build_note(info=..., speakers=[...])` → `> [!info]` after warning, frontmatter `speakers: [json-quoted]` after tags. No args → identical output.
6a. **Pipeline labels** (pipeline.py + new test_pipeline_diarization.py): assign/label if enabled else status "off"; map_fp; stale-name guard (fp changed → move names to `speaker_names_stale`, clear `speakers_named_at`, warn); write_utterances with default labels; merge(apply_names(...)); manifest `diarization_status`, `speakers` (sample None), `folded_speakers`, `speaker_map_fp`, `transcribed_segments {failed,total}`, `billable_minutes`; extract `_summarise_and_write_note(...)` storing `note_speaker_names_fp`; extract `_write_manifest`. Whisper path unchanged.
6b. **Pipeline clips**: if ok and not already named with matching fp → delete then cut `speakers/S{n}.wav` from `segments_speech/sys_win_{window:04d}.wav`; failures → sample None. Retention with keep_audio false deletes clips (option A) OR option B: `clips.sweep_old_clips(raw_root, days=14)` at start of process + name-speakers.
7. **Rebuild** (pipeline.py + new test_rebuild_note.py): `rebuild_note_locked(session_dir, cfg, manifest) -> RebuildResult(note_path, replaced_in_place)` from utterances.json only; no status change, no cost row, no Speech, no audio. Public `rebuild_note` takes lock.
8. **`name-speakers`** (new naming.py, __main__.py, test_naming.py, test_cli.py): `find_unnamed_sessions`; `run(session_dir, cfg, set_items, play, ask, out, player)`; refusals; lock + SessionBusy message; interactive loop (Enter replay / `-` keep / name); Ctrl+C → "Nothing saved." exit 130; confirm `[Y/n]`; save names + `speakers_named_at` + delete clips; rebuild if names_fp differs; edited-note message; rebuild failure keeps names, re-run finishes. Player `winsound.PlaySound` async, errors non-fatal. CLI `name-speakers [folder] [--set K=V ...] [--no-play]`; `status` lists "Waiting for speaker names".
9. **Switch on** (config.yaml diarization.enabled true + comment, test_config_validation.py expect True, PROGRESS.md Phase 1b section).
10. **Live E2E — NEEDS USER OK (~£0.30-0.45)**: NOTE the Phase 1a scratch copy was deleted, so make a FRESH copy of `%LOCALAPPDATA%\MeetingScribe\raw\2026-07-28T094007` to scratchpad (no caches → mic re-uploaded too, ~£0.41) + scratch config with output.folder in scratchpad; `process`, then `name-speakers`; check manifest, clips, note, callout gone. User checks Azure Cost Management for diarization billing.

## Risks noted
Shape mismatch (1b blocks); en-GB unsupported → "failed" status fallback; two people merged into one label unfixable in 1b; >120 min windows relabel (Phase 3); archived sessions need explicit folder; unverified: diarization meter billing, gpt-6-luna price, winsound during prompt, TTS voice separability.
