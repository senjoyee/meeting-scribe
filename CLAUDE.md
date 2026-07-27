# Meeting Scribe — Claude Code project brief

## What this project is
A lightweight Windows system-tray app that records meetings bot-free (WASAPI loopback + microphone), transcribes via Azure OpenAI (`whisper` deployment, batch `audio/transcriptions` endpoint), summarises via an Azure OpenAI chat deployment, and writes a summary-first Markdown note into an Obsidian vault.

**The full specification is `meeting-scribe-spec.md` in this folder. It is the source of truth. Read it completely before writing any code.**

## Ground rules
1. Follow the spec's milestone order (§9). Build **v0.1 first** — chunked capture of loopback + mic to WAV — and stop for a manual test with a real Teams call before proceeding. Loopback capture is the riskiest unknown; nothing else matters until it works.
2. Python 3.11+, single process, no services, no database. Keep dependencies minimal: `pyaudiowpatch`, `pydub`, `pystray`, `pyyaml`, `requests`/`openai` SDK, stdlib elsewhere.
3. All tunables live in `config.yaml` (see spec §6). Secrets come ONLY from environment variables (`AZURE_OPENAI_API_KEY`) or Entra ID — never in code, config, or logs.
4. Every pipeline stage must be resumable from `session.json` state (spec §5.2). Never delete raw audio before transcription has succeeded.
5. Long-call constraints are mandatory, not optional (spec §5.1a): downsample to 16 kHz mono at capture time, flat memory usage, keep-awake while recording, disk guards. Acceptance test: a simulated 8-hour session processed end-to-end.
6. Summariser must implement the hierarchical map-reduce path (spec §5.6) — do not ship a single-call-only summariser.
7. Write tests for the chunker, merger, and manifest/resume logic (these are pure functions — easy wins). Capture and tray code can be manually tested.
8. Ask before adding any dependency, cloud service, or feature not in the spec. Deviations from the spec get proposed, not silently implemented.

## Working style
- Keep a `PROGRESS.md` updated with milestone status and open decisions.
- Small commits per component; each milestone should leave the repo in a runnable state.
- Beginner-friendly code comments: explain *why*, not just *what*.

## First session task
1. Read `meeting-scribe-spec.md` in full.
2. Scaffold the repo (src layout, config loading, logging).
3. Implement v0.1: enumerate WASAPI loopback + mic devices, record both to 60-second chunks at 16 kHz mono under `%LOCALAPPDATA%\MeetingScribe\raw\<session_id>\`, write `session.json`, support `python -m scribe record` / Ctrl+C to stop cleanly.
4. Print clear instructions for the human to run a live Teams-call capture test.
