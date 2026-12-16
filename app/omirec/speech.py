"""Speaker separation, voiceprints, transcription (offline first, cloud fallback), scripts, translation."""
from __future__ import annotations

import base64
import json
import logging
import re
import threading
import unicodedata
from datetime import date
from pathlib import Path

import httpx
import numpy as np

from . import config
from .audio import SR, load_speech, to_original, wav_bytes

log = logging.getLogger("omirec.speech")
INDIC_LANGS = {"hi", "kn", "ta", "te", "ml", "mr", "bn", "gu", "pa", "or", "as", "ur", "sa", "ne"}

# ------------------------------------------------------------------ scripts
_SCRIPTS = [(0x0900, "DEVANAGARI"), (0x0980, "BENGALI"), (0x0A00, "GURMUKHI"), (0x0A80, "GUJARATI"),
            (0x0B00, "ORIYA"), (0x0B80, "TAMIL"), (0x0C00, "TELUGU"), (0x0C80, "KANNADA"), (0x0D00, "MALAYALAM")]


def _script_of(ch: str) -> str | None:
    o = ord(ch)
    for start, name in _SCRIPTS:
        if start <= o < start + 0x80:
            return name
    return None


def romanise(text: str) -> str:
    """Indian-script words to plain Latin letters; everything else unchanged."""
    from indic_transliteration import sanscript

    def conv(m):
        word = m.group(0)
        sc = _script_of(word[0])
        iso = sanscript.transliterate(word, getattr(sanscript, sc), sanscript.ISO)
        return "".join(c for c in unicodedata.normalize("NFKD", iso) if not unicodedata.combining(c))

    return re.sub(r"[ऀ-ൿ]+", conv, text)


def scripts_in(text: str) -> list[str]:
    found = []
    for ch in text:
        sc = _script_of(ch) or ("LATIN" if ch.isascii() and ch.isalpha() else None)
        if sc and sc not in found:
            found.append(sc)
    return found


# ------------------------------------------------------------------ speakers
_lock = threading.Lock()
_models: dict = {}


def _spk_model():
    """WeSpeaker ResNet34-LM (VoxCeleb, thousands of speakers): far better across sessions and devices
    than the first model, which scored the same person in two recordings as strangers."""
    m = config.MODELS / "wespeaker_en_voxceleb_resnet34_LM.onnx"
    return m if m.exists() else config.MODELS / "speaker_embedding.onnx"


def _diarizer(threshold: float):
    import sherpa_onnx
    key = ("diar", threshold)
    if key not in _models:
        cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(config.MODELS / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx")),
                num_threads=4),
            embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(_spk_model()), num_threads=4),
            clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=threshold),
            min_duration_on=0.3, min_duration_off=0.5)
        if not cfg.validate():
            raise RuntimeError("speaker separation model config invalid")
        _models[key] = sherpa_onnx.OfflineSpeakerDiarization(cfg)
    return _models[key]


def _embedder():
    import sherpa_onnx
    if "emb" not in _models:
        _models["emb"] = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(_spk_model()), num_threads=4))
    return _models["emb"]


def embed(samples: np.ndarray) -> np.ndarray:
    ex = _embedder()
    st = ex.create_stream()
    st.accept_waveform(SR, samples)
    st.input_finished()
    e = np.asarray(ex.compute(st), dtype=np.float32)
    return e / (np.linalg.norm(e) + 1e-9)


def diarize(audio: np.ndarray, threshold: float) -> list[tuple[float, float, int]]:
    if len(audio) < SR:
        return [(0.0, len(audio) / SR, 0)] if len(audio) else []
    res = _diarizer(threshold).process(audio).sort_by_start_time()
    turns = [(r.start, r.end, r.speaker) for r in res]
    if not turns:
        return [(0.0, len(audio) / SR, 0)]
    # merge same-speaker turns separated by < 0.6 s, then split anything over 28 s
    merged = [list(turns[0])]
    for a, b, spk in turns[1:]:
        if spk == merged[-1][2] and a - merged[-1][1] < 0.6:
            merged[-1][1] = b
        else:
            merged.append([a, b, spk])
    out = []
    for a, b, spk in merged:
        while b - a > 28.0:
            out.append((a, a + 28.0, spk))
            a += 28.0
        if b - a > 0.2:
            out.append((a, b, spk))
    return out


# ------------------------------------------------------------------ offline ASR (Whisper)
class Whisper:
    def __init__(self, model_id: str):
        import torch
        from transformers import WhisperForConditionalGeneration, WhisperProcessor
        torch.set_num_threads(8)
        self.torch = torch
        self.proc = WhisperProcessor.from_pretrained(model_id)
        self.model = WhisperForConditionalGeneration.from_pretrained(model_id, torch_dtype=torch.float32).eval()

    def transcribe(self, clips: list[np.ndarray], batch: int = 4) -> list[dict]:
        out = []
        tok = self.proc.tokenizer
        for i in range(0, len(clips), batch):
            part = clips[i:i + batch]
            feats = self.proc(part, sampling_rate=SR, return_tensors="pt").input_features
            with self.torch.inference_mode():
                g = self.model.generate(feats, task="transcribe", return_dict_in_generate=True,
                                        output_scores=True, max_new_tokens=220)
                scores = self.model.compute_transition_scores(g.sequences, g.scores, normalize_logits=True)
            for seq, sc in zip(g.sequences, scores):
                raw = tok.decode(seq, skip_special_tokens=False)
                m = re.search(r"<\|([a-z]{2,3})\|>", raw)
                text = tok.decode(seq, skip_special_tokens=True).strip()
                gen = seq[-sc.shape[0]:]
                keep = [float(s) for t, s in zip(gen.tolist(), sc.tolist())
                        if t < tok.eos_token_id and np.isfinite(s)]
                conf = float(np.exp(np.mean(keep))) if keep else 0.0
                out.append({"text": text, "lang": m.group(1) if m else "", "confidence": round(conf, 3)})
        return out


def get_whisper(model_id: str) -> Whisper:
    with _lock:
        if "asr" not in _models:
            _models["asr"] = Whisper(model_id)
        return _models["asr"]


def unload_models():
    with _lock:
        _models.clear()


# ------------------------------------------------------------------ cloud fallback with key rotation
class CloudQuotaLow(Exception):
    pass


PROMPT = ("You will receive {n} numbered audio clips from a conversation in India. Transcribe each clip "
          "verbatim: do not translate, correct, summarise or add words. Speakers often mix English with "
          "Indian languages inside one sentence. Write every word in the script of the language it was spoken "
          "in: English in Latin letters, Kannada in Kannada script, Hindi in Devanagari, Tamil in Tamil script, "
          "and so on; other languages in their own script. If a clip has no speech, return an empty string. "
          'Reply as JSON: {{"clips":[{{"n":1,"text":"...","languages":["en","kn"]}}, ...]}}')


class Cloud:
    def __init__(self, db, keys: dict, settings: dict):
        self.db, self.keys, self.s = db, keys, settings
        self.warning = ""

    def _usable(self, provider):
        today = date.today().isoformat()
        bad = {r["key_tail"] for r in self.db.q(
            "SELECT key_tail FROM key_usage WHERE provider=? AND day=? AND exhausted=1", (provider, today))}
        return [k for k in self.keys.get(provider, []) if k[-6:] not in bad]

    def _mark(self, provider, key, exhausted=False):
        today = date.today().isoformat()
        self.db.x("INSERT INTO key_usage(provider,key_tail,day,calls,exhausted) VALUES(?,?,?,1,?) "
                  "ON CONFLICT(provider,key_tail,day) DO UPDATE SET calls=calls+1, exhausted=MAX(exhausted,?)",
                  (provider, key[-6:], today, int(exhausted), int(exhausted)))

    def transcribe(self, clips: list[np.ndarray]) -> list[dict]:
        """Returns one dict per clip; raises CloudQuotaLow when every free key is used up."""
        results: list[dict] = []
        for i in range(0, len(clips), 8):
            results.extend(self._batch(clips[i:i + 8]))
        left = len(self._usable("gemini")) + len(self._usable("groq"))
        self.warning = "" if left > 1 else "Only a little free cloud quota left today."
        return results

    def _batch(self, clips):
        for key in self._usable("gemini"):
            models = self.s.get("gemini_models", ["gemini-2.5-flash"])
            limited = 0
            for model in models:
                parts = []
                for n, c in enumerate(clips, 1):
                    parts += [{"text": f"Clip {n}:"},
                              {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(wav_bytes(c)).decode()}}]
                parts.append({"text": PROMPT.format(n=len(clips))})
                body = {"contents": [{"parts": parts}],
                        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
                try:
                    r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                   headers={"x-goog-api-key": key}, json=body,
                                   timeout=httpx.Timeout(120.0, connect=15.0))
                except httpx.HTTPError as e:
                    log.warning("gemini network error: %s", e)
                    continue
                if r.status_code in (404, 500, 503):
                    continue  # model not available or busy; try the next one
                if r.status_code == 429:  # this model's free quota is used up; try the next model
                    limited += 1
                    if limited == len(models):
                        self._mark("gemini", key, exhausted=True)
                    continue
                if r.status_code in (401, 403):
                    self._mark("gemini", key, exhausted=True)
                    break
                if r.status_code != 200:
                    log.warning("gemini %s: %s", r.status_code, r.text[:200])
                    continue
                self._mark("gemini", key)
                try:
                    txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                    data = {int(c["n"]): c for c in json.loads(txt)["clips"]}
                    return [{"text": data.get(n, {}).get("text", "").strip(),
                             "lang": ",".join(data.get(n, {}).get("languages", [])),
                             "confidence": None, "engine": f"cloud:{model}"} for n in range(1, len(clips) + 1)]
                except (KeyError, ValueError, IndexError) as e:
                    log.warning("gemini reply not understood: %s", e)
                    continue
        # Groq Whisper as second choice (one clip per call)
        keys = self._usable("groq")
        if keys:
            out = []
            for c in clips:
                for key in self._usable("groq"):
                    r = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions",
                                   headers={"Authorization": f"Bearer {key}"},
                                   files={"file": ("clip.wav", wav_bytes(c), "audio/wav")},
                                   data={"model": "whisper-large-v3", "response_format": "verbose_json"}, timeout=120)
                    if r.status_code in (401, 403, 429):
                        self._mark("groq", key, exhausted=True)
                        continue
                    r.raise_for_status()
                    self._mark("groq", key)
                    j = r.json()
                    out.append({"text": j.get("text", "").strip(), "lang": j.get("language", ""),
                                "confidence": None, "engine": "cloud:groq-whisper-large-v3"})
                    break
                else:
                    raise CloudQuotaLow("All free cloud keys are used up for today.")
            return out
        raise CloudQuotaLow("All free cloud keys are used up for today.")


# ------------------------------------------------------------------ translation (local Ollama)
def translate(text: str, target: str, s: dict) -> str:
    prompt = (f"Translate the following text into {target}. Keep names as they are. "
              f"Output only the translation.\n\n{text}")
    r = httpx.post(f"{s['ollama_url']}/api/generate",
                   json={"model": s["translate_model"], "prompt": prompt, "stream": False,
                         "options": {"temperature": 0}}, timeout=300)
    r.raise_for_status()
    return r.json().get("response", "").strip()


# ------------------------------------------------------------------ full pipeline
def process(db, rid: str, rec_dir: Path, s: dict, keys: dict, progress=lambda m: None, force_cloud=False) -> dict:
    audio, tmap = load_speech(rec_dir)
    if not len(audio):
        db.x("DELETE FROM segments WHERE rec_id=?", (rid,))
        return {"segments": 0, "note": "no speech found"}
    progress("Separating speakers")
    turns = diarize(audio, float(s.get("diarization_threshold", 0.5)))

    turns, fixed = _call_sides(db, rec_dir, turns, tmap, s)
    progress("Recognising voices")
    labels = _assign_speakers(db, rid, audio, turns, float(s.get("voiceprint_match", 0.65)), fixed=fixed)

    clips = [audio[int(a * SR):int(b * SR)] for a, b, _ in turns]
    results: list[dict] = [{}] * len(clips)
    cloud_idx = list(range(len(clips))) if force_cloud else []
    if not force_cloud:
        progress(f"Transcribing {len(clips)} parts offline")
        asr = get_whisper(s["asr_model"])
        res = asr.transcribe(clips)
        for i, r in enumerate(res):
            r["engine"] = "offline:whisper-large-v3-turbo"
            results[i] = r
            low = r["confidence"] < float(s.get("low_confidence", 0.6))
            if low or r["lang"] in INDIC_LANGS:
                cloud_idx.append(i)
    note = ""
    if cloud_idx and (s.get("cloud_fallback", True) or force_cloud):
        progress(f"Checking {len(cloud_idx)} uncertain parts with the cloud")
        cloud = Cloud(db, keys, s)
        try:
            cres = cloud.transcribe([clips[i] for i in cloud_idx])
            for i, r in zip(cloud_idx, cres):
                if r.get("text") or not results[i]:
                    if results[i]:
                        r["offline_text"] = results[i].get("text", "")
                        r["offline_confidence"] = results[i].get("confidence")
                    results[i] = r
            note = cloud.warning
        except CloudQuotaLow as e:
            note = f"{e} {len(cloud_idx)} uncertain parts kept from the offline engine; use 'Re-check with cloud' later."
        except Exception as e:
            if not force_cloud:
                raise
            note = f"The cloud could not be reached ({str(e)[:120]}); the offline engine was used."
    if force_cloud:  # night batch with the cloud: any part the cloud did not give back is done offline
        todo = [i for i, r in enumerate(results) if not r]
        if todo:
            progress(f"Transcribing {len(todo)} parts offline (the cloud did not return them)")
            for i, r in zip(todo, get_whisper(s["asr_model"]).transcribe([clips[i] for i in todo])):
                r["engine"] = "offline:whisper-large-v3-turbo"
                results[i] = r

    db.x("DELETE FROM segments WHERE rec_id=?", (rid,))
    segs = []
    for (a, b, spk), r in zip(turns, results):
        text = r.get("text", "")
        seg = {"t0": round(a, 2), "t1": round(b, 2), "o0": round(to_original(a, tmap), 2),
               "o1": round(to_original(b, tmap, "end"), 2), "label": labels[spk], "text": text,
               "roman": romanise(text), "lang": r.get("lang", ""), "scripts": scripts_in(text),
               "confidence": r.get("confidence"), "engine": r.get("engine", ""),
               "offline_text": r.get("offline_text")}
        segs.append(seg)
        db.x("INSERT INTO segments(rec_id,t0,t1,o0,o1,label,text,lang,confidence,engine) VALUES(?,?,?,?,?,?,?,?,?,?)",
             (rid, seg["t0"], seg["t1"], seg["o0"], seg["o1"], seg["label"], text, seg["lang"],
              seg["confidence"], seg["engine"]))
    out = rec_dir / "transcript.json"
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps({"id": rid, "segments": segs, "note": note}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out)
    return {"segments": len(segs), "cloud_checked": len(cloud_idx), "note": note}


def _apply(db, rid, key, old_display, new, sid, rec_dir: Path):
    db.x("UPDATE rec_speakers SET name=?, speaker_id=?, guess=NULL WHERE rec_id=? AND label=?", (new, sid, rid, key))
    db.x("UPDATE segments SET label=? WHERE rec_id=? AND label=?", (new, rid, old_display))
    t = rec_dir / "transcript.json"
    if t.exists():
        j = json.loads(t.read_text(encoding="utf-8"))
        for sg in j["segments"]:
            if sg["label"] == old_display:
                sg["label"] = new
        t.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")


def reidentify(db, rid: str, rec_dir: Path, s: dict) -> int:
    """Re-runs speaker separation and voice matching only, and relabels the existing transcript lines.
    Names the owner gave in this recording are kept. No transcription is repeated."""
    audio, tmap = load_speech(rec_dir)
    if not len(audio):
        return 0
    turns = diarize(audio, float(s.get("diarization_threshold", 0.5)))
    turns, fixed = _call_sides(db, rec_dir, turns, tmap, s)
    labels = _assign_speakers(db, rid, audio, turns, float(s.get("voiceprint_match", 0.65)), fixed=fixed)
    return voices.relabel(db, rid, rec_dir, turns, labels)


def merge_people(db, src: str, dst: str):
    """Two names for one person (e.g. 'Avin' and 'Avin Iyengar'): move everything to `dst`."""
    a = db.q("SELECT id FROM speakers WHERE name=?", (src,))
    if not a:
        raise KeyError(src)
    to = db.speaker_id(dst)
    db.x("UPDATE voice_samples SET speaker_id=? WHERE speaker_id=?", (to, a[0]["id"]))
    db.x("UPDATE rec_speakers SET speaker_id=?, name=? WHERE speaker_id=?", (to, dst, a[0]["id"]))
    db.x("UPDATE segments SET label=? WHERE label=?", (dst, src))
    for r in db.q("SELECT path FROM recordings"):
        t = Path(r["path"]) / "transcript.json"
        if t.exists():
            j = json.loads(t.read_text(encoding="utf-8"))
            if any(sg["label"] == src for sg in j["segments"]):
                for sg in j["segments"]:
                    if sg["label"] == src:
                        sg["label"] = dst
                t.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
    db.x("DELETE FROM speakers WHERE id=?", (a[0]["id"],))


from . import voices  # noqa: E402  (voices uses embed/diarize from this module)


def _call_sides(db, rec_dir: Path, turns, tmap, s):
    """In a call recording, your microphone side is labelled with your name without any guessing."""
    chan = rec_dir / "channels.npy"
    if not chan.exists():
        return turns, {}
    return voices.call_turns(turns, tmap, np.load(chan)), {-1: voices.owner_name(db, s)}


def _assign_speakers(*a, **k):
    return voices.assign_speakers(*a, **k)


def match_person(*a, **k):
    return voices.match_person(*a, **k)


def name_speaker(*a, **k):
    return voices.name_speaker(*a, **k)
