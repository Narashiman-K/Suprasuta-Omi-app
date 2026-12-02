# Suprasūtā Omi Recorder

Personal app for the Omi pendant. It records conversations, keeps the original audio untouched, separates and recognises speakers, and writes multilingual transcripts in each speaker's own language and script, with optional translation.

Release **N-12-2026-1.2** (Windows). Release names follow N-<month>-<year>-<major>.<minor>: N is the Suprasūtā logo, the month and year are when it was released, minor releases add 0.1 and major releases go to the next whole number (2.0, 3.0).

## How to use

| To do this | Double-click |
|---|---|
| Start the app (tray icon + browser page at http://127.0.0.1:8765) | `run.bat` |
| Start with a log window (if something looks wrong) | `run-debug.bat` |
| Run the automated tests | `run-tests.bat` |
| Rebuild the runtime from scratch (only if `runtime\` is deleted) | `scripts\setup.ps1` (right-click, Run with PowerShell) |

First time: click **Find pendant**, then click your Omi in the list. The app remembers it and reconnects on its own.

Tray icon colours: red = recording, amber = syncing pendant storage, blue = connected, grey = disconnected.

## What happens to a recording

1. Live audio, or audio synced from the pendant's storage, is saved untouched as `original.omiraw` (every Bluetooth packet as received) and `original.ogg` (the same Opus audio, playable).
2. Pendant storage is freed only after the copy passes all checks: block count, full decode with no errors, and matching length.
3. Straight away: `review-full.mp3`, silence removal, `review-trimmed.mp3`.
4. Overnight (or now, with a button): speaker separation, voice recognition, offline transcription. Uncertain parts and Indian-language parts are re-checked with the cloud (Gemini, then Groq), rotating across the free keys.
5. Unknown voices appear under **Who is this?**: press play, type a name, press Enter. Future recordings recognise that voice.
6. **Translate** runs your local Ollama `translategemma:12b`.

Recordings live in `data\recordings\YYYY\MM\DD\<id>\`. Settings are in `data\settings.json`.

## Folders

| Folder | Contents | In Git? |
|---|---|---|
| `app\omirec\` | The application code | Yes |
| `tests\`, `scripts\` | Automated tests, setup and smoke test | Yes |
| `docs\` | Architecture, plan, decisions, backlog | Yes |
| `runtime\` | Python, libraries, speech models (about 3 GB) | No |
| `data\` | Your recordings, database, settings, log | No |
| `Free API Keys.md` | Your keys | Never |
