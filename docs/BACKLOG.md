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
