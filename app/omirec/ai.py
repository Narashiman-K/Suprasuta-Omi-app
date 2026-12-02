"""One place to talk to an AI: local Ollama, or Gemini, ChatGPT (OpenAI) or Claude (Anthropic).

Key safety:
- Keys typed in the app are encrypted with Windows DPAPI (tied to this Windows user) in data/ai-keys.bin.
- Keys are never returned to the browser, never logged, and only sent to the provider's own HTTPS address.
- The app only listens on 127.0.0.1, so no other device can reach it.
"""
from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
from ctypes import wintypes

import httpx

from . import config

log = logging.getLogger("omirec.ai")
KEYS_FILE = config.DATA / "ai-keys.bin"
PROVIDERS = {"ollama": "Local (Ollama)", "gemini": "Gemini", "openai": "ChatGPT", "anthropic": "Claude"}
TIMEOUT = httpx.Timeout(180.0, connect=15.0)


# ------------------------------------------------------------------ Windows DPAPI
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("key encryption needs Windows")
    src = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(src), None, None, None, None, 0x01, ctypes.byref(out))  # UI_FORBIDDEN
    if not ok:
        raise RuntimeError("Windows could not encrypt/decrypt the key store")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _load() -> dict:
    if not KEYS_FILE.exists():
        return {}
    return json.loads(_dpapi(base64.b64decode(KEYS_FILE.read_bytes()), False))


def _save(d: dict):
    tmp = KEYS_FILE.with_suffix(".tmp")
    tmp.write_bytes(base64.b64encode(_dpapi(json.dumps(d).encode(), True)))
    tmp.replace(KEYS_FILE)


def set_key(provider: str, key: str | None):
    d = _load()
    if key:
        d[provider] = key.strip()
    else:
        d.pop(provider, None)
    _save(d)


def keys_for(provider: str, file_keys: dict) -> list[str]:
    """Keys typed in the app first, then (Gemini only) the ones in 'Free API Keys.md'."""
    k = [_load().get(provider)] if _load().get(provider) else []
    if provider == "gemini":
        k += [x for x in file_keys.get("gemini", []) if x not in k]
    return k


def key_status(file_keys: dict) -> dict:
    d = _load()
    return {p: {"saved": p in d, "from_file": len(file_keys.get(p, [])) if p == "gemini" else 0}
            for p in ("gemini", "openai", "anthropic")}


# ------------------------------------------------------------------ model lists
def list_models(provider: str, s: dict, file_keys: dict) -> list[str]:
    if provider == "ollama":
        r = httpx.get(f"{s['ollama_url']}/api/tags", timeout=10)
        r.raise_for_status()
        return sorted(m["name"] for m in r.json().get("models", []))
    keys = keys_for(provider, file_keys)
    if not keys:
        raise RuntimeError("No API key saved")
    if provider == "gemini":
        r = httpx.get("https://generativelanguage.googleapis.com/v1beta/models", headers={"x-goog-api-key": keys[0]}, timeout=20)
        r.raise_for_status()
        return [m["name"].split("/")[1] for m in r.json().get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])
                and not any(x in m["name"] for x in ("tts", "image", "embedding", "live", "audio"))]
    if provider == "openai":
        r = httpx.get("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {keys[0]}"}, timeout=20)
        r.raise_for_status()
        return sorted(m["id"] for m in r.json().get("data", [])
                      if m["id"].startswith(("gpt-", "o")) and not any(x in m["id"] for x in ("audio", "realtime", "tts", "image", "transcribe", "search")))
    if provider == "anthropic":
        r = httpx.get("https://api.anthropic.com/v1/models", headers={"x-api-key": keys[0], "anthropic-version": "2023-06-01"}, timeout=20)
        r.raise_for_status()
        return [m["id"] for m in r.json().get("data", [])]
    raise ValueError("unknown provider")


def safe(msg: str) -> str:
    """Error text with anything that looks like a key removed."""
    import re
    return re.sub(r"(sk-[\w-]{6,}|AIza[\w-]{10,}|AQ\.[\w.-]{10,}|gsk_\w{10,})", "[key hidden]", str(msg))


# ------------------------------------------------------------------ generation
def generate(prompt: str, s: dict, file_keys: dict, provider: str | None = None, want_json=False) -> tuple[str, str]:
    """Returns (text, 'Provider (model)'). Uses the chosen AI; raises with a plain message if it fails."""
    p = provider or s.get("ai_provider", "gemini")
    model = (s.get("ai_models") or {}).get(p) or ""
    if p == "ollama":
        model = model or s.get("summary_model", "gemma4:12b")
        body = {"model": model, "prompt": prompt, "stream": False, "think": False,
                "options": {"temperature": 0.1, "num_ctx": 32768}}
        if want_json:
            body["format"] = "json"
        r = httpx.post(f"{s['ollama_url']}/api/generate", json=body, timeout=3600)
        r.raise_for_status()
        import re
        text = re.sub(r"<think>.*?</think>", "", r.json()["response"], flags=re.S).replace("/think", "").strip()
        return text, f"Local ({model})"
    keys = keys_for(p, file_keys)
    if not keys:
        raise RuntimeError(f"No {PROVIDERS[p]} key saved. Open 'Connect to AI'.")
    if p == "gemini":
        models = [model] if model else s.get("gemini_models", [])
        for key in keys:
            for m in models:
                try:
                    r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                                   headers={"x-goog-api-key": key}, timeout=TIMEOUT,
                                   json={"contents": [{"parts": [{"text": prompt}]}],
                                         "generationConfig": {"temperature": 0.1, **({"responseMimeType": "application/json"} if want_json else {})}})
                except httpx.HTTPError:
                    continue
                if r.status_code == 200:
                    return r.json()["candidates"][0]["content"]["parts"][0]["text"], f"Gemini ({m})"
                if r.status_code in (401, 403):
                    break
        raise RuntimeError("Gemini is busy or the free quota is used up. Try again later or switch AI.")
    if not model:
        raise RuntimeError(f"Choose a {PROVIDERS[p]} model in 'Connect to AI'.")
    if p == "openai":
        r = httpx.post("https://api.openai.com/v1/chat/completions", headers={"Authorization": f"Bearer {keys[0]}"}, timeout=TIMEOUT,
                       json={"model": model, "messages": [{"role": "user", "content": prompt}],
                             **({"response_format": {"type": "json_object"}} if want_json else {})})
        if r.status_code != 200:
            raise RuntimeError(safe(f"ChatGPT error {r.status_code}: {r.text[:200]}"))
        return r.json()["choices"][0]["message"]["content"], f"ChatGPT ({model})"
    if p == "anthropic":
        r = httpx.post("https://api.anthropic.com/v1/messages", timeout=TIMEOUT,
                       headers={"x-api-key": keys[0], "anthropic-version": "2023-06-01"},
                       json={"model": model, "max_tokens": 8000, "temperature": 0.1,
                             "messages": [{"role": "user", "content": prompt + ("\n\nReply with the JSON only." if want_json else "")}]})
        if r.status_code != 200:
            raise RuntimeError(safe(f"Claude error {r.status_code}: {r.text[:200]}"))
        return "".join(b.get("text", "") for b in r.json()["content"]), f"Claude ({model})"
    raise ValueError("unknown provider")
