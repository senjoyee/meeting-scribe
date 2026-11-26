# Meeting Scribe — progress

Milestone status against `meeting-scribe-spec.md` §9. Last updated 2026-11-26.

| Milestone | Status |
|-----------|--------|
| v0.1 — CLI proof of capture | **Done — verified on a real Teams call** |
| v0.2 — Pipeline (chunker → transcribe → merge → Markdown) | **Done — run end to end against the real call** |
| v0.3 — Summaries + note template | **Done — note written into the vault** |
| v0.4 — Tray app | **Done — tray runs, hotkey registers, orphans detected** |
| v1.0 — Hardening + packaging | **Done** (pipx install; single-file exe deliberately skipped) |
| v1.1 — Autostart, `scribe doctor`, private git remote | **Done** |
| Audit fixes (2026-11-25) | **Done, pushed to GitHub 2026-11-26** — 5 commits, see "Audit fixes" |
| Speaker naming, Phase 1a — Azure AI Speech replaces whisper | **Done — verified on the real call 2026-11-26** (see the last section) |
| Speaker naming, Phase 1b — diarization + `name-speakers` | Next. Design: `docs/speaker-naming-design.md` |

**Tests:** 417 passing. One test,
`test_pipeline.py::test_note_path_and_hash_saved_before_status_done`, failed
once in four full runs and passes on its own — **was a real bug, now fixed**
(see "Audit fixes": atomic writes now retry a transient Windows "access denied").

**Still open:** the 8-hour acceptance test (§8, CLAUDE.md ground rule 5) has
not been run. See "Open decisions" for the rest.

---

## v0.1 — what exists

```
config.yaml            all tunables (§6); no secrets, ever (NFR-2)
src/scribe/
  __main__.py          CLI: `record`, `devices`, `process` (stub)
  config.py            load + validate config.yaml
  logging_setup.py     console + rotating file log
  paths.py             %LOCALAPPDATA%\MeetingScribe layout
  devices.py           WASAPI loopback + default mic discovery
  audio_util.py        downmix, resample, silence padding (pure, tested)
  capture.py           per-stream recorder threads
  recorder.py          session orchestration, disk guard, keep-awake
  session.py           session.json manifest (atomic, thread-safe)
tests/                 34 tests: audio_util, session, config
```

Run it:

```bash
python -m scribe devices
```

```bash
python -m scribe record --title "Some meeting"
```

Ctrl+C to stop. Output lands in `%LOCALAPPDATA%\MeetingScribe\raw\<session_id>\`.

---

## Verified on this machine

Python 3.14.5, Jabra EVOLVE 20 SE headset.

- `pyaudiowpatch` 0.2.12.8 has a `cp314` wheel — no downgrade needed.
- Loopback + mic both enumerate and open.
- 12 s capture with a 440 Hz tone playing: 3 sys chunks + 3 mic chunks, all
  16 kHz mono, sys RMS ≈ 15000 (tone present), correct cadence.
- Late-start test (recording begun with speakers idle, audio started at t=6 s):
  sys stream waited for the device, opened, padded 3.5 s of silence, then
  captured at full level. No stuck threads, no stray temp files.
- **Mid-stream silence test** (tone playing, stopped at t=6 s, recording
  continued to t=18 s) — this is the common case on a real call, when nobody on
  the far end is talking. sys chunks kept advancing at the 4 s cadence through
  the silence (RMS 0 = pure padding), `padded_seconds` = 11.5 s ≈ the actual
  silent duration, and **`gaps` stayed empty**: an idle loopback stream still
  reports `is_active()`, so silence is correctly distinguished from device
  loss. Had this gone the other way, every quiet stretch would have triggered a
  spurious reopen storm.
- Full CLI run with a real Ctrl+C: clean stop, manifest closed, exit code 0.

**Not yet verified: a real Teams call.** That is the v0.1 gate — still open.

### Gate status as of 2026-07-27

Two exploratory runs on the laptop's built-in devices (`Speakers (Realtek(R)
Audio) [Loopback]` + `Microphone Array (Intel Smart Sound)`), confirmed by the
user to be poking rather than a real call:

- **mic capture proven on real speech** — RMS 232/170/394 across chunks, peaks
  near 5900.
- **loopback proven mechanically on Realtek** — one chunk at RMS 267, peak
  6954. Everything else was exactly zero, consistent with nothing playing.
- Silence padding, chunking, 16 kHz mono conversion, keep-awake, clean Ctrl+C
  stop and manifest integrity all behaved correctly.
- One session showed `status: recording` / `stopped: null`. This was **not** a
  crash: the recorder was simply still running, unnoticed, and kept capturing
  for a further ~8 minutes. The manifest was telling the truth.

  Worth carrying into v0.4: there is currently nothing that makes an active
  recording *visible*. The tray icon (FR-8) covers this once it exists, but
  until then a session left running is silent and invisible, and it holds the
  microphone open. A `scribe status` command that reports any live session
  would be a cheap stopgap.

### Gate passed — 2026-07-28

A real 32-minute Teams call, started mid-meeting: 33/33 chunks on both
streams, no gaps, no dropped buffers, clean Ctrl+C stop.

- **`sys`: audio present in all 33 chunks.** The other participants were
  captured continuously for the full call. This is the milestone question,
  and it's answered — bot-free loopback capture works against real Teams
  audio, not just a synthetic tone.
- `mic`: silent for the first ~9 chunks, then audio for the rest — matches
  the user listening first and speaking later.

v0.1 is done. Loopback capture — named in §9 as the riskiest unknown in the
whole spec — is now verified end to end.

---

## v0.2 — what exists

```
chunker.py       regroup capture chunks into API-safe segments (§5.3)
transcriber.py   Azure audio/transcriptions + retry + on-disk cache (§5.4)
merger.py        interleave both streams into one timeline (§5.5)
pipeline.py      orchestration, resume, cost logging
```

```bash
python -m scribe check-azure
```

```bash
python -m scribe process
```

`process` with no argument picks the newest unfinished, not-recording, not-locked session. It is **resumable**:
each segment's result is cached on disk beside the audio, so re-running after a
failure re-uploads only what did not succeed. It is NOT safe to run twice at once:
a per-session lock refuses the second job (see Audit fixes).

### Chunker verified against the real 32-minute call

10 segments, largest 14.6 MB (limit 20), ~7.7 minutes each. The 2-second
sys/mic start offset was preserved end to end. `mic_seg_0001` — the opening 8
minutes where the user had not yet spoken — was correctly detected as silent at
peak RMS 8 and excluded, cutting billable audio from 64.3 to 56.4 minutes.

### End-to-end run on the real call — 2026-07-28

9/9 non-silent segments transcribed, 523 raw utterances merged into 173 lines
(68 `Me`, 105 `Others`, 4,189 words), timestamps monotonic across the full
09:40:09 → 10:12:09 span. 56.4 billable minutes. Wall-clock time ~2.5 minutes.

**126 speaker changes** across those 173 lines. That is the number that proves
the merger works: if it were concatenating the two streams rather than
interleaving them on absolute time, the count would be 2. This is the failure
mode that would have looked fine in the output while being silently wrong.

Domain vocabulary from `vocabulary_hint` came through (SAP ×3, Avantra ×1,
Basis ×3).

**Azure rate-limits this resource hard.** A dozen HTTP 429s across the run with
`parallel_uploads: 4`; exponential backoff with jitter recovered every one and
no segment was lost. It cost roughly a minute of wall clock. If that becomes
annoying, drop `parallel_uploads` to 2 — throughput is quota-bound here, not
concurrency-bound.

---

## v0.3 — what exists

```
summariser.py    single-call + hierarchical map-reduce (§5.6)
note_writer.py   §7 template, filename sanitisation, atomic vault write (§5.7)
```

`scribe process` now goes all the way to a note in the vault:

```
chunk -> transcribe -> merge -> summarise -> note -> audio retention
```

Vault: `C:\GenAI\meeting-notes\Meetings` (verified as a real Obsidian vault,
writable, outside the git repo).

### Verified on the real call — 2026-07-28

**Single-call path.** 5,978 transcript tokens against a 60,000 budget, so one
call. 8,833 tokens total. Produced all five §7 sections: 37 key points, 7
decisions, 21 action items as `- [ ]` checkboxes, 9 open questions.
Dataview-friendly frontmatter intact. No transcript appendix
(`include_transcript: false`).

**Resume worked.** The run reported `9/9 segment(s) already transcribed` and
re-uploaded nothing, going straight from cache to summarisation.

**Map-reduce path forced and verified live** by dropping the budget to 1,000
tokens and blocks to 10 minutes: 4 blocks split on time ranges
(09:40-09:50, 09:50-10:00, 10:00-10:10, 10:10-10:12), each summarised and
cached to `summaries/block_NNN.md`, then reduced into a complete note with all
five sections and 24 action items. Ground rule 6 satisfied by demonstration,
not just by unit tests with a stubbed client.

**Map-reduce costs roughly double.** The same content came to 8,833 tokens
via one call versus 16,901 via 4 blocks plus a reduce. That is the price of
not stuffing the context window, and it is why
`summary_context_budget_tokens` matters: set it too low and every meeting pays
the hierarchical premium for no quality gain.

### `keep_audio` is currently `true`

Spec §11.3 recommends `false` as the shipped default, and that is the right end
state given §12. It is `true` for now so a processing bug cannot destroy the
only copy of a real recording. **This is a decision to revisit**: raw audio is
client-confidential and currently accumulating in
`%LOCALAPPDATA%\MeetingScribe\raw`.

---

---

## v0.4 — what exists

```
tray.py      pystray icon, state colours, menu, toasts (FR-1, FR-8, FR-9)
hotkey.py    global hotkey via ctypes RegisterHotKey (FR-1)
orphans.py   unfinished-session detection (§8)
```

```bash
python -m scribe tray
```

```bash
python -m scribe status
```

Icon states (FR-8): grey circle idle, **red square recording**, amber circle
processing, purple circle error. Shape changes as well as colour, so the state
survives a busy tray background and colour-blindness.

Menu: Start/Stop, Process last recording, Open notes folder, Open recordings
folder, Open log, Quit. Quitting mid-recording stops and processes rather than
dropping the audio.

### Recording and processing run independently

Stopping in the tray processes **automatically** — stop, transcribe,
summarise, write the note, toast the filename. The CLI keeps them separate
(`record` then `process`) because FR-12 defines them as separate commands.

The first cut of the tray refused to start a recording while one was
processing. That was wrong: processing a 32-minute call takes ~2.5 minutes,
and back-to-back meetings are the normal case — you would have lost the start
of the next one. The two touch different session folders and different
resources, so there was never a reason to serialise them.

State is now derived from two independent facts rather than one enum:
recording outranks processing for the icon (it is the state you must not
miss), and the tooltip still shows jobs in flight, e.g.
`Meeting Scribe - RECORDING (1 processing)`. Several recordings can be
processing at once.

Quitting with jobs in flight logs a warning rather than pretending they
finished — the audio and any cached transcriptions survive, so the work
resumes via "Process last recording".

### The hotkey uses `ctypes`, not a package

`RegisterHotKey` through `ctypes` rather than the `keyboard` package: no extra
dependency, and no administrator rights (low-level keyboard hooks often need
them). The constraint is that `RegisterHotKey` binds to the *calling* thread
and delivers `WM_HOTKEY` to that thread's queue, so registration and the
message loop share one dedicated thread. A bare key with no modifier is
rejected outright — binding `r` alone would fire every time you typed it.

### `RecordingSession` refactor

The recorder was Ctrl+C-only. The tray needs to stop from whichever thread
pystray happens to use, so all per-thread state — `KeepAwake` and PortAudio's
init/terminate — now lives on one dedicated supervisor thread that runs for
the whole recording. Entering and leaving those on different threads is
exactly what segfaulted during v0.1. `record()` (the CLI) is now a thin
wrapper. Verified by a programmatic start/stop with a tone: 3 chunks per
stream, `sys` RMS 9536, status finalised to `recorded`, keep-awake released.

### `scribe status` and the invisible-recording problem

Yesterday a recording ran unnoticed for eight minutes because nothing surfaced
active sessions. `orphans.py` distinguishes **abandoned** from **still
running** by how recently a chunk was written (`STALE_AFTER`, 5 minutes) —
capture writes every 60 s, so a few minutes of silence on disk is
unambiguous. The tray warns on launch if a recording still appears live, and
`scribe status` answers the question from a terminal.

### A second implementation shares the same audio folder

`C:\GenAI\meeting-scribe-02` is a parallel implementation of this project. It
records into the **same** `%LOCALAPPDATA%\MeetingScribe\raw` folder with an
incompatible manifest schema (`chunk_files`/`devices`/`pipeline` rather than
`streams`), e.g. session `2026-07-27T204856`.

`process` now detects a foreign manifest and says so plainly instead of
failing later with a confusing "no audio chunks found". Orphan detection is
unaffected — that session is `status: done`, so it is skipped anyway. **But
the two tools should not record at the same time**: they would compete for the
audio devices and interleave sessions in one folder. Worth pointing one of
them at a different `raw` root if both are going to stay.

---

## v1.1 — autostart and portability

Two gaps found in real use: the tray did not come back after a Windows
restart, and there was no clean story for moving to another laptop.

### Autostart

```bash
scribe autostart --enable
```

A shortcut in `%APPDATA%\...\Startup`, not an `HKCU\...\Run` registry entry.
Both are user-level and need no admin rights, but the shortcut is an ordinary
file — visible in Explorer, removable by deleting it. Reversibility beats
elegance for something that runs at every login.

**The subtlety that made this more than a one-liner:** `scribe.exe` is a
console script, so autostarting it would leave a black console window open all
day. `[project.gui-scripts]` builds `scribe-tray.exe` against `pythonw.exe`
instead — no console. But under `pythonw`, **`sys.stderr` is `None`**, so
`logging.StreamHandler` would crash on its first emit and kill the tray
silently at login. `logging_setup` now attaches the console handler only when
there is a console; the rotating file handler always runs and is the real
record. Verified by launching `scribe-tray.exe` directly: ran under pythonw,
no console, hotkey registered, and the log file still written.

### `scribe doctor`

Setting this tool up touches five independent things (Python, dependencies,
config, a secret, audio devices) and each fails differently. Doctor checks all
of them at once and every failure carries the command to fix it — a test
enforces that contract. It also catches the specific mistake made on this
machine: an endpoint URL pasted where the API key belongs. The key's value is
never printed, only its length and which variable it came from.

### Portability: private git remote

`github.com/senjoyee/meeting-scribe`, **private**.

Chosen over a PyInstaller single-file exe after weighing both. The exe would
have been the harder path for a managed work laptop: an unsigned bundle that
records audio and makes network calls is close to the heuristic profile
antivirus flags, `--onefile` re-extracts to temp on every launch (bad for
something starting at login), `pyaudiowpatch`'s native PortAudio DLL and
`pystray`'s runtime backend selection are both classic bundling failure
points, and `scribe init-config` would need `sys._MEIPASS` handling. It stays
the right answer only if a future machine cannot have Python at all.

History was audited before publishing: no `.env`, no credentials, no
transcripts, no audio ever committed, and the remote was checked after the
push to confirm `.env` is absent. `config.yaml` does carry the real Azure
endpoint and local paths — harmless without the key, but identifying, which is
why the repo is private rather than public.

---

## v1.0 — hardening

| Item (§9) | Status |
|-----------|--------|
| Device-change resilience (NFR-4) | Done |
| Config validation | Done |
| Cost logging (NFR-5) | Done |
| Retry queue (FR-11) | Done via resume + orphans |
| Packaging | pipx path done; single-exe not attempted |

### Device-change resilience now actually works

Previously deferred and honestly documented as such: recovery reused the same
PortAudio instance, which caches its device list at `Pa_Initialize`, so a
headset swap could never surface a newly-default device.

`AudioContext.rebuild()` now closes every open stream, terminates PortAudio
and re-initialises. Closing first is mandatory — terminating underneath a live
stream is the v0.1 segfault, and the stubbed test asserts on exactly that. A
generation counter means one unplug rebuilds once, not once per capture
thread.

**Real hardware caught what stubs could not:** `is_active()` *raises*
`OSError("Stream not open")` on a stream closed underneath us, rather than
returning `False`. That exception escaped and killed both capture threads. A
dead handle is now treated as device loss. Verified by forcing a rebuild
mid-recording: both streams recovered in 0.0 s, gaps recorded, tone still at
RMS ~9536 either side.

### Two bugs found by writing the tests, not by running the code

1. **`x or default` treats 0 as absent.** `parallel_uploads: 0` was silently
   rewritten to 4 rather than rejected. Numeric config now defaults only on
   absent-or-null. Silently ignoring what someone wrote in a config file is
   worse than refusing to start.
2. **A `%` in an argparse help string broke every command.** `%LOCALAPPDATA%`
   in `init-config`'s help raised "badly formed help string" when the parser
   was constructed — so `scribe --help`, `scribe devices`, everything. **197
   tests passed while the entire CLI was dead**, because nothing called
   `build_parser()`. `tests/test_cli.py` now covers parser construction and
   every subcommand's help.

### Cost logging records units, not currency

`costs.csv` under `%LOCALAPPDATA%\MeetingScribe`, one row per meeting, plus
`scribe costs` for totals. It records audio minutes and token counts rather
than pounds: rates vary by resource and region and change over time, so a
currency figure baked into the code would be wrong within months.

### Packaging

`pipx install .` works. The blocker was config discovery — `config.yaml` was
found via `__file__.parents[2]`, which points somewhere meaningless once the
package sits in site-packages. Config and `.env` are now searched for in
several locations, user copy first, and `scribe init-config` seeds one.

**Single-file exe was not attempted.** PyInstaller would need a new
dependency, and bundling PortAudio's native DLL plus Pillow is its own
project. `pipx` gives a working `scribe` command on PATH, which was the point.

---

### Why the audio deployment stays on `whisper`

`gpt-4o-mini-transcribe` is deployed on this resource and was considered as a
way to dodge the 429s. Tested against the live endpoint on 2026-07-28:

```
whisper                 -> 200, 8 timestamped segments in a 68-second clip
gpt-4o-mini-transcribe  -> 400 "response_format 'verbose_json' is not
                           compatible with model 'gpt-4o-mini-transcribe'"
```

It supports only `json` and `text`, so it returns no segment timestamps. The
merger builds the entire Me/Others timeline from those, and §5.4's fallback
would degrade to whole-segment granularity: 173 alternating lines would become
~9 seven-minute blocks. Unusable as a transcript and much worse input for the
summariser.

The 429s are also unrelated to model choice — rate limits attach to a
deployment's quota allocation. The fixes are raising the whisper deployment's
quota in the portal, or lowering `parallel_uploads`.

### Deployments actually available on this resource

Listed 2026-07-28: `whisper`, `gpt-4o-mini-transcribe`, `gpt-5.4`,
`gpt-5.4-mini`, `gpt-5.4-nano`, `gpt-5.6-luna`, `DeepSeek-V4-Flash`,
`text-embedding-3-large`, `text-embedding-3-small`.

The spec's example `chat_deployment: "gpt-4o"` does **not** exist here and
would have failed on the first summariser call. Now set to `gpt-5.4`.

**Superseded 2026-11-26:** `gpt-5.4` (and the rest of the 5.x list above) has
since been removed from the resource. Summaries failed with HTTP 404 from some
time after 2026-09-01 (the last successful cost row). Chat deployments listed
on 2026-11-26: `gpt-6-luna`, `gpt-6-sol`, `gpt-6-astra`, `gpt-6.1-sol`.
`chat_deployment` is now **`gpt-6-luna`**. It rejects a custom temperature;
the summariser's existing retry-with-default handles that.

### The silence floor was measured, not guessed

Per-10-second RMS across the real call:

| stream | noise floor | speech |
|--------|-------------|--------|
| `sys`  | 0–30 (idle padding) | 2400–5300 |
| `mic`  | 6–8 (Intel array self-noise) | 555–5030 |

Bimodal with a wide gap, so the floor sits at **50** — above the mic's own
noise, an order of magnitude below the quietest real speech.

A segment is skipped only when its **loudest second** falls below that floor,
never its average. Judging by average would silently discard a ten-minute
segment holding nine minutes of silence and one important sentence, and the
loss would surface only as an unexplained hole in the transcript.

---

## Deviations from the spec (all deliberate)

1. **`config.yaml` had a duplicate `capture:` key (§6).** In YAML the second
   mapping wins, so `chunk_seconds` and `sample_rate_out` would have been
   silently dropped. Merged into a single block. Pinned by a test.
2. **Downsampling happens at capture time.** §5.1 says "resample on the chunker
   step"; §5.1a says "downsample at capture time, not afterwards". §5.1a wins —
   it is what makes 8-hour recordings affordable on disk, and CLAUDE.md ground
   rule 5 makes the long-duration constraints mandatory.
3. **The manifest records per-chunk wall-clock start times and measured
   durations**, not just chunk counts (§5.2). The merger (§5.5) sorts by start
   time, and the two streams run off independent device clocks that drift over
   a long call; deriving offsets as `index × 60 s` would bake that drift in
   irrecoverably. Also added a `recording` status, which §8's orphan recovery
   needs in order to detect an in-progress session.
4. **The chunker uses `wave` + `audioop`, not `pydub` (§5.3).** The spec says
   pydub is sufficient, and it is — but pydub shells out to an ffmpeg binary
   for anything beyond plain WAV, and requiring an ffmpeg install on the
   machine buys nothing here: capture already writes 16 kHz mono PCM, which
   the stdlib handles directly. `pydub` was dropped from the dependencies as a
   result.
5. **New dependency: `requests`** for the Azure REST calls. Named as allowed in
   CLAUDE.md ground rule 2; declared in `pyproject.toml` so a fresh install
   works.
6. **New dependency: `audioop-lts`.** `audioop` was removed from the stdlib in
   Python 3.13 (PEP 594). The shim restores it, and `pydub` — already an
   approved dependency — cannot import without it on 3.13+. Constrained to
   `python_version >= "3.13"`.
7. **Transcription moved from Azure OpenAI `whisper` to Azure AI Speech fast
   transcription (approved 2026-11-26).** The spec names `whisper`, but Azure
   retires it on 2026-12-15. Same Azure resource and key, no new package. The
   old path is still selectable with `transcription.engine: "azure_openai"`
   until the retirement date. Design and rationale:
   `docs/speaker-naming-design.md`.

---

## Things the hardware taught us

These were not in the spec and are worth remembering, because each one cost a
crash or a silent failure:

1. **A WASAPI loopback `stream.read()` blocks forever while the output device
   is idle.** Measured: zero reads in five seconds with nothing playing. The
   capture engine therefore uses PortAudio **callback mode**, with the consumer
   draining a bounded queue on a timeout. A blocking reader wedges on every
   quiet stretch and cannot honour Ctrl+C.
2. **PortAudio's init/terminate are not thread-safe.** One `PyAudio()` per
   capture thread segfaults the interpreter. There is now a single shared,
   lock-guarded `AudioContext`, created and destroyed on the main thread.
3. **Terminating PortAudio while a thread is still inside it segfaults.** The
   orchestrator checks `is_alive()` after joining and deliberately leaks the
   context rather than crash on the way out.
4. **A loopback stream cannot even be opened while the endpoint is fully
   idle** — Windows returns `-9999 Unanticipated host error`. That is the
   normal state when you press Start before the call begins, so stream opening
   retries indefinitely and logs "waiting for audio".
5. **An idle loopback delivers no callbacks at all, not silence.** Chunks are
   padded with digital silence after 0.5 s of starvation, so byte position
   inside a chunk stays linear in elapsed time — which is exactly what the v0.2
   merger needs to place transcript segments. Padding is driven by *observed*
   starvation, never by comparing a device clock to the wall clock.
6. **Chunk index is not comparable across streams.** `sys_0003.wav` and
   `mic_0003.wav` do not cover the same wall-clock window — the sys stream may
   have started seconds later while waiting for an idle device, and either
   stream can drift. The v0.2 merger must join on the manifest's per-chunk
   `start` times, never by zipping the two sequences by index.
7. **A dropped buffer silently shortens the timeline.** If the consumer ever
   falls behind, `_callback` drops the incoming buffer to keep memory bounded,
   and nothing pads for it — so chunk byte position stops mapping linearly onto
   elapsed time, exactly as an unpadded silence would. `dropped_buffers` is
   reported per stream at the end of a session and has been zero in every test
   so far. v0.2 should not trust chunk offsets when it is non-zero.
8. **`os.replace` on Windows fails two different ways.** `WinError 5` when
   antivirus or the Search Indexer momentarily holds a handle (retried), and
   `WinError 2` when both capture threads used the same temp filename (unique
   names + a save lock). A manifest write must never take down a recording.

---

## Open decisions

Settled (from spec §11):

1. **Entra ID or API key?** (§11.2) API key (`auth: "api_key"`), read from
   `.env` / `AZURE_OPENAI_API_KEY`.
2. **Obsidian vault path.** (§11.4) `C:/GenAI/meeting-notes/Meetings`.
3. **`api_version`.** `2024-06-01` works against this resource (v0.2 and
   v0.3 ran on it). Not pinned to anything newer.

Still open:

4. **Split notes once transcripts get long?** (§11.4) Not decided.
   `include_transcript` is `false`, so notes stay short for now.
5. **`keep_audio` default.** Currently `true` (see the v0.3 section), against
   the §11.3 recommendation of `false`. Revisit now that partial runs keep
   their audio anyway.
6. **8-hour acceptance test (§8).** Not run yet. All prerequisites exist.
7. **Flaky pipeline test** — **fixed.** It was a real bug (see Audit fixes).

Done since first listed:

- **Device-change resilience (NFR-4)** — done in v1.0 (`AudioContext.rebuild()`).

---

## Audit fixes (2026-11-25)

**Atomic writes retry on "access denied".** All atomic writes (session.json,
transcript, note, transcription and summary caches) now go through
`fsutil.replace_with_retry`. On Windows, antivirus or the Search Indexer can
briefly hold a freshly written file, so the final rename fails with
`WinError 5`. The helper retries for up to about 1 second, then re-raises. Found
because `test_note_path_and_hash_saved_before_status_done` failed intermittently.
Tests: `tests/test_fsutil.py`.

**Partial transcription no longer looks like success.** Before, if some audio
segments failed to transcribe (but not all), `process_session` still wrote the
note, marked the session `done` and, with `keep_audio: false`, deleted the
audio, leaving a silent hole in the note and no way to retry. Now the pipeline
counts the non-silent segments with no result. If any are missing it still
writes the note, but with a `> [!warning] Incomplete: N of M ...` callout under
the title, sets status `partial`, keeps all audio and writes no cost row (the
retry logs it, so nothing is double counted). `partial` is in `orphans.UNFINISHED`,
so the tray and `scribe status` offer a retry. The note path is saved in
`session.json` (`note_path`); a retry replaces that file instead of creating a
"(2)" copy. `process_session` now returns a `ProcessResult` (note path, failed
and total segment counts, `.complete`); the tray toasts "incomplete" and
`scribe process` exits with code 2 in that case. Tests: `tests/test_pipeline.py`.

**One session, one job.** The same session could be processed by two jobs at
once (tray "Process last recording" while it was already running, a double
Stop, or `scribe process` picking a finished or still-recording folder), and
their temp files could collide. Now `process_session` takes a lock on
`<session>/processing.lock` (`msvcrt.locking`, new `src/scribe/proclock.py`;
Windows frees it if the program dies, so it cannot stick) plus an in-process set
for threads. A second job gets `PipelineError("... already being processed")`.
`find_orphans` leaves locked sessions out (`scribe status` shows them as
"processing now"). The tray tracks in-flight folders and ignores a Stop/Start
press while a stop is in progress (`_stopping`). `find_latest_session` returns
the newest unfinished, stale, unlocked session, or None; `scribe process` then
says so and exits 1, and refuses an explicit folder that still looks like it is
recording. Atomic temp files now include pid and thread id everywhere. Tests:
`tests/test_concurrency.py`.

**The tray notices when a recording dies on its own.** The tray only redrew
its icon on clicks and job events, but the recorder can stop by itself (disk
nearly full, both audio devices gone). The icon then stayed red, nothing was
processed, and the next Stop press started a NEW recording. Now a watchdog
thread in `TrayApp` runs `_watchdog_tick()` every 3 seconds
(`WATCHDOG_INTERVAL_S`; stopped on Quit). If the recording ended by itself it
takes ownership under the lock by setting `_stopping` (the same flag a user
Stop uses, so a simultaneous Stop is ignored), clears `recording`, toasts why
and processes the folder. A Stop/Start press in the gap before the next tick
collects the dead session first instead of overwriting it. If only one stream
dies (e.g. system audio) it toasts one warning per stream per recording and
keeps recording. `RecordingSession` gained `STOP_*` reason constants (also
logged), `has_started`, and `dead_streams()`; a crashed supervisor now reports
`stop_reason` "internal error". The CLI `scribe record` is unchanged. Tests:
`tests/test_tray_watchdog.py`.

**Caches are keyed by content, not by position.** Segment files are rebuilt
and renamed every run, so `sys_seg_0002.json` could belong to different audio
after changing `segment_max_minutes` or when a session gained chunks (some
audio never transcribed, some duplicated, silently). Now each cached
transcription stores `_source` (ordered raw chunk files, segment start time,
duration, audio deployment, language, vocabulary hint) and `_fingerprint`
(sha256 of that). A mismatch logs "cache stale ... re-transcribing" and
uploads again. `has_valid_cache(seg, az)` replaces `cache_path(...).exists()`
in the pipeline's failed-segment count. Old cache files with no `_source` are
trusted once and stamped, so past meetings are not re-billed (they could
already be stale; we cannot know). Block summaries get a first-line
`<!-- scribe-cache: <sha256> -->` header covering block number, time range,
text, map prompt, chat deployment and temperature; mismatches and headerless
legacy blocks are re-summarised (cheap, and they demonstrably mixed ranges),
and block files past the current count are deleted. Tests:
`tests/test_cache_fingerprint.py`, plus additions to `test_pipeline.py` and
`test_summariser.py`.

**Review follow-ups.** Audio retention (delete or archive) now runs in
`process_session` after the session lock is released; before, archiving moved a
folder that still held the open `processing.lock` and failed with WinError 32
after the note and cost row were already done. The lock file is removed before
the move. Notes now record `note_sha256` in `session.json`; a retry only
overwrites the earlier note if it is still inside the output folder and
unchanged, otherwise it writes a new "(2)" note and logs why, so Obsidian edits
are safe. `note_path` and the hash are saved right after the note is written.
Quitting the tray now takes the same `_stopping` ownership as Stop, collects a
recording that ended by itself, and does nothing extra if a stop is in flight.

---

## Speaker naming, Phase 1a — Azure AI Speech (2026-11-26)

**Why now:** Azure retires the `whisper` deployment on **2026-12-15**. Phase 1a
swaps the transcription engine; speaker labels come in Phase 1b. Full design,
alternatives rejected and prices: `docs/speaker-naming-design.md`.

```
windows.py             cut each stream into long upload windows (up to 120 min)
speech_transcriber.py  fast transcription upload, retries, fingerprinted cache
                       in segments_speech/, check_connectivity
merger.py              utterances_from_speech (+ optional raw_speaker)
pipeline.py            engine switch, writes utterances.json, records
                       manifest["transcription"]
```

```bash
python -m scribe check-speech
```

`scribe doctor --azure` probes Speech when the engine is `azure_speech`.

### Verified on the real 32-minute call — 2026-11-26

Run on a **copy** of session `2026-07-28T094007` (so the original transcript
and the vault were untouched). One window per stream, both transcribed in ~25
seconds total (whisper took ~2.5 minutes with 429s).

| | whisper (2026-07-28) | Speech (2026-11-26) |
|---|---|---|
| Transcript lines | 173 | 213 |
| Speaker changes | 126 | 130 |
| Words | 4,209 | 4,361 |
| Timestamps monotonic | yes | yes |
| Billable minutes | 56.4 | 64.3 |

Spot-checked wording at the same minute: near-identical. Billable minutes are
higher because a whole window is uploaded, silence included (the whisper path
skipped the silent opening mic segment). At UK South retail that is about
£0.29 for this call (£0.08 at the promo rate).

The silent 1-second `check-speech` probe returns HTTP 200, so the connectivity
check needs no loosening. Resume works: the second run reported "2/2 window(s)
already transcribed" and uploaded nothing.

Summary then ran on `gpt-6-luna` (see "Deployments actually available"): one
call, 9,500 tokens, all five §7 sections present.

## Speaker naming, Phase 1b — speaker labels on `sys` (done)

Plan approved 2026-11-26 with these choices: unnamed speaker clips kept up to
14 days then swept; in `name-speakers` Enter replays a clip and `-` skips;
saving counts as named (clips deleted); a read-only `speakers:` frontmatter
line; rename-summary tokens are logged, not written to `costs.csv`.

### Step 1 — probe tool

`python -m scribe check-speech --diarization WAV [--save PATH]` makes ONE paid
upload with diarization forced on and prints a summary of the speaker labels.
The mic cache fingerprint now always records `diarization: false`, so switching
diarization on never re-uploads (or re-bills) the mic stream.

### Step 1b — live shape check, 2026-11-26 (passed)

Synthetic audio only: 83 s, 12 alternating lines from two built-in Windows
voices (Microsoft David, en-US male; Microsoft Hazel, en-GB female), 16 kHz
mono, locale en-GB. Cost about £0.01.

- HTTP 200. 23 phrases, **every one** has an integer `speaker`.
- **Speaker IDs were 1 and 2, not 0-based** as the docs suggest. Code must not
  assume either: keep `is None` checks and number S1..SN by first heard.
- All 23 phrases were attributed to the right voice (lines split at sentence
  ends; no wrong labels).
- Phrase keys: `confidence, durationMilliseconds, locale, offsetMilliseconds,
  speaker, text` (`words` stripped). `combinedPhrases` has `text` only.
- Saved as `tests/fixtures/speech_diarized_tts.json` (synthetic, safe to
  commit).

Caveat: TTS voices are far easier to tell apart than real people on a Teams
call. Real accuracy is checked in Step 10.

- Step 9: `diarization.enabled: true` is now the shipped default in config.yaml.
- Step 10 (live test, 2026-11-26, scratch copy of the 32-min meeting of 2026-07-28): 2 uploads, 64.3 billable minutes, 5 remote speakers found (none folded into Others), 8-second clips cut, note shows the info callout and `speakers:` frontmatter. `name-speakers` saved 2 names, deleted the clips, and rebuilt the transcript and note with the names.
- Found in the live test: a byte-order mark from piped PowerShell input got into a name; `clean_name` now strips invisible characters.
- Open: check Azure Cost Management to see whether diarization is billed as an add-on.

## Speaker naming, Phase 2 — naming window from the tray (built, waiting for manual test)

- Tray item "Name speakers (last meeting)..." starts `python -m scribe --config <loaded config> name-speakers --window` as its own pythonw process (a window crash cannot take the tray or a recording down). With no folder, `--window` opens the newest meeting waiting for names and says how many more wait.
- Window (`src/scribe/naming_window.py`): one row per remote speaker with Play, name box and error line; Save runs on a worker thread (tkinter is single-threaded) with a progress bar; Open note / Try again afterwards; closing is blocked while the note is rebuilding; it holds the meeting lock while open.
- CLI and window share the same UI-free code in `naming.py` (`speaker_rows`, `check_nameable`, `validate_name`, `save_names` returning `SaveOutcome`; `save_names` stops playback before deleting clips).
- A meeting stays on the waiting list until its note really contains the saved names (`needs_rebuild`), so a failed or killed rebuild can be finished later.
- "Note ready" toast adds "N speakers to name"; the note's info line now points to the tray item first.
- Typed answers are cleaned of invisible characters (byte-order mark) before the "-" and "n" checks.
- Decisions (user, 2026-11-26): newest meeting first; hint in the same toast; close blocked during rebuild; lock held while open; clearing a saved name removes it; item always clickable.
- Commits 08a22ef, 1429e86, 35800b1, f85886d, f6de60b, 593b99f. 624 tests pass.
- Not yet checked by hand: window opens in front, sharp text on a scaled screen, Play buttons, the tray item (needs a tray restart).
