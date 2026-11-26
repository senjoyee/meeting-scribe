# Speaker naming + Azure AI Speech engine — approved design

Approved by the user on 2026-11-26. This is the brief that implementation agents
work from. Spec deviations listed at the bottom are approved.

## Why

1. **Azure retires `whisper` on 2026-12-15** (Microsoft Learn model retirement
   schedule, row `| whisper | 001 | GA | 2026-12-15 | — |`, no replacement).
   After that every meeting fails to transcribe. Phase 1a must ship before then.
2. The user wants remote voices told apart ("Speaker 1", "Speaker 2"…) and then
   named, so the transcript and summary say "Albert", "Barry" instead of "Others".

## Decision: Azure AI Speech "fast transcription"

- Used for **both** streams. Diarization (who-spoke-when) only on `sys`
  (loopback = remote people). `mic` stays "Me".
- Same Azure resource and key: the resource Kind is **AIServices** (checked by the
  user in the portal 2026-11-26). No new secret. No new Python packages.
- Locale: **`en-GB`**.
- Request: `POST {endpoint}/speechtotext/transcriptions:transcribe?api-version=2025-10-15`,
  header `Ocp-Apim-Subscription-Key: <key>`, multipart form with an `audio` file
  part and a `definition` JSON part, e.g.
  `{"locales":["en-GB"],"profanityFilterMode":"None","phraseList":{"phrases":[...]},
  "diarization":{"enabled":true,"maxSpeakers":8}}` (diarization only for `sys`).
  Field names come from the docs' curl example — verify with `check-speech`.
- Response: `phrases[]` with `offsetMilliseconds`, `durationMilliseconds`, `text`,
  and `speaker` (number) when diarization is on. Strip per-word `words` arrays
  before caching.
- Limits: under 5 hours and under 500 MB per request; 600 requests/min.
- Rejected: `gpt-4o-transcribe-diarize` (retires 2027-04-15, no vocabulary prompt,
  25 MB cap, Global Standard data handling) — emergency fallback only;
  pyannote (PyTorch, Hugging Face token); `gpt-transcribe` (reportedly no
  timestamps).

### Cost (Azure public price list, UK South, GBP, checked 2026-11-26)

| Meter | £ per audio hour |
|---|---|
| Fast Transcription Speech To Text | 0.2707 |
| Fast Transcription Promo (if it applies; ends around 2026-12-31) | 0.0752 |
| S1 Speech to Text Enhanced Feature Audio (diarization add-on, if charged) | 0.2256 |

A 1-hour meeting is about 2 audio hours (mic + sys) plus diarization on 1 hour:
roughly **£0.55–£0.80**, plus a few pence of chat tokens for the summary (and once
more on rename). Silent mic stretches are already skipped, which lowers it.
Whether diarization is charged as the add-on for fast transcription is not
confirmed.

## Cross-segment problem

Speech takes up to 5 h per request, so stop cutting audio into ~8-minute pieces
for this engine. Upload each stream in **windows of up to 120 minutes**
(`window_minutes`, ~230 MB at 16 kHz mono 16-bit). A 1–2 hour call = one window,
so speaker numbers are consistent for the whole call.

- MVP (meetings longer than one window): never merge speakers across windows;
  window 2's speakers get new numbers. A split is a safe mistake — the user gives
  both labels the same name.
- Phase 3: 3-minute overlap between windows, link speakers whose speech lines up
  in the overlap (≥3 s and ≥50% of the smaller speaker's talk there), keep each
  window's text only up to the middle of the overlap.

## Naming UX

- Before naming: labels "Speaker 1..N" (numbered by first appearance). Speakers
  with < `min_speaker_seconds` total speech are folded into "Others". Note gets an
  info callout: "N remote voices labelled Speaker 1–N. Run `scribe name-speakers`."
- MVP: `scribe name-speakers [folder] [--set S1=Albert ...]` in a terminal. For each
  speaker: talk time, first heard, first sentence, plays an ~8 s clip
  (`winsound`, async), Enter replays, typed name saved, blank keeps "Speaker N".
  Several IDs may map to one name.
- Names live in `session.json`, not in note frontmatter (editing the note would trip
  the edited-note protection).
- Rename **regenerates the summary** (user approved the extra cost; text
  substitution breaks because the model paraphrases labels).
- Edited-note protection unchanged: untouched note replaced in place; edited note →
  "(2)" copy, logged and reported.
- **Voice clips are deleted as soon as speakers are named** (user decision). Also
  deleted with the audio if never named and `keep_audio` is false.
- Phase 2: tkinter window (stdlib), spawned from the tray as a separate process via
  a "Name speakers (last meeting)…" menu item.
- Phase 4 (later, separate approval): remembering voices across meetings — needs
  onnxruntime/numpy and stores biometric data (UK GDPR) — check with employer
  and clients first.

## Data model

- `session.json` new fields: `transcription: {engine, diarization}`,
  `speakers: {S1: {talk_s, first_heard, quote, sample}}`, `speaker_names`,
  `speaker_map_fp`, `speakers_named_at`, `diarization_status: ok|off|failed`.
- Stale-name guard: if a reprocess yields a different `speaker_map_fp`, move names
  to `speaker_names_stale` and ask again.
- New files in the session folder: `segments_speech/{sys,mic}_win_NNNN.wav/.json`
  (separate from whisper caches), `utterances.json` (all lines with raw speaker
  IDs, so renames work after audio deletion), `speakers/S1.wav` clips.
- Speech cache fingerprint covers: engine `azure_speech`, api_version, locale,
  diarization on/off, max_speakers, phrase list, chunk list, start, duration,
  window/overlap settings. The legacy "trust once and stamp" rule applies only to
  engine `azure_openai`.

## config.yaml

```yaml
transcription:
  engine: "azure_speech"        # azure_speech | azure_openai (whisper retires 2026-12-15)
azure_speech:
  endpoint: ""                  # blank = reuse azure_openai.endpoint
  api_version: "2025-10-15"
  locale: "en-GB"
  window_minutes: 120           # 10-240
  window_overlap_minutes: 3     # Phase 3 only; 0-10 and < window
  request_timeout_s: 900
diarization:
  enabled: true                 # false during Phase 1a
  max_speakers: 8               # hint, 2-35
  min_speaker_seconds: 5
```

Gotcha: `config.py`'s `Config` silently drops unknown top-level sections — add
fields for these three.

## Fallbacks (never lose the transcript)

- No speaker field in the result → remote lines "Others", `diarization_status:
  failed`, note still written.
- Window fails → existing `partial` handling, audio kept.
- Speech unreachable → fail with audio kept; user may set `engine: azure_openai`
  while whisper still runs.
- Clip extraction fails → naming works without playback.

## Phases

- **1a (before 2026-12-15):** Speech engine for both streams, diarization off,
  windows, streaming multipart upload, `check-speech` + doctor check, tests.
- **1b:** diarization on, speaker numbering/folding, `utterances.json`, clips,
  `name-speakers`, summariser prompt change, note frontmatter/info box, tests.
- **2:** tkinter window + tray menu item. Built 2026-11-26 (see PROGRESS.md).
- **3:** overlap linking across windows + 8-hour acceptance test.
- **4:** voice memory (separate approval).

## Approved spec deviations

1. New cloud service: Azure AI Speech fast transcription (anticipated by spec §10).
2. Whisper replaced as the transcription engine for both streams (§5.4).
3. §7 "speaker identity beyond Me/Others is deliberately not attempted" reversed.
4. Uploads up to 120 minutes / ~230 MB per request, against §5.3's ≤10 min / ≤20 MB
   (that rule existed for the OpenAI 25 MB limit).
5. New stored data: voice clips (deleted at naming) and `utterances.json`.
6. New commands `check-speech`, `name-speakers`; later a tray item and tkinter
   window. No new packages.
7. Profanity filter off, to keep transcripts faithful.
