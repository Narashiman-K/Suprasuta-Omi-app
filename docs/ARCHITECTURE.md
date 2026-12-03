# Architecture

Last updated: 2 December 2026

## Guiding principle

The pendant records. The app does everything else. The audio received from the pendant is never changed. Transcripts, speaker labels and translations are separate layers on top, so they can be re-run at any time without touching the original.

## 1. What runs where

### On the Omi pendant (stock firmware, no changes)

- Captures audio from the microphone and encodes it as Opus (default since firmware v1.0.3).
- Streams audio over Bluetooth Low Energy (BLE) to the one app connected to it.
- When no app is connected (red LED), stores audio in its on-board storage and releases it when an app syncs.

Only one app can be connected at a time. While this app is connected, the official Omi app cannot be.

### In the app

Everything else: connecting, live capture, offline sync, archiving, MP3 review copies, silence removal, speaker separation and recognition, transcription, translation, search, export and cloud backup.

## 2. Data flow

```
 OMI PENDANT                       APP
 ───────────                       ─────────────────────────────────────────────
 Mic → Opus ──BLE live──►  [1] Device layer     scan, connect, read codec (20 or 21),
 On-board  ──BLE sync──►                        strip 3-byte packet header, battery,
 storage                                        live stream, resumable offline sync
                                     │
                                     ▼
                           [2] Raw archive      original.ogg: Opus frames byte for byte
                               (never edited)   + SHA-256 + frame count + metadata
                                     │          Pendant storage freed ONLY after: hash
                                     │          and frame count match, the whole file
                                     │          decodes without errors, and its
                                     │          duration matches the pendant's record
                                     ▼
                           [3] Derived audio    review.mp3 (for listening)
                                     │          speech-only timeline (silence removed,
                                     │          time map back to the original)
                                     ▼
                           [4] Job queue        persistent, retries, resumes after a
                                     │          crash, power cut or loss of internet
                                     ▼
                           [5] Speech engine    VAD → diarisation → speaker match →
                                     │          language ID → transcription →
                                     │          confidence score per segment
                                     │          (offline first; cloud only for
                                     │          low-confidence segments, if allowed)
                                     ▼
                           [6] Translation      optional layer: all segments to
                                     │          English or one chosen language
                                     ▼
                           [7] Store            SQLite: recordings, segments, speakers,
                                     │          voiceprints, transcript versions
                                     ▼
                           [8] UI               tray indicator, library, playback synced
                                                to text, rename/merge speakers, export,
                                                settings (API keys, storage, engines)
```

## 3. Files per recording (local folder)

| File | What it is | Ever changed? |
|---|---|---|
| `original.ogg` | Opus audio exactly as received from the pendant | Never |
| `review-full.mp3` | Full-length MP3 for listening, silences included (early stage, to check nothing is lost when trimming) | Regenerated if needed; can be switched off later |
| `review-trimmed.mp3` | Silence-trimmed MP3 | Regenerated if needed |
| `speech-only` timeline | Silence removed (about 8 h becomes about 2 h), mapped back to original times | Regenerated if needed |
| `transcript.json` | Segments: start, end, speaker, language, script, text, confidence, engine used | New version per re-run |
| Exports | TXT, Markdown, SRT, JSON | Generated on request |

## 4. Speech engine (offline first)

| Job | Offline, open source (candidates) | Cloud fallback |
|---|---|---|
| Silence removal (VAD) | Silero VAD | Not needed |
| Who spoke when (diarisation) | pyannote community-1 | Gemini |
| Same person across recordings | Speaker embeddings (voiceprints) stored locally; auto-match above a threshold. Unknown voices go to a "Who is this?" queue: the app plays a few lines and the owner types a name (or skips). Naming is never required. | Not needed |
| Language ID | Per segment from the ASR model, checked against the Unicode script of the output | Gemini |
| Indian languages | AI4Bharat IndicConformer / Indic-Transcribe, Meta Omnilingual ASR, Vakyansh, SraVaani | Gemini |
| Foreign languages | Whisper large-v3 (faster-whisper), Qwen3-ASR, Meta Omnilingual ASR, Canary | Gemini |
| Translation | translategemma:12b via local Ollama (already installed); IndicTrans2 / MADLAD-400 as alternatives | Gemini, DeepSeek, OpenRouter |

**Expected speech mix:** mostly English, with Indian-language sentences or single words mixed in (Kannada, Tamil, Hindi and others). The primary engine must therefore be strong on Indian-accented English and must not drop or anglicise the Indian words. Until the owner's recordings are available, engines are picked from published accuracy ratings; after Phase 0 capture works, they are re-checked on real recordings.

The final engine per language is chosen by measured accuracy on the owner's own recordings in Phase 0, not by published claims.

**Known weak spot:** offline models handle one language at a time well; mid-sentence switching (Kannada → Hindi → English) is harder. Each segment gets a confidence score. Low-confidence segments go to the cloud automatically. The app rotates across the free API keys and tracks remaining quota per key; it only starts asking (with a "few tokens left" warning) when all free quota is nearly used up. Cloud transcription can also be triggered on demand with a button.

**Output script rule:** each language in its own script (Kannada in Kannada script, Hindi in Devanagari, English in Latin, and so on). Translation is a separate, optional layer and never overwrites the original-language text.

## 5. Hardware this runs on (owner's PC, checked 2 Dec 2026)

- Surface with Snapdragon X Elite X1E80100 (12 cores, ARM64), 32 GB RAM, Adreno X1-85 GPU, Windows 11 Pro
- About 200 GB free on D:; C: is nearly full (about 15 GB)
- Local Ollama models already installed: gemma4:12b, translategemma:12b, deepseek-r1:8b, qwen3:8b, llama3.1:8b
- No NVIDIA GPU, so no CUDA. Models run on the CPU, or on the NPU/GPU through ONNX Runtime (QNN or DirectML) where supported.

Consequences:
- Very large models (such as 7B) are out for offline use. Target models up to about 2B parameters, quantised.
- Processing has two buttons: "Process now" (urgent) or "Process overnight" (default, keeps the PC responsive during the day).
- ARM64 support for each library must be confirmed in Phase 0 (PyTorch, CTranslate2, NeMo, pyannote). x64 emulation is the fallback.
- The installed Python 3.15 is too new for most speech libraries; the app uses its own pinned Python environment (for example 3.12) so nothing else on the PC is affected.
- Everything lives on D:, not C:: recordings, the Python environment, model caches (Hugging Face, Torch), temp files and logs. Cache paths are set explicitly so nothing lands on C: by default.

## 6. Platform plan

| Platform | Device layer | Processing |
|---|---|---|
| Windows (first) | Native BLE | Local engine on the PC (offline), cloud fallback |
| Android | BLE in a foreground service (persistent notification) | See open question on where Android recordings are processed |
| Web | Web Bluetooth, Chrome/Edge only | Live view and capture only; no background recording; slow sync |

Proposed stack: Flutter for the UI and BLE across all three platforms (matches Omi's own app and Dart device SDK), plus a Python speech engine running locally on Windows. To be confirmed in Phase 0 once ARM64 support is checked.

## 7. Recording indicator

- Windows: system tray icon. Red = recording, amber = syncing, grey = disconnected. Small toast notifications only. Nothing covers the screen.
- Android: persistent pull-down notification.

## 8. Storage and backup

- Local folder only by default.
- Optional storage providers as plug-ins: OneDrive, Google Drive. Off until switched on.

## 9. Ready for commercial use later

- Use only components whose licences allow commercial use (for example, Meta NLLB is excluded because its licence is non-commercial). Every model's licence is recorded before adoption.
- API keys in settings, never in code. Nothing personal hard-coded.
- Modular engine and storage layers, so a paid tier or an Omi store plugin can be added later.
- The Omi store appears to list plugins that run inside the official Omi app rather than standalone apps; to be confirmed before any release.

## 10. Privacy

- Voiceprints are biometric data: stored only on the owner's PC.
- Recording indicator always visible while recording.
- People being recorded should know they are being recorded.

## 11. Calls (from 2026122.0)

```
Call app opens the microphone ─► CallCapture --watch (active microphone sessions, every second)
                                     │  app matched through its parent processes; browsers need a call-site window title
                                     ▼
 CallCapture (one per call) ── mic.cap: default communications microphone ("you")
                            └─ app.cap: process loopback of the call app and its children ("the others")
                                     ▼   time-stamped blocks, flushed every second
 calls.finalize: line up by time ─► original.ogg (stereo, verbatim) + mix.ogg (for transcription) + channels.npy
                                     ▼
 same pipeline as pendant recordings: prepare (MP3s from mix.ogg) ─► diarize ─► call_turns splits turns by side
 (your side gets your name, no guessing) ─► voices for the other side ─► transcript, minutes, merging, day master
```

The pendant is paused for the call (it records to its own memory; that copy is kept and not transcribed). The tray
icon is purple while a call is being recorded. Code: `app/native/CallCapture.cs`, `app/omirec/calls.py`.

## 12. Voice recognition (from 2026122.0)

`app/omirec/voices.py`. Each voice is measured in 2-second pieces; pieces unlike its main sound are dropped, so a
measurement never mixes two people. Matching needs a clear score, a clear lead over the next person and most pieces
agreeing. Names the owner gives are permanent for that recording; "Not <name>" and "Skip" are remembered; the same
unnamed voice across recordings is one question. Each person's samples can be played, removed or moved.
