# v0.1 live test — record a real Teams call

This is the milestone gate. Loopback capture is the riskiest unknown in the
whole design (spec §9), so nothing else gets built until a real call is
captured correctly. Synthetic tone tests all pass; they do not prove Teams
behaves the same way.

Budget about 15 minutes, on a call where you can talk a little.

---

## Before the call

**1. Check the devices Meeting Scribe will use.**

```bash
python -m scribe devices
```

Both lines must resolve. The loopback name should match whatever you actually
hear the call through. **If you switch headsets, re-run this** — v0.1 picks the
default output at start and will not follow a device change mid-call.

**2. Make sure Windows is playing to the device you expect.** Teams has its own
output device setting, and it does not always follow the Windows default. If
Teams is routed to your laptop speakers and Windows' default is the headset,
the recording will be silent — this is the single most likely way the test
fails for a boring reason.

---

## The test

**3. Start recording BEFORE you join the call.** This is deliberate: it
exercises the path where the output device is completely idle, which Windows
refuses to open at all until audio exists.

```bash
python -m scribe record --title "Live test"
```

You will likely see `[sys] device not ready ... waiting for audio`. That is
expected, not an error — it will open by itself once the call has sound.

**4. Join the call. During it, deliberately:**
- let the other side talk for a stretch while you stay quiet;
- talk yourself for a stretch;
- leave ~30 seconds where nobody talks at all (this exercises silence padding);
- if you can do it safely, unplug and replug your headset once — see note below.

**5. Stop with Ctrl+C.** One press. It should stop within a second or two and
print the session folder path.

---

## What to check afterwards

The session folder is printed on stop; it lives under
`%LOCALAPPDATA%\MeetingScribe\raw\<session_id>\`.

**6. Run the check script** from the repo root, passing the session folder:

```bash
python check_session.py "%LOCALAPPDATA%\MeetingScribe\raw\<session_id>"
```

It prints per-chunk loudness for both streams and flags the things that matter.

**What good looks like:**

| Check | Expected |
|-------|----------|
| `sys` chunk RMS | Well above zero while the other side was talking |
| `mic` chunk RMS | Well above zero while *you* were talking |
| Chunk counts | `sys` and `mic` close, but **not necessarily equal** — sys may start later if it waited for audio |
| `gaps` in session.json | Empty, unless you actually unplugged the headset |
| `dropped` buffers | Zero |
| Format | Every chunk 16 kHz, mono, 16-bit |
| Chunk length | ~60 s each, last one short |

**The one that really matters:** `sys` RMS must be high during stretches when
the other side was speaking. That is the proof that bot-free loopback capture
works. Everything downstream depends on it.

---

## Known limitations in v0.1 (not bugs — don't report these)

- **Unplugging your headset will probably lose the sys stream.** Reopening
  reuses the existing PortAudio instance, which caches the device list, so a
  *newly default* device is not picked up. A gap gets recorded and the session
  stays valid. Full device-change resilience is v1.0 hardening (spec §9).
- **Long silences produce chunks of pure digital silence.** That is
  intentional — it keeps position in the file lined up with wall-clock time,
  which the transcript merger needs. Those segments are skipped before upload
  in v0.2 (§5.3), so they cost nothing in API spend.
- **No transcription, no summary, no Obsidian note yet.** v0.1 is capture only.
  `python -m scribe process` deliberately refuses.
- **No tray icon or hotkey yet** — that is v0.4.

---

## If it goes wrong

Attach `%LOCALAPPDATA%\MeetingScribe\logs\scribe.log` and the session's
`session.json`. The log records device names, every chunk written, and any
gap or reopen attempt, so those two files are usually enough to diagnose it.

Do not delete the session folder — the raw audio is the evidence.
