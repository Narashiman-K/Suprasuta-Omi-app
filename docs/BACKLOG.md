# Backlog (future enhancements)

Ideas agreed as possible but not scheduled yet. Each gets a release number when it is picked up.

## B1. Gemini live features (added 2 December 2026)

Uses the owner's existing free Gemini API keys. Opt-in only: audio leaves the laptop only while one of these is switched on, and the recording indicator shows it.

| Feature | How it would work | Notes |
|---|---|---|
| Live transcription | Stream the pendant's audio (already decoded on the laptop) to Gemini's Live API while recording; show words on screen within a second or two | The untouched original is still saved as today; the live text is a quick view, the overnight transcript stays the accurate one |
| Live translation | Same stream, with Gemini asked to translate into the chosen language as people speak | English default; any language Gemini supports |
| Ask Gemini | A chat box per recording (or across all recordings): "What did we decide about X?", "Summarise today", "What did Speaker 2 promise?" | Sends the transcript text, not the audio: far fewer tokens, and works after the fact. Answers cite the times in the recording so they can be checked |
| Ask offline | Same chat box using the local Ollama models (qwen3:8b, gemma4:12b) when privacy matters or the free quota is used up | Slower, fully local |

Things to settle when it is picked up:
- Free-tier limits on the Live API (minutes per day) and how the app warns before running out; reuse the key rotation already built.
- Live mode costs battery on the pendant and laptop the same as normal recording; no change to the pendant.
- Whether live text is saved alongside the recording or thrown away after the overnight transcript exists.

## B2. OnePlus Watch 2 as a second recorder (added 2 December 2026)

Owner's watch: OnePlus Watch 2 (Wear OS). Wear OS lets an app use the watch microphone, so this is feasible.

How it would work:
- A small Wear OS companion app records from the watch mic in a background service (a persistent notification on the watch, the same rule as Android phones).
- Audio is encoded to Opus on the watch and **saved on the watch first**, then sent to the Windows app over Wi-Fi when both are on the same network (or relayed through the phone over Bluetooth). Saving first means a dropped connection never loses audio, the same safety rule as the pendant.
- The Windows app treats the watch as another source ("watch"), so everything downstream is unchanged: untouched original, MP3s, silence removal, speakers, transcripts. Watch audio is cleared from the watch only after the laptop has verified the copy.
- Start/stop from a watch tile or button; the recording indicator shows on the watch face.
- Installed by sideloading over Wi-Fi debugging (personal use); a Play Store release only if the app is ever published.

Things to check when it is picked up:
- Battery: continuous mic plus Wi-Fi uses the watch's full Wear OS mode; measure hours per charge and offer a "record only while button held / for N minutes" mode.
- Microphone quality on the wrist (clothing rustle, distance to other speakers) compared with the pendant.
- Build tools: Android SDK and Gradle on D: only (C: is nearly full).
