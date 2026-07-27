# Meeting Scribe — Specification v1.0

A lightweight, bot-free Windows meeting recorder with cloud transcription and AI summaries, built on Azure OpenAI.

---

## 1. Overview

### 1.1 Purpose
Record any meeting audible on the local machine (Teams, Zoom, browser calls) without joining the call as a participant or bot. Capture system audio and microphone locally, transcribe via Azure OpenAI, summarise via Azure OpenAI chat models, and write the results as Markdown into an Obsidian vault.

### 1.2 Why this design
- **No bot, no Teams API, no admin permissions.** Windows WASAPI loopback lets an application tap the audio stream going to the speakers. If you can hear the call, the app can record it.
- **Dual-stream capture gives free speaker separation.** Recording the microphone and the loopback as *separate* channels means every word is already labelled "Me" or "Others" before any AI is involved.
- **Azure OpenAI keeps data inside the enterprise boundary.** Audio and transcripts flow only to the user's own Azure tenant — no third-party SaaS.

### 1.3 Non-goals (explicitly out of scope)
- Real-time noise cancellation or a virtual microphone device (the hard half of Krisp — not needed).
- Joining meetings, reading calendars, or any Teams/Graph API integration.
- Live real-time transcription in v1 (batch-on-stop only; live is a future enhancement).
- Mobile or macOS support.

---

## 2. Architecture

```
┌────────────────────────── Windows machine ──────────────────────────┐
│                                                                     │
│  Tray app (pystray)                                                 │
│   ├─ Hotkey / menu: Start ▪ Stop ▪ Open output folder               │
│   │                                                                 │
│   ▼                                                                 │
│  Capture engine (pyaudiowpatch)                                     │
│   ├─ Stream A: WASAPI loopback (system audio = other participants)  │
│   ├─ Stream B: default microphone (= the user)                      │
│   └─ Writes rolling WAV chunks to  %LOCALAPPDATA%\MeetingScribe\raw │
│                                                                     │
│  Pipeline runner (on Stop)                                          │
│   ├─ 1. Chunker  — split/merge audio into API-safe segments         │
│   ├─ 2. Transcriber — Azure OpenAI audio model, per stream          │
│   ├─ 3. Merger — interleave Me/Others by timestamp                  │
│   ├─ 4. Summariser — Azure OpenAI chat model                        │
│   └─ 5. Writer — Markdown note into Obsidian vault folder           │
│                                                                     │
└─────────────────────────────────────────────────────────────────────┘
                     │  HTTPS (tenant-scoped)
                     ▼
        Azure OpenAI resource (user's enterprise subscription)
         ├─ Audio deployment:  whisper  OR  gpt-4o-transcribe
         └─ Chat deployment:   gpt-4o / gpt-4.1 (configurable)
```

Everything is a single Python process. No services, no database, no server component.

---

## 3. Functional requirements

| ID | Requirement | Priority |
|----|-------------|----------|
| FR-1 | Start/stop recording from a system-tray menu and a global hotkey (default `Ctrl+Alt+R`). | Must |
| FR-2 | Capture WASAPI loopback of the default output device and the default microphone as two separate streams. | Must |
| FR-3 | Write audio to disk incrementally (e.g. 60-second WAV chunks) so a crash mid-meeting loses at most one chunk. | Must |
| FR-4 | On stop, transcribe both streams via the configured Azure OpenAI audio deployment. | Must |
| FR-5 | Merge the two transcripts chronologically, labelling segments **Me:** and **Others:**. | Must |
| FR-6 | Generate a structured summary (overview, key points, decisions, action items, open questions) via the chat deployment. | Must |
| FR-7 | Write one Markdown file per meeting into a configurable output folder (the Obsidian vault), using the template in §7. | Must |
| FR-8 | Tray icon reflects state: idle / recording (red) / processing (spinner or amber). | Must |
| FR-9 | Show a Windows toast notification when the note is ready, with the file path. | Should |
| FR-10 | Retain raw audio until transcription succeeds; then delete or archive per config (`keep_audio: true/false`). | Must |
| FR-11 | If the network or API fails, queue the job and retry with exponential backoff; never lose audio. | Must |
| FR-12 | A `--cli` mode (`scribe record`, `scribe stop`, `scribe process <folder>`) for scripting and debugging. | Should |
| FR-13 | Optional meeting title prompt on stop (small dialog, skippable) used for the filename and note heading. | Could |

---

## 4. Non-functional requirements

- **NFR-1 Privacy.** Audio and transcripts leave the machine only to the user's own Azure OpenAI resource. No telemetry, no third-party endpoints.
- **NFR-2 Secrets.** API key read from environment variable `AZURE_OPENAI_API_KEY` (or Entra ID / `DefaultAzureCredential` if available — preferred). Never stored in config files or code.
- **NFR-3 Footprint.** Idle CPU near zero; recording overhead small enough to run alongside Teams on a work laptop. No GPU required (transcription is cloud-side).
- **NFR-4 Resilience.** Survives audio-device changes (headset unplugged mid-call) by reopening streams; logs a gap marker rather than crashing.
- **NFR-5 Cost transparency.** Log estimated transcription minutes per meeting so monthly spend is predictable (typical meeting hour ≈ pennies at Azure audio-model rates).
- **NFR-6 Single file of truth.** All configuration in one `config.yaml` next to the executable/script.

---

## 5. Technical design

### 5.1 Capture engine
- Library: `pyaudiowpatch` (PyAudio fork exposing WASAPI loopback devices).
- Open two input streams: the loopback device corresponding to the *current default output*, and the default microphone.
- Sample rate: use each device's native rate; resample to 16 kHz mono on the chunker step (transcription models neither need nor benefit from more).
- Write each stream to its own chunk sequence: `raw/<session_id>/sys_0001.wav`, `raw/<session_id>/mic_0001.wav`, 60 s per chunk.
- **Why chunks:** crash-safety (FR-3), plus they map neatly onto API upload segments later.
- Device-change handling: catch stream errors, re-enumerate devices, reopen, and append a `gap` marker with wall-clock time to the session manifest.

### 5.1a Long-duration requirements (design target: 8-hour continuous recording)
- **Downsample at capture time, not afterwards.** Convert each 60 s chunk to 16 kHz mono as it's written. At that rate audio costs ~115 MB/hour per stream (~230 MB/hour total) — an all-day workshop is ~1.8 GB, not the ~11 GB that raw 48 kHz stereo would consume.
- **Constant memory.** Never hold the full recording in RAM; every pipeline stage iterates chunk-by-chunk. Memory use must be flat whether the call is 20 minutes or 8 hours.
- **Keep the machine awake.** While recording, call `SetThreadExecutionState` (via `ctypes`) with `ES_SYSTEM_REQUIRED | ES_CONTINUOUS` so Windows doesn't sleep mid-call; release it on stop. Display may still turn off — only sleep is prevented.
- **Disk guard.** Check free space at start and every 10 minutes; warn via toast below 5 GB free, stop gracefully (closing the session cleanly, chunks intact) below 1 GB.
- **Periodic manifest flush.** Update `session.json` every chunk, so even a hard crash 6 hours in leaves a fully recoverable session.

### 5.2 Session manifest
A small `session.json` per recording:

```json
{
  "session_id": "2026-07-27T140502",
  "started": "2026-07-27T14:05:02+01:00",
  "stopped": "2026-07-27T15:01:44+01:00",
  "title": "Avantra LATAM rollout sync",
  "chunks": {"sys": 57, "mic": 57},
  "gaps": [],
  "status": "recorded | transcribing | summarising | done | failed"
}
```

The pipeline is resumable from any status — this is what makes FR-11 cheap to implement.

### 5.3 Chunker
- Concatenate raw chunks per stream, resample to 16 kHz mono, then split into API-safe segments **≤ 20 MB and ≤ 10 minutes**, cutting on the nearest silence (simple RMS threshold; `pydub` is sufficient).
- **Why:** Azure OpenAI audio endpoints enforce a 25 MB request limit; 10-minute segments with silence-aligned cuts avoid mid-word splits and keep retries small.
- Skip segments that are effectively silent (long stretches where the user was muted, or system audio idle) — saves cost and noise in the transcript.

### 5.4 Transcriber (Azure OpenAI)
- Endpoint: the resource's `audio/transcriptions` API; deployment name from config. **Confirmed deployment: `whisper`.** (Design remains compatible with the `gpt-4o-transcribe` family if that's ever added — keep it a config value, not a code assumption.)
- Request `verbose_json` / timestamped output where the deployment supports it, so segments carry start/end times for the merge step; fall back to per-segment offsets (segment start time + model timestamps) otherwise.
- Language hint from config (`language: en`) to improve accuracy; optional `prompt` field seeded with domain vocabulary (e.g. "SAP, Avantra, BTP, HANA, Basis, LangGraph") — this measurably reduces mis-transcription of jargon.
- Concurrency: transcribe segments in parallel (e.g. 4 workers) with retry/backoff on 429s.
- **Diarisation note:** Azure OpenAI audio models do not label speakers. The dual-stream design gives Me/Others for free, which covers most 1:1 and small-call needs. Finer speaker separation within "Others" is a future enhancement via Azure AI Speech batch transcription (see §10).

### 5.5 Merger
- Convert both transcripts into a common list of `(start, end, speaker, text)` tuples, `speaker ∈ {Me, Others}`.
- Sort by start time; merge adjacent same-speaker segments closer than 1.5 s; round timestamps to seconds.
- Output the interleaved transcript used in the note body.

### 5.6 Summariser
- **Short meetings (transcript fits comfortably in context):** one call to the chat deployment with the merged transcript.
- **Long meetings — hierarchical map-reduce (mandatory path, not an afterthought):**
  1. **Map:** split the transcript into ~30-minute blocks on natural boundaries. Summarise each block with the same section structure (summary, key points, decisions, action items, open questions), telling the model this is *part of a longer meeting* so it doesn't invent closure.
  2. **Reduce:** feed the block summaries (with their time ranges) into a final call that produces the meeting-level note. Instructions: deduplicate action items, prefer the *latest* state when something evolved ("decision at 14:20 superseded at 16:05"), and drop open questions that were answered in a later block.
  3. Block summaries are cached to disk, so a failed final call retries without re-summarising 8 hours of content.
- The threshold between the two paths is a config value (`summary_context_budget_tokens`), estimated at ~4 chars/token — deliberately conservative so quality never degrades from a stuffed context window.
- System prompt (verbatim starting point, tune later):

> You are producing meeting notes from a transcript. The transcript labels the note-taker as "Me" and everyone else as "Others". Be faithful to the transcript; never invent facts, names, or commitments. If something is unclear, list it under Open questions rather than guessing.
> Return Markdown with exactly these sections: **Summary** (3–6 sentences), **Key points** (bullets), **Decisions** (bullets; "None recorded" if empty), **Action items** (bullets as `- [ ] owner — action — due date if stated`), **Open questions** (bullets).
> For action-item owners, use names or teams mentioned in the conversation itself. If ownership was not stated, write "unassigned" — do not guess who a voice belongs to.

- Temperature low (0.2). Output goes verbatim into the note.

### 5.7 Writer
- Filename: `YYYY-MM-DD HHmm <title>.md` (title sanitised; falls back to "Meeting").
- Written atomically (write temp file, then rename) into `output_folder` from config — pointed at an Obsidian vault subfolder such as `Meetings/`.

---

## 6. Configuration (`config.yaml`)

```yaml
azure_openai:
  endpoint: "https://<resource>.openai.azure.com"
  api_version: "<pin the version you deploy against>"
  audio_deployment: "whisper"          # or gpt-4o-transcribe deployment name
  chat_deployment: "gpt-4o"
  auth: "api_key"                      # api_key | entra_id
capture:
  chunk_seconds: 60
  sample_rate_out: 16000
pipeline:
  segment_max_minutes: 10
  segment_max_mb: 20
  parallel_uploads: 4
  language: "en"
  vocabulary_hint: "SAP, Avantra, BTP, HANA, Basis, LangGraph, Zscaler"
  summary_context_budget_tokens: 60000 # above this, hierarchical map-reduce kicks in
  map_block_minutes: 30
capture:
  keep_awake: true                     # prevent system sleep while recording
  min_free_disk_gb_warn: 5
  min_free_disk_gb_stop: 1
output:
  folder: "C:/Users/<user>/Obsidian/Vault/Meetings"
  include_transcript: false            # summary-first; transcript is an optional appendix
  keep_audio: false
  archive_folder: ""                   # used if keep_audio: true
ui:
  hotkey: "ctrl+alt+r"
  toast_on_complete: true
```

Secrets are **not** in this file — see NFR-2.

---

## 7. Output note template

```markdown
---
type: meeting
date: {{date}}
start: {{start_time}}
end: {{end_time}}
duration_min: {{duration}}
source: meeting-scribe
tags: [meeting]
---

# {{title}}

## Summary
{{summary}}

## Key points
{{key_points}}

## Decisions
{{decisions}}

## Action items
{{action_items}}

## Open questions
{{open_questions}}

---

## Transcript  <!-- only included when output.include_transcript: true -->
**[14:05:12] Me:** ...
**[14:05:30] Others:** ...
```

Frontmatter is deliberately Dataview-friendly so meetings can be queried inside Obsidian.

**Summary-first principle:** the note's primary content is the summary, decisions, action items, and open questions. The full transcript is an optional appendix (`include_transcript`, default `false`). Speaker identity beyond Me/Others is deliberately not attempted — the summariser extracts owners and commitments from what was *said* ("Raj will update the NSG rules"), which is where ownership actually lives in meetings. Voice-based diarisation adds a service dependency and an error source for little gain against this goal (see §10 if it's ever needed).

---

## 8. Error handling & edge cases

| Case | Behaviour |
|------|-----------|
| Network/API failure during processing | Session stays in queue (`status` in manifest); retry with backoff; tray shows amber; audio retained regardless of `keep_audio`. |
| 429 rate limiting | Exponential backoff per segment; overall pipeline continues. |
| Headset unplugged / default device changed | Reopen streams against new defaults; record a gap marker; keep going. |
| Machine sleeps mid-meeting | On wake, close the session cleanly at the last chunk; note the gap. |
| Very long meeting (all-day, up to 8 h) | Works by construction: 16 kHz capture keeps disk to ~230 MB/h, chunked capture and segmented uploads bound every operation, hierarchical map-reduce (§5.6) bounds every model call, keep-awake prevents sleep, disk guard prevents a full drive. **v1 acceptance test: one simulated 8-hour recording processed end-to-end.** |
| User double-starts | Start is idempotent; second trigger is ignored with a toast. |
| Whisper hallucination on silence | Silent-segment skip in §5.3 is the primary mitigation; merger drops empty/repeated-token segments. |
| App crash mid-recording | On next launch, detect orphaned session (`status: recorded` absent) and offer to process the chunks already on disk. |

---

## 9. Milestones

1. **v0.1 — CLI proof of capture.** Record loopback + mic to chunked WAVs; manual stop; verify Teams audio lands correctly. *(The riskiest unknown — do first.)*
2. **v0.2 — Pipeline.** Chunker → Azure transcription → merge → Markdown transcript file. Still CLI.
3. **v0.3 — Summaries + template.** Chat-model summary, full note template, Obsidian output, `keep_audio` handling.
4. **v0.4 — Tray app.** pystray icon, hotkey, states, toast notifications, orphan recovery.
5. **v1.0 — Hardening.** Device-change resilience, retry queue, cost logging, config validation, packaging (`pyinstaller` single exe, or a `pipx` install).

Each milestone is independently testable; stop at any point and you still have a useful tool.

---

## 10. Future enhancements (parked, not forgotten)

- **Speaker diarisation within "Others"** via Azure AI Speech batch transcription (supports diarisation natively); merge its speaker labels with this pipeline's timestamps.
- **Live transcription** using the streaming/realtime audio APIs, with a small always-on-top caption window.
- **Agent integration:** a watcher that feeds new meeting notes into the personal knowledge/agent layer (action-item extraction into a task system, weekly rollups, cross-meeting search).
- **Meeting auto-detect:** start recording automatically when a Teams call window/audio session appears (Windows audio session API), with an explicit opt-in.
- **Redaction pass** before the summary step for client-sensitive strings.

---

## 11. Open questions for implementation

1. ~~Which audio deployment is available?~~ **Resolved: `whisper` is available — use the batch `audio/transcriptions` design as specified.** The tenant also has `gpt-realtime-whisper` (streaming, Realtime API, priced hourly); not used in v1, but it's the natural engine for the live-transcription enhancement in §10 if that's ever built.
2. Entra ID auth available for the resource, or API key only?
3. Should raw audio ever be kept by default given client confidentiality — recommend `keep_audio: false` as shipped default?
4. Exact Obsidian vault path and whether notes should be split (summary note + transcript attachment) once transcripts get long.

---

## 12. Compliance note

This tool records people. UK one-party rules generally permit recording for personal note-taking, but employer policy and client contracts may be stricter, and other participants see no recording indicator. Standard practice: announce note-taking at the start of calls, and treat transcripts as client-confidential artefacts (they inherit the sensitivity of the conversation).
