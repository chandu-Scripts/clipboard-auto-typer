# CLAUDE.md

Guidance for Claude Code working in this repo ("Clipboard Auto Typer" + Answer Board).

## Talking to the user
- Reply in **Tenglish**: Telugu written in English letters ("em chesthunnaav", "pani chesthundi"). Never Telugu script. Keep technical terms in English.
- Keep explanations simple. When listing issues, give one short line each, numbered, so they can be fixed one by one.
- The user wants evidence before fixes: investigate/prove a root cause first, then propose the fix.

## What the app is
Used for mock interviews and personal practice meetings (user's stated purpose), not real interviews.

A Windows-only Tkinter tray app (runs under `pythonw.exe`, no console). One install runs in one of two **modes**:

- **Types (receiver)** – takes text and writes it out, word by word at a WPM speed, to:
  - **Word** (via COM `Document.Content.InsertAfter`, not keystrokes), and/or
  - the **Answer Board** web page (`http://localhost:8766/`).
  The *Output* setting picks `word`, `web` or `both`.
  Text comes from either:
  - **Enable Clipboard Auto-Type** – this laptop's own clipboard (single-laptop use), or
  - **Enable Web Remote Trigger** – text sent from another laptop.
- **Sends (sender)** – watches this laptop's clipboard and sends each settled copy, plus pause and mic commands, to the receiver.

Transport between laptops (*Connection* setting):
- **LAN** – sender POSTs JSON straight to the receiver's HTTP server on port **8765**.
- **Internet relay** – both sides use the public **ntfy.sh** topic (receiver subscribes with SSE).

## Files
| File | Role |
|---|---|
| `main.py` | Entire backend: settings, `AutoTyper`, LAN server, Answer Board server, relay loops, hotkeys, tray, watchdog |
| `board.html` | Answer Board UI: Live / History / Self Intro tabs, keyword highlight, font/size, Copy/Save/Clear, Settings |
| `board-speech.js` | Mic engines (Free = browser SpeechRecognition, Paid = Speechmatics), ordered phrase delivery queue, Ctrl+Alt+O/M on the page, remote mic control |
| `speech-audio-worklet.js` | AudioWorklet: float audio → 16-bit PCM chunks for Speechmatics |
| `speech_config.py` | Speechmatics key stored DPAPI-encrypted in `speech_credentials.json`; mints 60 s realtime tokens |
| `remote_mic.py` | `RemoteMicControls`: routes mic commands to the one board tab that enabled remote control; dedups ids; rejects commands older than 30 s |
| `single_instance.py` | `SingleInstance`: only one copy of the app at a time; a newer copy replaces the running one (see "Single instance" below) |
| `keywords.txt` | Sample keyword list; not auto-loaded – user uploads it on the board (highlighting + Speechmatics `additional_vocab`) |
| `start.bat` | Uses `.venv` if present, checks imports, starts `main.py` with `pythonw` |
| `remote_config.example.json` | Template for `remote_config.json` (`topic`, `secret`, `lan_port`, `lan_receiver_ip`) |
| `tests/` | pytest + Playwright tests (see below) |

Git-ignored runtime files next to `main.py`: `remote_config.json` (shared secret – both laptops must have the same one), `app_settings.json` (auto-saved every 5 s), `speech_credentials.json`, `crash.log`, `instance.pid` (PID + start time of the running copy).

## Main flows in `main.py`
- **Typing**: `handle_new_clipboard_text(text)` is the single entry point for every source (local clipboard, LAN, relay). It tokenizes, calls `typer.stop_and_wait()` (a new text *replaces* the running job), opens Word if needed, starts the board server if needed, then `AutoTyper.start(...)`.
- **`AutoTyper`**: own thread; pauses on manual pause (`running_event`) and, for Word output, while Word isn't the foreground window (a window titled "Answer Board" also counts as focused). Mirrors text to `BoardHub`.
- **Local clipboard**: `clipboard_watch_loop` → `_clipboard_watch_step`. Uses `ClipboardSettler` (copy must be unchanged for 0.7 s). Copies made while the Answer Board is the foreground window are ignored so the board never re-types its own text. A copy is marked handled only if typing actually started.
- **LAN receiver**: `LANServer` + `LANRequestHandler` – one `POST /`, JSON with `secret` and `kind`: `text` (typed on a new thread), `pause`/`resume`, `mic-toggle`, `heartbeat`. Reply includes `paused`.
- **Relay receiver**: `remote_watch_loop` (SSE to `ntfy.sh/<topic>/sse`, backoff up to 30 s).
- **Sender**: `clipboard_to_remote_loop`, `heartbeat_sender_loop` (5 s), `relay_health_loop`, `connection_status_ticker` (peer "Connected" if heartbeat < 12 s old).
- **Answer Board server**: `BoardServer` + `BoardRequestHandler` on port 8766, binds `0.0.0.0`. Non-localhost clients need `?s=<secret>`. Host-header check, `X-Board: 1` header required on POSTs, strict CSP. Routes: `/`, `/stream` (SSE: snapshot/append/clear/status/mic-command), `/append`, `/clear`, `/speech/settings|token|control` (localhost only). `BoardHub` holds the text and fans out to subscriber queues.
- **Settings**: `apply_saved_settings` restores mode, connection, path, WPM, font, output and re-enables Clipboard Auto-Type / Remote Trigger / Send if they were on.
- **Tray**: closing the window hides to tray; only tray → Exit quits (`exit_app`). After `mainloop()` ends, `main()` calls `os._exit(0)` so no leftover request thread keeps the process alive.
- **Single instance** (`single_instance.py`, wired in `main()`): a named mutex (`Local\ClipboardAutoTyper.lock`) marks the running copy. Starting a second copy sets a named event; the running copy listens (`watch_for_replacement`) and runs `exit_app` on the Tk thread. If it hasn't released the mutex within 3 s (frozen app can't listen) the new copy kills it — but only if the PID in `instance.pid` still has the same process start time, so a reused PID is never killed. If the old copy can't be removed, the new one logs to `crash.log` and exits. Consequences: killing a frozen app can leave a ghost tray icon until the mouse hovers it; the replaced copy's typing job is lost (partial text stays in Word); a copy started before this feature existed doesn't listen, so close it from its tray once.
- **Typing jobs** (`AutoTyper`): each `start()` gets its own stop `Event` (never reuse/clear a shared one — a job slow to stop would then keep typing next to its replacement). Writes happen under `_write_lock` with a stop check; only the current job sets board/status text (`_set_board_status`); `handle_new_clipboard_text` holds `job_lock` from stop to start so clipboard/LAN/relay threads take turns (latest copy wins).

## Hotkeys
| Keys | Mode | Effect |
|---|---|---|
| Ctrl+Alt+P | both | Types: pause/resume local job. Sends: pause/resume the receiver. Global, suppressed. |
| Ctrl+Alt+O / Ctrl+Alt+M | Sends | Toggle receiver board's Free / Paid mic over LAN/relay (suppressed). |
| Ctrl+Alt+X (`CLEAR_HOTKEY`) | both | Types: `clear_answer_board()` – empties this board and stops the typing job. Sends: queues a `kind:"clear"` command (same ordered queue as mic commands) to the receiver, which applies it via `receive_clear_command` (secret, 30 s freshness, id dedup). Always suppressed, so it never reaches Word. |
| Ctrl+Alt+O / Ctrl+Alt+M | Types | Toggle this laptop's board mic from any app via `local_mic_hotkey` (not suppressed). Needs board Settings → "Enable remote mic control". While that is on, the board ignores its own copy of the shortcut so it never toggles twice. |

## Commands
```
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest tests -q      # run from repo root
start.bat                                           # or: python main.py
```
- Always run tests as `python -m pytest` from the repo root (tests `import main` and import fixtures from each other). `tests/conftest.py` redirects `main.CRASH_LOG_PATH` to a temp file for every test, so tests never write into the real `crash.log`. A test that leaves a non-daemon thread blocked makes pytest hang at exit; make helper threads `daemon=True`.
- Browser tests use the installed **Chrome** (`channel="chrome"`), fake mic, mocked Speechmatics. DPAPI tests must run as the normal Windows user.
- `test_remote_control_setup_requires_local_origin_and_connected_tab` is occasionally flaky (WinError 10053); re-run before treating it as a regression.
- Nothing in tests opens Word, the tray, or the real clipboard. Don't launch the real app to "verify" without asking – it takes over the user's clipboard and global hotkeys.

## Hard-won rules (read before changing threading code)
- **Tk from background threads**: every `*_var.get()` / `root.after()` / widget call from a non-main thread is marshalled to the Tk main thread. Proven on this machine (Python 3.14.5, Tk 8.6.15):
  - before `root.mainloop()` starts → `RuntimeError: main thread is not in main loop` after ~1 s;
  - while the main thread is busy → the background thread **blocks** until it is free (no error);
  - window withdrawn to tray → works normally.
  So a frozen main thread freezes every loop, and a slow `App.__init__` can kill threads at startup. A `try/except` whose `except` calls `on_status()` can itself raise and kill the thread. Prefer not touching Tk from threads; never hold a lock while making a Tk call.
  - **How the app now copes (`SafeTk`, `Mirrored*Var`, since 2026-11-30):** the root is a `SafeTk`: `root.after()` from a non-main thread only queues the call (a drain loop on the Tk thread runs it, ≤ 50 ms later, each in its own try/except) and returns `None`; from the main thread it behaves as before. Every `tk.StringVar/IntVar` in the app is a `MirroredStringVar/MirroredIntVar`: `get()` from a background thread returns the last value seen on the main thread (kept fresh by a write trace) instead of waiting for Tk; on the main thread it is the real `get()`. **New Tk variables must use these classes, and background threads must not call widget methods directly** (use `root.after`). Tray → Exit goes through `request_exit` (queues `exit_app`, and `os._exit(0)` after `EXIT_GRACE_SECONDS` if Tk never answers) so Exit still works on a frozen window.
  - Evidence behind it: receiver `crash.log` dumps 2026-11-28 15:28, 21:06 and 2026-11-30 13:11 (the "words stop mid-paragraph, next copy never pastes" incident). Each: MainThread idle in `mainloop`, network loops in `globalgetvar`, and (21:06, 13:11) the typing thread in `flush → on_progress → root.after → createcommand`. The freezes lasted about 5-8 minutes. Reproduced in a throwaway window by posting `SC_KEYMENU` (Alt menu mode): old code stopped typing at word 11 and background reads stopped; the new code kept going (10 → 39 words).
  - **Not fixed:** the window itself can still freeze (status labels stale, Ctrl+Alt+P / remote pause apply on the Tk thread so they wait for it) and the trigger is still unknown. The next `WATCHDOG` entry's `GUI thread:` line should name it. Since autosave now reads mirrored values, a gap in `still running` no longer means a Tk freeze; only `WATCHDOG` entries do.
- **Watchdog** (`start_tk_watchdog(root, app.stall_reason)`): if the Tk main thread is silent ≥ 30 s (sleep/standby excluded), it writes `WATCHDOG: Tk main thread unresponsive ... GUI thread: <state> ... stacks of all threads` to `crash.log`, then `responsive again`. `GUI thread:` comes from `describe_gui_thread()` (`GetGUIThreadInfo`): it says whether Windows has that thread in a menu loop, a move/resize drag or a popup menu. `App.stall_reason()` adds two non-Tk stalls with their own dump: a typing job stuck > 15 s inside a Word call (`AutoTyper._busy`), and a new copy waiting > 15 s on `job_lock` (names the holder thread). Use these stacks to find hangs.
- **Alt menu mode freezes Tk (proven in a throwaway window, 2026-11-30):** a lone Alt/F10 press (Windows `SC_KEYMENU`) puts a focused Tk window into a Windows menu loop; `after` timers stop and every background thread that reads a Tk variable blocks (`globalgetvar`) while Python's stack just shows `mainloop`. It ends on the next key/click. This is consistent with the Python-side signature of a 64 s freeze seen in `crash.log` (that dump predates the `GUI thread:` line, so the Windows side was not recorded), but it is NOT yet confirmed as the trigger of the real freezes: wait for a `WATCHDOG` entry that says `in a Windows MENU LOOP`. Possible fix, only if confirmed: swallow `WM_SYSCOMMAND/SC_KEYMENU` with lParam 0 in a window-proc subclass (prototype in a throwaway window first; a wrong ctypes signature kills the process silently). The bigger fix (background threads never block on Tk) is done, see "Tk from background threads" above.
- `crash.log` is mostly `still running` lines (once a minute). Real problems are `Unhandled exception in ...`, `WATCHDOG` and `HOTKEY HEALTH` entries. `EVENT` lines record what moved: `SENT n chars via lan in 0.4s` / `SEND FAILED ...` (sender, failures logged at most every 30 s), `RECV text n chars from <ip>` (receiver), `JOB start`, `JOB end completed=...`, `SLOW Word write took ...`. Line the two laptops' logs up by time to see where a copy stopped. Thread deaths are logged via `threading.excepthook`. Telling restarts apart: within one process `still running` lines are ≥ 60 s apart, so a shorter gap means a new process.
- Keep local Clipboard Auto-Type and the LAN/relay receiver behaving the same – both must go through `handle_new_clipboard_text`.
- `keyboard` hotkeys with `suppress=True` run their callback inside the OS keyboard hook; keep those callbacks tiny.

## Known open issues (not fixed yet)
1. The Tk window can freeze for minutes (receiver 2026-11-28 15:28 and 21:06, 2026-11-30 13:11; sender 2026-11-30 13:18). Its effect on typing/receiving is fixed (`SafeTk`, see above), but the trigger is unknown. Candidate: a lone Alt/F10 press putting the focused window in a Windows menu loop (reproducible in a throwaway window, unconfirmed on the real app). Wait for a `WATCHDOG` entry that says `in a Windows MENU LOOP`; if confirmed, swallow `WM_SYSCOMMAND/SC_KEYMENU` with lParam 0 in a window-proc subclass (prototype in a throwaway window first: a wrong ctypes signature kills the process silently). Other candidates: a modal dialog (Browse), the app inside a OneDrive folder on the receiver. Also unexplained: 28 `ConnectionAbortedError/ConnectionResetError` entries in the receiver's `LAN request` log (the sender gave up waiting, 20 s timeout).
2. Startup race: background threads start in `App.__init__` before `mainloop()` (seen: `relay_health_loop` died 2026-11-25).
3. LAN heartbeat ignores HTTP status, so a wrong secret still shows "Connected".
4. Failed pause commands are not retried (`_pause_worker`).
5. Relay text is handled on the SSE thread; relay messages > ~4 KB may be dropped (ntfy limit, untested).
6. `exit_app` doesn't stop the typer/board server or unhook Ctrl+Alt+P itself (process exit via `os._exit` cleans up); switching to Sends doesn't stop the board server.
7. Board: one rejected phrase blocks the delivery queue forever; reconnect or keyword change wipes local edits; Clear is one click; paid stop can lose last words if the flush times out; `crypto.randomUUID()` without fallback at startup.
8. Security: secret sent in plaintext on public ntfy.sh and in `?s=` URLs; LAN secret compared with `!=`; LAN request bodies uncapped.

## Git
- Line endings: Git warns LF→CRLF on Windows; that's expected.
- Branch before committing when on `main`; commit/push only when the user asks.
