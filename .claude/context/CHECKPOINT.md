# Session checkpoint
_Updated: 2026-11-26T17:00 — meeting-scribe, branch `master` (origin at 6551727; local is 8 commits ahead, NOT pushed; untracked `.claude/`)_

## Objective
1. Done: audit fixes, flaky-test fix, Phase 1a (whisper → Azure AI Speech), all pushed.
2. Live: **Phase 1b** — diarization on `sys` (Speaker 1..N labels) + `name-speakers` command, per approved design `C:\GenAI\meeting-scribe\docs\speaker-naming-design.md` and plan `C:\GenAI\meeting-scribe\.claude\context\phase1b-plan.md`. Whisper retires **2026-12-15** (Phase 1a already removes the dependency).

## Current state
- **Phase 1b APPROVED 2026-11-26** ("good with your choices, go for it") with all 5 recommended choices, recorded at top of phase1b-plan.md: (1) unnamed clips kept 14 days then swept; (2) Enter replays clip, `-` skips; (3) Save counts as named → clips deleted; (4) read-only `speakers:` frontmatter; (5) rename tokens logged only, not costs.csv.
- User said "Commit and continue" → working step by step: tier-sonnet implements, main session verifies (pytest + diff skim) and commits each step locally. Not pushed.
- Committed (local only):
  - e171cca step 1+1b — `check-speech --diarization WAV [--save PATH]` probe; mic fingerprint always `diarization: False`. Live probe on synthetic TTS PASSED (23/23 phrases right, IDs 1 and 2, ~£0.01); fixture `tests/fixtures/speech_diarized_tts.json`; PROGRESS.md has a "Phase 1b (in progress)" section.
  - 2a3b633 step 2 — Utterance gains stream/window/offset_ms/speaker_key; utterances.json saves them; raw_speaker sys only.
  - faeb55e step 3 — `src/scribe/speakers.py` (pure): SpeakerInfo/SpeakerMap, make_key (`w{window}:{raw}`), assign_labels, label_utterances, apply_names, map_fp, names_fp, clean_name, parse_set, callout_text; STATUS_OK/FAILED/OFF.
  - be130de step 4 — `src/scribe/clips.py`: pick_clip, clip_path, write_clip, delete_clips, sweep_old_clips(raw_root, days=14, now=epoch) using proclock.is_locked.
  - 42c5bf7 step 5 — SYSTEM_PROMPT explains Me/names/Speaker N/Others + owner rule; REDUCE_SYSTEM_PROMPT keeps labels/owners as written; `build_note(..., info=None, speakers=None)`.
  - 9d87129 step 6a — pipeline labels: `_drop_stale_names`, `_record_speakers`, `_summarise_and_write_note(session_dir, cfg, manifest, utterances, smap, names)`; manifest fields diarization_status, speaker_map (full to_dict), speakers {label: talk_s, first_heard, quote, sample}, folded_speakers, speaker_map_fp, transcribed_segments {failed,total}, billable_minutes, note_speaker_names_fp (whisper path writes only the last three). Diarization-off/whisper output unchanged.
  - 5e0344f step 6b — `_make_speaker_clips` cuts speakers/S<n>.wav (sample = relative "speakers/S1.wav"); stale clips deleted when map changes / off / failed; `sweep_old_clips(session_dir.parent)` before lock in process_session; retention leaves speakers/ alone.
  - 23eb4e6 step 7 — `load_utterances`, `RebuildResult(note_path, replaced_in_place)`, `rebuild_note_locked(session_dir, cfg, manifest)`, `rebuild_note` (takes lock). No status change, no costs row, no Speech/audio.
- 526 tests pass after step 7.
- **Step 8 built and verified (572 tests, `name-speakers --help` OK) but NOT committed**: agent was sent one follow-up — stop winsound async playback (injectable `stop`) before `delete_clips` and on Ctrl+C / "n" exits, so Windows doesn't refuse to delete a playing clip. Waiting for that report. Agent notes: naming.py imports private `pipeline._set_status` (could be made public later); save writes manifest first then deletes clips. Files: NEW src/scribe/naming.py (`find_unnamed_sessions`, `run(session_dir, cfg, set_items, play, ask, out, player)`), tests/test_naming.py, __main__.py (`name-speakers [folder] [--set K=V] [--no-play]`, `status` lists "Waiting for speaker names:"), test_cli.py, plus small pipeline.py fix: `_make_speaker_clips` skips when `speakers_named_at` set even with empty names; `_drop_stale_names` clears `speakers_named_at` on fp change even with no names (because Save-with-all-kept leaves names empty).
- Remaining after 8: 9 switch on (config.yaml diarization.enabled true + comment, test_config_validation.py expect True, PROGRESS.md Phase 1b section), 10 live E2E (needs user OK, ~£0.30-0.45).
- Phase 1a verified live 2026-11-26 on a scratch copy of `2026-07-28T094007` (copy since deleted; original intact, 66 wavs).
- Tray restarted 14:03 on Phase 1a code (editable install, reads repo `config.yaml`). First real meeting through new code not yet happened.
- Later phases: 2 tkinter tray window; 3 overlap linking + 8-hour test; 4 voice memory (separate approval, biometric/GDPR).

## Decisions
- **Azure AI Speech fast transcription for both streams, diarization only on `sys`** — replaces whisper, <5 h/<500 MB per request so a 1-hour call is one upload (consistent speaker IDs), `phraseList` keeps vocabulary hint, no new packages. API: `POST {endpoint}/speechtotext/transcriptions:transcribe?api-version=2025-10-15`, header `Ocp-Apim-Subscription-Key`, multipart `audio` + `definition`.
- **Rejected** gpt-4o-transcribe-diarize (retires 2027-04-15, no vocab, 25 MB) — emergency fallback only; pyannote; gpt-transcribe; gpt-4o-mini-transcribe (no timestamps).
- **Windows up to 120 min, overlap 0 in MVP** — split speakers across windows is a safe mistake; Phase 3 adds linking.
- **Names stored in session.json** (edited-note protection). Rename regenerates the summary. `speakers:` frontmatter is output only.
- **Speaker key = (window, raw Azure number)** — Azure numbers only consistent within one upload.
- **map_fp covers only label→keys** (not talk_s/quote) — so names go stale only when the map really changes; folded keys excluded.
- **Prompt change invalidates block-summary caches** (`_block_fingerprint` hashes MAP_SYSTEM_PROMPT) — accepted; reduce output is not cached.
- **chat_deployment gpt-6-luna** — user's pick 2026-11-26.
- **Live tests run on a scratch COPY + scratch config** (`--config`, output.folder in scratchpad).
- **Cost (UK South retail GBP):** Fast Transcription £0.2707/h, promo £0.0752/h, diarization add-on (if charged) £0.2256/h.
- User design answers: AIServices resource (same key), locale en-GB, clips deleted once speakers named, extra summary on rename OK.

## Files touched
- Phase 1a files committed in 6551727.
- Phase 1b so far: `src/scribe/speech_transcriber.py`, `src/scribe/__main__.py`, `src/scribe/merger.py`, `src/scribe/pipeline.py` (write_utterances; 6a in progress), `src/scribe/speakers.py` (new), `src/scribe/clips.py` (new), `src/scribe/summariser.py`, `src/scribe/note_writer.py`, tests (test_speech_transcriber, test_cli, test_merger_speech, test_pipeline_speech, test_speakers, test_clips, test_note_writer, test_summariser), `tests/fixtures/speech_diarized_tts.json`, `PROGRESS.md`.
- `C:\GenAI\meeting-scribe\.claude\context\phase1b-plan.md` — approved plan (untracked).
- Scratch: TTS generator `C:\Users\joyee.sen\AppData\Local\Temp\claude\5a480f1a12f14d39\b8207b73-2fce-4578-9e8a-0f1962811690\scratchpad\make_tts.ps1` (voices David + Hazel), WAV `tts_two_voices.wav` beside it.

## Working commands
- `python -m pytest -q` (526 passing after step 7, ~9 s)
- `python -m scribe check-speech` (silent WAV, harmless); `--diarization WAV --save PATH` = one paid upload
- Scratch-copy process: `python -m scribe --config "<scratch>\config.yaml" process "<scratch>\<session>"`
- `python -m scribe status` — live/unprocessed recordings (check before restarting tray)
- Restart tray: stop `scribe-tray.exe` + `pythonw.exe`, then `Start-Process "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\Scripts\scribe-tray.exe"`; hotkey Ctrl+Alt+R
- Push: `git push origin master` (only when user asks)

## Errors and resolutions
- `Chat deployment 'gpt-5.4' not found (404)` → set `chat_deployment: "gpt-6-luna"` (6551727).
- `Deployment rejected temperature; retrying with default` → expected with gpt-6-luna, handled.
- `PermissionError [WinError 32]` on `processing.lock` during archive → retention after lock release (38a121f).
- `PermissionError: [WinError 5] Access is denied: '...session.<pid>.<tid>.tmp' -> '...session.json'` → `fsutil.replace_with_retry` (3201fe5).

## Constraints and gotchas
- Never run process/check-speech --diarization/doctor --azure against Azure or real data without asking; real client-confidential data in `%LOCALAPPDATA%\MeetingScribe`.
- Processing a real session in place overwrites its `transcript.md` and writes into the vault → scratch copy for tests.
- API key in `.env` (AZURE_API_KEY / AZURE_OPENAI_API_KEY); never print it. Azure resource `ai-joyeesen-5297`, Kind AIServices.
- `.claude/` untracked; never stage it. Stage files explicitly.
- `keep_audio: true`, `archive_folder: ""`, `diarization.enabled: false` in config.yaml (step 9 flips it).
- Speech diarization IDs: docs say from 0, live probe gave **1 and 2** → never assume a base; always `is None`.
- Window index is per-stream 1-based; WAV = `segments_speech/<stream>_win_<NNNN>.wav`; may be missing when keep_audio false.
- Nothing reads utterances.json or note frontmatter back (yet); edit protection hashes the whole written note.
- `session_lock` must not be taken twice in one flow.
- `config.py` `Config` silently drops unknown top-level sections.
- Mixed line endings per file — preserve.
- All code edits via tier-sonnet/haiku agents; designs via tier-opus (user CLAUDE.md). If tier-sonnet fails twice on a step → back to tier-opus.
- Remaining old audit items: timestamp drift, junk session blocking retries, 60 s device-recovery give-up, crashed session end time, chat probe in check-azure, whisper hallucination filter, non-JSON 200 handling, FR-13 title prompt, entra_id no-op, 8-hour test, retention/expiry then keep_audio false, docs drift, unused imports, is_locked probe race, give-up option for permanently partial sessions.

## Next action
Open question: Run the live end-to-end test on a copy of the 32-minute meeting (about £0.41)?
Step 8 committed as dfa9604 (575 tests). Decided to run Step 10 BEFORE Step 9: the running tray reads the repo config.yaml, so flipping `diarization.enabled: true` there would affect real meetings before the live test proves it; Step 10 uses a scratch config with diarization on. PowerShell 5.1 breaks `git commit -m @'...'@` when the message has double quotes → use `git commit -F <scratch file>`.
(Older notes below.)
When the Step 8 agent reports on the playback-stop follow-up: run `python -m pytest -q`, check stop is called before delete_clips, then commit Step 8 (stage src/scribe/naming.py, src/scribe/__main__.py, src/scribe/pipeline.py, tests/test_naming.py, tests/test_cli.py, tests/test_pipeline_diarization.py) as "Phase 1b step 8: name-speakers command". Then Step 9 via tier-haiku/sonnet (config.yaml `diarization.enabled: true`, test_config_validation expects True, PROGRESS.md Phase 1b section). Then ask user OK for Step 10 (FRESH copy of `%LOCALAPPDATA%\MeetingScribe\raw\2026-07-28T094007` to scratchpad + scratch config with output.folder in scratchpad; ~£0.41; run process then name-speakers; user checks Azure Cost Management for diarization billing). Also ask before pushing (local is ~9 commits ahead) and before restarting the tray on new code.

---
## Mechanical snapshot — 2026-11-26 16:29 UTC (auto compact)
_Auto-extracted from the transcript. Facts only, no rationale._

### Files touched
- `C:\GenAI\meeting-scribe\.claude\context\phase1b-plan.md`
- `C:\Users\joyee.sen\AppData\Local\Temp\claude\5a480f1a12f14d39\b8207b73-2fce-4578-9e8a-0f1962811690\scratchpad\make_tts.ps1`
- `C:\GenAI\meeting-scribe\PROGRESS.md`
- `C:\GenAI\meeting-scribe\.claude\context\CHECKPOINT.md`
- `C:\Users\joyee.sen\AppData\Local\Temp\claude\5a480f1a12f14d39\b8207b73-2fce-4578-9e8a-0f1962811690\scratchpad\msg_step8.txt`

---
## Mechanical snapshot — 2026-11-27 15:01 UTC (auto compact)
_Auto-extracted from the transcript. Facts only, no rationale._

### Files touched
- `C:\GenAI\meeting-scribe\.claude\context\phase1b-plan.md`
- `C:\Users\joyee.sen\AppData\Local\Temp\claude\5a480f1a12f14d39\b8207b73-2fce-4578-9e8a-0f1962811690\scratchpad\make_tts.ps1`
- `C:\GenAI\meeting-scribe\PROGRESS.md`
- `C:\GenAI\meeting-scribe\.claude\context\CHECKPOINT.md`
- `C:\Users\joyee.sen\AppData\Local\Temp\claude\5a480f1a12f14d39\b8207b73-2fce-4578-9e8a-0f1962811690\scratchpad\msg_step8.txt`
- `C:\GenAI\meeting-scribe\.claude\context\phase2-plan.md`

### Errors encountered
- `Exit code 255 warning: in the working copy of 'config.yaml', LF will be replaced by CRLF the next time Git touches it warning: in the working copy of 'tests/test_config_validation.py', LF will be replaced by CRLF the next time Git touches it db88cb0 Phase 1b step 9: speaker labels on by default dec1`
- `Exit code 255 ?? .claude/ 11 To https://github.com/senjoyee/meeting-scribe.git 6551727..db88cb0 master -> master ## master...origin/master`
