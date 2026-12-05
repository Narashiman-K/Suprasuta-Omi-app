# Suprasūtā Omi Recorder

Personal app for the Omi pendant. It records conversations, keeps the original audio untouched, separates and recognises speakers, and writes multilingual transcripts in each speaker's own language and script, with optional translation.

Release **2026122.0** (Windows and web). Release names are <year><month><major>.<minor>: 2026122.0 is December 2026, release 2.0. Minor releases add 0.1; major releases go to the next whole number. The store package number is 2026.12.200.0 (release 2.1 would be 2026.12.201.0). Earlier releases were called N-12-2026-1.2.

## How to use

| To do this | Double-click |
|---|---|
| Start the app (tray icon + browser page at http://127.0.0.1:8765) | `run.bat` |
| Start with a log window (if something looks wrong) | `run-debug.bat` |
| Stop every copy of the app and free its port (if it will not start or seems stuck), then start it again | `killstraycopiesreleaseports.bat` |
| Run the automated tests | `run-tests.bat` |
| Rebuild the runtime from scratch (only if `runtime\` is deleted) | `scripts\setup.ps1` (right-click, Run with PowerShell) |

First time: click **Find pendant**, then click your Omi in the list. The app remembers it and reconnects on its own.

Tray icon colours: purple = recording a call, red = recording from the pendant, amber = syncing pendant storage, blue = connected, grey = disconnected.

## Calls (Windows)

When Teams, Zoom, Zoho Meeting, Webex, WhatsApp, Telegram or Phone Link starts using the microphone, or a browser window showing Meet, Teams, Zoom, Webex, WhatsApp, Telegram, Zoho or Jitsi does, recording starts by itself and the tray icon turns purple. It stops a few seconds after the call ends. Two tracks are kept apart, losslessly (about 110 MB an hour): your microphone and only the call app's own sound, so notifications and music from other apps stay out. Your lines are labelled with your name without any guessing; the other people are recognised by voice as usual. During a call the pendant is paused (it keeps its own copy, which syncs later and is not transcribed). Everything is in the **Calls** card: on/off, automatic start, which apps, only the call app's sound or all laptop sound, the shortest call to keep (15 s), and your name. **Record a call now** starts one by hand.

The web version records calls taken in the browser: press **Record a call**, choose the call's tab and tick "Also share tab audio". Browsers cannot see other apps, so there it never starts by itself.

## Merging and day masters

Tick recordings in the list and press **⧉ Merge** for one file (M4A or MP3, silence removed, oldest first, a chapter per recording). Each day heading has **🎧 Day master**, and after 1am the app makes the master for earlier days by itself (and re-makes it when new recordings arrive for that day). Merged files and day masters go in `recordings\<day>\Merged\`, show in the list, and can be extended: tick a merged file plus more recordings and merge again (it is rebuilt from the originals, so nothing is lost or repeated). Recordings themselves are never changed. The web version makes MP3 only, without chapters.

## Voices

**Who is this?** plays the clearest stretch of a voice (one person only) with what they said, groups the same voice across recordings into one question, and offers **✓ It's …**, **✗ Not …** (never suggested again for that voice) and **Skip** (mixed voices or noise). Names you give are kept for good. Choose a person's name under the list to hear every saved sample of their voice; remove any that is someone else, or move it to the right person. A sample that sounds more like someone else is marked ⚠.

## What happens to a recording

1. Live audio, or audio synced from the pendant's storage, is saved untouched as `original.omiraw` (every Bluetooth packet as received) and `original.ogg` (the same Opus audio, playable).
2. Pendant storage is freed only after the copy passes all checks: block count, full decode with no errors, and matching length.
3. Straight away: `review-full.mp3`, silence removal, `review-trimmed.mp3`.
4. Overnight (or now, with a button): speaker separation, voice recognition, offline transcription. Uncertain parts and Indian-language parts are re-checked with the cloud (Gemini, then Groq), rotating across the free keys.
5. Unknown voices appear under **Who is this?**: press play, type a name, press Enter. Future recordings recognise that voice.
6. **Translate** runs your local Ollama `translategemma:12b`.

Recordings live in `recordings\<3rd Dec 2026>\<3rd Dec 2026 14-05-10 source>\` (source: pendant, live, call-teams and so on). Settings are in `data\settings.json`.

## Folders

| Folder | Contents | In Git? |
|---|---|---|
| `app\omirec\` | The application code | Yes |
| `tests\`, `scripts\` | Automated tests, setup and smoke test | Yes |
| `docs\` | Architecture, plan, decisions, backlog | Yes |
| `runtime\` | Python, libraries, speech models (about 3 GB) | No |
| `data\` | Your recordings, database, settings, log | No |
| `Free API Keys.md` | Your keys | Never |
