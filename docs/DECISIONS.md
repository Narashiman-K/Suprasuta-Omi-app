# Decisions and open questions

Last updated: 2 December 2026

## Decided

| # | Topic | Decision |
|---|---|---|
| 1 | Device | Omi pendant (consumer). Has on-board offline storage. Stock firmware, no changes. |
| 2 | Capture | Both live streaming and offline sync. Raw audio extracted first and kept untouched; MP3 copy for personal review. |
| 3 | Engines | Open source and offline first. Cloud only as a fallback. Accuracy is the top priority. |
| 4 | Languages | All major Indian languages plus English (always), Spanish, German, Russian, Chinese, Japanese, French and more where possible. Code-mixed speech supported. |
| 5 | Speakers | Speaker 1..N per recording, and the same people recognised across recordings. |
| 6 | Script | Each language in its own script. Optional translation of everything to English or one chosen language. |
| 7 | Volume | Up to about 8 hours recorded a day; about 2 hours of speech after silence removal. |
| 8 | Official Omi app | Not used for now. Possible Omi store release later; keep the code ready for commercial use. |
| 9 | Storage | Local only. Optional OneDrive and Google Drive connection later. |
| 10 | Cloud keys available | Gemini, OpenRouter, Grok, DeepSeek, Cloudflare Workers AI, Eden AI, NVIDIA |
| 11 | Indicator | Tray icon (Windows) and pull-down notification (Android). Nothing covering the screen. |
| 12 | Hardware | Surface Laptop 7th Edition (Model 2037), Snapdragon X Elite X1E80100, 32 GB RAM, Adreno X1-85, no NVIDIA GPU, Windows 11 Pro build 26300. C: about 15 GB free, D: about 200 GB free. Local Ollama: gemma4:12b, translategemma:12b, deepseek-r1:8b, qwen3:8b, llama3.1:8b. |
| 13 | Project folder | `D:\Calude Co-work space\Build Projects\Suprasuta-Omi-Recording-Project` |

| 14 | Android processing | (a) Phone records and syncs; PC transcribes when the phone is home on Wi-Fi. (b) Cloud as a fallback, or on demand with a button. |
| 15 | Review MP3 | Both full-length and silence-trimmed at first, to verify trimming loses nothing. Later, trimmed only (setting). |
| 16 | When to process | Two options in the app: process now, or overnight. |
| 17 | Speech mix | Mostly English, with Indian-language sentences or words mixed in. |
| 18 | Cloud fallback | Low-confidence segments go to the cloud automatically, rotating across free keys. Ask with a warning only when free quota is nearly used up. |
| 19 | Voiceprints | Yes. Auto-match known voices. Unknown voices: app plays a few lines and asks "Who is this?"; owner types a name or skips. |
| 20 | Pendant storage | Clear automatically, only after hash, frame count, full decode and duration checks all pass. |
| 21 | Engine choice for now | Use market accuracy ratings; re-check on owner's real recordings once capture works. |
| 22 | Translation (offline) | Use the local translategemma:12b already installed in Ollama, cloud as fallback. |
| 23 | Model shortlist | Owner's file `github links for transcribe.md` is part of the benchmark list. |
| 24 | Mixed-in Indian words | Both: own script and English letters, with a toggle (Own script / English letters / Both). |
| 25 | Installs | Everything inside the project folder: `runtime\` (Python 3.12 ARM64, libraries, models, caches) and `data\`. |
| 26 | API keys | Read from `Free API Keys.md` in the project folder; never committed. |
| 27 | Code repository | https://github.com/Narashiman-K/Suprasuta-Omi-app (private) |
| 28 | Pendant tests | Owner is alerted before each test that needs the pendant. |
| 29 | Windows stack (v0.1) | Python app with a local web page and tray icon, instead of Flutter. Reason: Flutter on Windows needs Visual Studio on C:, which is nearly full. The web page can later be reused for the web version; Android remains a separate build. |
| 30 | Offline engines (v0.1) | ARM64 Windows has no wheels for faster-whisper or the current pyannote. Used instead: Silero VAD, pyannote segmentation 3.0 and 3D-Speaker ERes2Net voiceprints through sherpa-onnx (ONNX, native ARM64); Whisper large-v3-turbo through PyTorch CPU (native ARM64). |
| 31 | Cloud engines (v0.1) | Gemini 3.5 Flash, then 2.5 Flash, across all 4 Google keys; Groq Whisper large-v3 as second choice. |
| 32 | Pendant pairing | Found and remembered automatically on first run; reconnects on its own. "Forget pendant" to change. App starts with Windows (tray only). |
| 33 | Firmware | Latest version comes from Omi's official update service (respects their rollout; on 2 Dec 2026: 3.0.21 for this pendant, not 3.0.24 which is limited). Packages that also replace the Bluetooth radio firmware are refused in this app and go through the official Omi app, because a failed radio update could leave the pendant unable to connect. Single-image updates install via MCUmgr in test-then-confirm mode. |
| 34 | Pendant tested | Omi CV 1, hardware 5.0, firmware 3.0.17, codec 21 (Opus 20 ms). Live capture verified: 0 lost packets, transcript accurate. |
| 35 | Release naming | N-<MM>-<YYYY>-<major>.<minor>, e.g. N-12-2026-1.2; next minor N-<month>-<year>-1.3, majors 2.0, 3.0. N is the logo; month/year of release, two-digit month. A plain numeric version (1.2.0) is kept inside the app for app stores. Git tags use the release name. |
| 36 | Deleting | Delete moves the whole recording folder to the Windows Recycle Bin (restorable); "🗑 silent" clears every no-speech recording at once. |
| 37 | Noise removal | On by default for the MP3 listening copies: high-pass 70 Hz, RNNoise speech denoise, FFT hiss/hum removal, speech loudness levelling (ffmpeg). Measured on a real recording: noise floor -38 dB to -57.5 dB. The original and the audio used for transcription stay untouched (denoising can hurt recognition accuracy). "MP3 (raw)" gives the uncleaned recording. If cleaning fails, the app falls back to plain MP3s and never shows a crash dialog. |
| 38 | Web version | Static site, no server: https://omi-notemaker.suprasuta.in (Vercel, connected to the public repo Narashiman-K/suprasuta-omi-webapp). Recordings and encrypted keys stay in the visitor's browser. Transcription via Gemini (speaker labels) or Groq Whisper; minutes via any AI including local Ollama. Portable to Azure/AWS/Google/Oracle by uploading the files and copying the headers. Tested by the owner in Edge on 2 Dec 2026 (pendant, recording, playback, Gemini transcription). |

## Open questions

None blocking. Next: live test with the pendant.
