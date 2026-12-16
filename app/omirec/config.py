"""Paths, settings and API keys. Everything lives inside the project folder on D:."""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "runtime"
MODELS = RUNTIME / "models"
DATA = ROOT / "data"
RECORDINGS = ROOT / "recordings"   # <project>\recordings\3rd Dec 2026\3rd Dec 2026 14-31-05 live\...
DB_PATH = DATA / "omirec.sqlite3"
SETTINGS_PATH = DATA / "settings.json"
LOG_PATH = DATA / "omirec.log"
KEYS_MD = ROOT / "Free API Keys.md"
SECRETS_JSON = ROOT / "secrets.local.json"

os.environ.setdefault("HF_HOME", str(RUNTIME / "cache" / "hf"))
os.environ.setdefault("TMP", str(RUNTIME / "tmp"))
os.environ.setdefault("TEMP", str(RUNTIME / "tmp"))

DEFAULTS = {
    "device_address": None,
    "device_label": "",          # display name in this app only; the pendant itself is not changed
    "auto_connect": True,
    "auto_sync": True,
    "live_capture": True,
    "rollover_minutes": 60,
    "default_processing": "overnight",   # "now" or "overnight"
    "overnight_hour": 1,                  # 01:00 local time
    "keep_full_mp3": True,
    "clean_audio": True,                  # noise removal on the MP3 listening copies (original untouched)                # early stage: keep both MP3s
    "mp3_bitrate": "64k",
    "vad_threshold": 0.5,
    "min_silence_s": 1.0,
    "speech_pad_s": 0.25,
    "diarization_threshold": 0.5,
    "voiceprint_match": 0.65,
    "asr_model": "openai/whisper-large-v3-turbo",
    "low_confidence": 0.60,
    "cloud_fallback": True,
    "gemini_models": ["gemini-3.5-flash", "gemini-3-flash-preview", "gemini-flash-latest", "gemini-3.1-flash-lite"],
    "ollama_url": "http://127.0.0.1:11434",
    "translate_model": "translategemma:12b",
    "translate_target": "English",
    "summary_model": "gemma4:12b",       # default local model
    "ai_provider": "gemini",              # ollama | gemini | openai | anthropic (minutes, translation)
    "ai_models": {"ollama": "gemma4:12b"},
    "port": 8765,
    "day_master_auto": True,              # one file per day with all the speech of that day
    "day_master_format": "m4a",           # m4a (smaller, chapters) or mp3
    "night_start": 22,                    # transcription runs by itself only in this window (hours, local time)
    "night_end": 6,
    "night_auto": True,                   # at night, transcribe every new recording with speech (calls first)
    "night_engine": "cloud",              # cloud: Gemini (fast, free keys) with the offline engine as fallback; offline
    "night_keep_awake": True,             # keep Windows awake while night work runs on mains power
    "call_transcribe_now": False,         # calls straight after they end, instead of waiting for the night
    "calls_enabled": True,                # watch for calls (Windows)
    "calls_auto": True,                   # start recording by itself when a call starts
    "call_apps": {},                      # per app on/off; missing means on
    "call_browsers": True,                # calls in a browser (only when the window shows a call site)
    "call_capture": "app",                # app: only the call app's sound; system: all laptop sound
    "call_pause_pendant": True,           # the pendant keeps its own copy during calls; it is not transcribed
    "call_min_s": 15,                     # shorter calls are discarded (to the Recycle Bin)
    "call_format": "flac",                # flac: lossless 16 kHz stereo, about 110 MB an hour (default after the
                                          # 3 Dec 2026 test could not show Opus was harmless); opus: about 25 MB an hour
    "call_bitrate": "56k",                # Opus bitrate when call_format is opus
    "owner_name": "",                     # your name for the microphone side; empty: the person with most samples
}


def ensure_dirs():
    for p in (DATA, RECORDINGS, RUNTIME / "tmp"):
        p.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict:
    ensure_dirs()
    s = dict(DEFAULTS)
    if SETTINGS_PATH.exists():
        s.update(json.loads(SETTINGS_PATH.read_text(encoding="utf-8")))
    # model lists follow the app's tested defaults (Google retires model names over time)
    s["gemini_models"] = DEFAULTS["gemini_models"]
    if s.get("voiceprint_match") in (0.62, 0.5):  # value tuned for the old voice model
        s["voiceprint_match"] = DEFAULTS["voiceprint_match"]
    return s


def save_settings(s: dict):
    ensure_dirs()
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_PATH)


def load_keys() -> dict[str, list[str]]:
    """Reads secrets.local.json if present, otherwise picks keys out of 'Free API Keys.md'.

    Neither file is ever committed (see .gitignore). Keys are never logged.
    """
    if SECRETS_JSON.exists():
        return json.loads(SECRETS_JSON.read_text(encoding="utf-8"))
    keys: dict[str, list[str]] = {"gemini": [], "groq": [], "huggingface": []}
    if KEYS_MD.exists():
        text = KEYS_MD.read_text(encoding="utf-8", errors="ignore")
        for pat, name in ((r"AIzaSy[\w-]{20,}", "gemini"), (r"AQ\.[\w.-]{20,}", "gemini"),
                          (r"gsk_\w{20,}", "groq"), (r"hf_\w{20,}", "huggingface")):
            for k in re.findall(pat, text):
                if k not in keys[name]:
                    keys[name].append(k)
    return keys


def ffmpeg_path() -> str:
    local = RUNTIME / "bin" / "ffmpeg.exe"
    if local.exists():
        return str(local)
    found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("ffmpeg not found. Run scripts\\setup.ps1")
    return found
