# Phase 2 plan — tray naming window (from tier-opus, 2026-11-26, APPROVED by user 2026-11-26 with all recommended decisions)

Approach: `name-speakers --window` runs as its own pythonw process started by the tray with explicit folder + `--config cfg.source_path`. Window holds session_lock while open (like CLI). Shared UI-free core in naming.py; window = testable NamingForm (no tkinter) + thin tkinter view; save/rebuild on worker thread, queue.Queue polled with root.after(100). Rejected: Tk inside tray process; lock-only-at-save; duplicate save logic; new subcommand.

Steps (one commit each, pytest before each):
1. naming.py shared core, no behaviour change: SpeakerRow, speaker_rows, stale_hints, check_nameable, validate_name (why_invalid public), SaveOutcome, save_names(..., stop) calls stop first; _save_and_rebuild wrapper; play_clip/stop_playback (aliases). CLI output byte-identical. Keep rebuild_note_locked called via naming module (tests monkeypatch it).
2. find_unnamed_sessions also lists named-but-not-rebuilt (names_fp != note_speaker_names_fp); status label "(names saved, note not updated yet)"; failure message mentions tray item.
3. src/scribe/naming_window.py NamingForm (validate, play, start_save thread, can_close, drain) + tests/test_naming_window.py headless.
4. tkinter view run_window: DPI awareness, sweep, lock, message boxes for busy/not nameable, scrollable rows (Play, Entry, error label), status + progress, Save/Cancel, Enter/Escape, close blocked while busy, Open note button, Try again, bring to front, report_callback_exception. Smoke test skips without Tk.
5. __main__.py `--window` flag; message box for no-waiting / ConfigError; `--set` + `--window` rejected.
6. tray.py "Name speakers (last meeting)..." item: naming_command(cfg, folder) helper (pythonw), Popen CREATE_NO_WINDOW, AllowSetForegroundWindow, already-open toast, nonzero exit toast. tests/test_tray_naming.py.
7. "Note ready" toast adds "N speakers to name..." via naming.unnamed_speaker_count.
8. Docs: PROGRESS.md, docs/speaker-naming-design.md; optional callout wording mentioning tray.

Decisions (recommended): 1 newest meeting + "N more waiting"; 2 toast hint yes (same toast); 3 block close during rebuild; 4 hold lock while open; 5 clearing a prefilled name removes it; 6 callout mentions tray: yes; 7 item always enabled, toast when nothing waiting.

Manual test: use scratch copy `...\scratchpad\live\raw\2026-07-28T094007-foryou` (still has clips) + scratch config `...\scratchpad\live\config.yaml`.
Risks unverified: sys.executable under scribe-tray.exe; focus stealing; DPI mode.
