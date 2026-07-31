# Setup (new machine)

Five steps. Run `scribe doctor` at the end to confirm everything worked.

## 1. Clone and install

```bash
git clone https://github.com/senjoyee/meeting-scribe.git
cd meeting-scribe
pipx install .
```

Requires Python 3.11+ and Windows (WASAPI loopback capture is Windows-only).

## 2. Create your config

```bash
scribe init-config
```

Creates `%LOCALAPPDATA%\MeetingScribe\config.yaml`. Open it and set:

- `azure_openai.endpoint` — your Azure OpenAI resource URL
- `azure_openai.audio_deployment` — your Whisper deployment name
- `azure_openai.chat_deployment` — your chat deployment name
- `output.folder` — the Obsidian vault folder notes should be written to

## 3. Add your API key

Create a file named `.env` next to `config.yaml`
(`%LOCALAPPDATA%\MeetingScribe\.env`) containing:

```
AZURE_OPENAI_API_KEY=<your key from the Azure portal>
```

**Never commit this file or paste the key anywhere.** `.env` is gitignored on
purpose — the key must travel by hand, not through git.

## 4. Start automatically at login (optional but recommended)

```bash
scribe autostart --enable
```

## 5. Verify

```bash
scribe doctor --azure
```

Every check should say `OK`. Anything else tells you exactly what to fix.

---

That's it. Right-click the tray icon to record, or press `Ctrl+Alt+R`.
