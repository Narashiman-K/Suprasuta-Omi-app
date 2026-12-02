# Plan of execution

Last updated: 2 December 2026

Principle: accuracy over speed and over feature count. Each phase ends with a check that proves it works before the next one starts.

## Phase 0: Proof of concept

1. Set up a pinned Python environment on D: (separate from the system Python 3.15).
2. Connect to the Omi pendant from Windows over BLE; read battery, firmware and codec.
3. Capture live audio and save `original.ogg` byte for byte, plus `review.mp3`.
4. Work out the pendant's offline storage sync from Omi's open-source protocol; download, verify, then free space.
5. Check ARM64 support for each candidate engine (PyTorch, ONNX Runtime with NPU, CTranslate2, NeMo, pyannote).
6. Benchmark the shortlisted engines on the owner's sample recordings against the correct reference text; measure error rate, speed and memory per engine and per language.
7. Record each model's licence.

Done when: a real conversation is captured live and offline, saved untouched, and we have a measured accuracy table that picks the engine for each language.

## Phase 1: Windows app

- Tray indicator and toast notifications
- Library of recordings, playback synced to the transcript
- Silence removal, speaker separation, speaker recognition across recordings (name once, matched after)
- Transcripts in each speaker's own language and script
- Optional translation to English or one chosen language
- Overnight batch processing; cloud fallback for low-confidence segments if allowed
- Export: TXT, Markdown, SRT, JSON
- Settings: API keys, engines, storage folder

Done when: the owner records a real day and gets an accurate, speaker-labelled transcript without touching any code.

## Phase 2: Hardening

Automated tests for:
- Opus decoding against reference files
- Lost, duplicated and out-of-order packets
- Reconnects during live capture
- Sync interrupted at random points, then resumed
- Hash and frame-count checks before pendant space is freed
- Crash and power-cut recovery of the job queue
- 8-hour recordings

Done when: all tests pass and a 7-day soak test loses no audio.

## Phase 3: Android

- Same codebase, foreground service for background BLE
- Capture, sync and archive on the phone; processing as decided in `DECISIONS.md`

Done when: recording works with the phone in a pocket and the screen off for a full day.

## Phase 4: Web

- Web Bluetooth live capture in Chrome/Edge

Done when: live capture works in the browser; known limits documented.

## Later (optional)

- OneDrive and Google Drive storage providers
- Omi store plugin or separate commercial release
