# Meeting Scribe

Bot-free Windows meeting recorder. Captures system audio and your microphone
as two separate streams, transcribes both via Azure OpenAI, and writes a
summary-first Markdown note into an Obsidian vault.

No bot joins the call. No Teams or Graph API. No admin rights. If you can hear
it, it records it — Teams, Zoom, browser calls alike.

Recording the loopback and the microphone separately is what gives speaker
labels for free: everything on the loopback is **Others**, everything on the
mic is **Me**. No diarisation service involved.

**New machine? Start with [SETUP.md](SETUP.md)** — five steps, done.

See `meeting-scribe-spec.md` for the full design and `PROGRESS.md` for build
status and the decisions taken along the way.

---

## Install

Requires Python 3.11+ on Windows. Verified on 3.14.

**From a checkout (development):**

```bash
python -m pip install -e .
```

**As a tool (pipx):**

```bash
pipx install .
```

```bash
scribe init-config
```

`init-config` copies `config.yaml` into `%LOCALAPPDATA%\MeetingScribe\`, which
is where an installed `scribe` reads it from. Edit that copy to set your
endpoint and vault path.

## Configure

All tunables live in `config.yaml`. **Secrets never do.** The Azure key comes
from the environment, or from a `.env` file next to the config:

```
AZURE_OPENAI_API_KEY=<your key>
```

`.env` is gitignored. Set at minimum:

- `azure_openai.endpoint` — your resource URL
- `azure_openai.audio_deployment` — a `whisper` deployment
- `azure_openai.chat_deployment` — a chat deployment that exists on the resource
- `output.folder` — where notes are written

Check it before you rely on it:

```bash
scribe check-azure
```

That sends a one-second silent probe, so a wrong key or deployment fails in a
second rather than 30 minutes into a real meeting.

## Use

**Tray app** — the normal way:

```bash
scribe tray
```

`Ctrl+Alt+R` starts and stops. Stopping processes automatically and toasts you
the filename. Icon: grey idle, **red recording**, amber processing, purple
error. Recording and processing run independently, so a back-to-back meeting
can start while the previous one is still transcribing.

**CLI** — for scripting and debugging:

| Command | Does |
|---------|------|
| `scribe devices` | Show the loopback and mic that would be used |
| `scribe record --title "..."` | Record until Ctrl+C |
| `scribe process [folder]` | Transcribe, summarise, write the note |
| `scribe status` | Active and unprocessed recordings |
| `scribe costs` | Usage totals |
| `scribe check-azure` | Verify credentials |
| `scribe init-config` | Create a user config |

`process` is **resumable**. Each segment's transcription is cached beside the
audio, so re-running after a failure re-uploads only what did not succeed.

## Start it automatically at login

```bash
scribe autostart --enable
```

This drops a shortcut in your Startup folder pointing at `scribe-tray.exe` —
a `gui-scripts` entry point linked against `pythonw.exe`, so it opens **no
console window**. Check or undo it with:

```bash
scribe autostart
```

```bash
scribe autostart --disable
```

It is one file in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`,
so deleting it by hand works too. No registry keys, no admin rights.

## Moving to another laptop

```bash
scribe doctor
```

`doctor` is built for exactly this. It checks Python, dependencies, config
discovery, the endpoint, the API key, the notes folder, audio devices, disk
space and autostart — and every failure tells you what to type next. Add
`--azure` to make a live credential call as well.

What actually has to move, and how:

| Thing | Where it lives | How it travels |
|-------|----------------|----------------|
| Code | this repo | git clone (needs a remote — see below) |
| Config | `config.yaml` | in the repo; `scribe init-config` seeds a user copy |
| **API key** | `.env` | **by hand** — gitignored on purpose, never committed |
| Notes | your vault | Obsidian Sync, OneDrive, or its own git repo |
| Recordings | `%LOCALAPPDATA%\MeetingScribe\raw` | usually leave behind |
| Usage log | `%LOCALAPPDATA%\MeetingScribe\costs.csv` | copy if you want continuity |

On the new machine:

```bash
git clone https://github.com/senjoyee/meeting-scribe.git
```

```bash
cd meeting-scribe && pipx install .
```

```bash
scribe init-config
```

Then three things `git` deliberately will not do for you:

1. Create `.env` with your Azure key — it is gitignored on purpose, so it
   travels by hand.
2. Point `output.folder` at the vault on that machine.
3. Run `scribe autostart --enable`.

```bash
scribe doctor --azure
```

Run that until everything is green. It tells you which of the above is still
missing and what to type.

Keeping the machines in sync afterwards is `git pull` plus
`pipx install --force .`.

## Gotchas worth knowing

- **Check `scribe devices` matches what you actually hear the call through** —
  including the meeting app's own output setting, not just the Windows
  default. A mismatch produces a convincing-looking recording with a silent
  `sys` stream.
- **Stop with Ctrl+C and wait for `Stopped`** before closing the terminal.
  Killing the window leaves the session mid-flight.
- **Both streams are transcribed in full**, so a 30-minute meeting bills
  roughly 60 audio minutes. That is the cost of free speaker separation.
  Silent stretches are skipped, which claws some of it back.
- **This tool records people.** UK one-party rules generally permit recording
  for personal note-taking, but employer policy and client contracts may be
  stricter, and other participants see no recording indicator. Announce
  note-taking, and treat transcripts as inheriting the sensitivity of the
  conversation.

## Tests

```bash
python -m pytest tests -q
```

222 tests, no network or audio device required.
