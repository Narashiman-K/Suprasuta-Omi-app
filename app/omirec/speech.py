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

    progress("Recognising voices")
    labels = _assign_speakers(db, rid, audio, turns, float(s.get("voiceprint_match", 0.62)))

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


MERGE_SAME = 0.80   # only near-identical voices in one recording are merged (different people can score ~0.7)
MIN_ASK_S = 3.0     # voices with less speech than this are not put in "Who is this?"


MARGIN = 0.08       # the best person must beat the next one by this much to be named automatically


def match_person(db, e: np.ndarray, match: float | None = None) -> tuple[int | None, str | None, float]:
    """Best known person for a voice: mean of that person's three closest saved samples.
    With `match`, returns no person unless the score passes it AND clearly beats the runner-up."""
    scores = []
    for sid, (name, embs) in db.samples().items():
        sims = sorted((float(e @ x) for x in embs), reverse=True)[:3]
        scores.append((float(np.mean(sims)) if sims else -1.0, sid, name))
    if not scores:
        return None, None, -1.0
    scores.sort(reverse=True)
    sc, sid, name = scores[0]
    second = scores[1][0] if len(scores) > 1 else -1.0
    if match is not None and (sc < match or sc - second < MARGIN):
        return None, name, sc  # not sure: keep the name only as a suggestion
    return sid, name, sc


def _assign_speakers(db, rid, audio, turns, match: float) -> dict[int, str]:
    clusters = sorted({t[2] for t in turns})
    info = {}
    for spk in clusters:
        mine = sorted([t for t in turns if t[2] == spk], key=lambda t: t[1] - t[0], reverse=True)
        sample = np.concatenate([audio[int(a * SR):int(b * SR)] for a, b, _ in mine[:3]])[: 20 * SR]
        info[spk] = {"emb": embed(sample), "dur": sum(b - a for a, b, _ in mine), "longest": mine[0]}
    # the same person split into two "speakers" inside one recording: merge them
    root = {c: c for c in clusters}
    order = sorted(clusters, key=lambda c: -info[c]["dur"])
    for i, a in enumerate(order):
        for b in order[i + 1:]:
            if root[b] == b and root[a] == a and float(info[a]["emb"] @ info[b]["emb"]) >= MERGE_SAME:
                root[b] = a
    labels: dict[int, str] = {}
    db.x("DELETE FROM rec_speakers WHERE rec_id=?", (rid,))
    n = 0
    for spk in order:
        if root[spk] != spk:
            continue
        n += 1
        members = [c for c in clusters if root[c] == spk]
        dur = sum(info[c]["dur"] for c in members)
        e = info[spk]["emb"]
        sid, name, score = match_person(db, e, match)
        key = f"Speaker {n}"
        if sid is not None and score >= match:
            display = name
            if score >= match + 0.15 and dur >= MIN_ASK_S:
                db.add_sample(sid, e, rid)  # learn this voice a little more each time
        else:
            display, sid = key, None
        guess = name if (sid is None and name and score >= match - 0.2) else None
        lo = info[spk]["longest"]
        db.x("INSERT INTO rec_speakers(rec_id,label,name,speaker_id,score,guess,dur,sample_t0,sample_t1,emb) "
             "VALUES(?,?,?,?,?,?,?,?,?,?)",
             (rid, key, display if sid else None, sid, round(score, 3), guess, round(dur, 1),
              lo[0], min(lo[1], lo[0] + 8), e.tobytes()))
        for c in members:
            labels[c] = display
    return labels


def name_speaker(db, rid: str, label: str, name: str, rec_dir: Path, match: float = 0.65):
    """Owner names a voice. The same name may be given to several voices (they all become that person);
    the voice is saved as a sample, then every other unnamed voice is checked again."""
    name = name.strip()
    sid = db.speaker_id(name)
    row = db.q("SELECT name, emb FROM rec_speakers WHERE rec_id=? AND label=?", (rid, label))
    if not row:
        raise KeyError("unknown voice")
    db.add_sample(sid, np.frombuffer(row[0]["emb"], dtype=np.float32), rid)
    _apply(db, rid, label, row[0]["name"] or label, name, sid, rec_dir)
    for r in db.q("SELECT rec_id, label, emb FROM rec_speakers WHERE speaker_id IS NULL"):
        s_id, s_name, sc = match_person(db, np.frombuffer(r["emb"], dtype=np.float32), match)
        if s_id is not None and sc >= match:
            rec = db.q("SELECT path FROM recordings WHERE id=?", (r["rec_id"],))
            if rec:
                _apply(db, r["rec_id"], r["label"], r["label"], s_name, s_id, Path(rec[0]["path"]))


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
    """Re-runs speaker separation and voice matching only, and relabels the existing transcript lines
    (each line takes the voice it overlaps most). No transcription is repeated."""
    audio, _ = load_speech(rec_dir)
    if not len(audio):
        return 0
    turns = diarize(audio, float(s.get("diarization_threshold", 0.5)))
    labels = _assign_speakers(db, rid, audio, turns, float(s.get("voiceprint_match", 0.5)))

    def who(a, b):
        best, ov = None, 0.0
        for ta, tb, spk in turns:
            o = min(b, tb) - max(a, ta)
            if o > ov:
                best, ov = spk, o
        return labels.get(best, "Speaker ?") if best is not None else "Speaker ?"
    rows = db.q("SELECT id, t0, t1 FROM segments WHERE rec_id=?", (rid,))
    for r in rows:
        db.x("UPDATE segments SET label=? WHERE id=?", (who(r["t0"], r["t1"]), r["id"]))
    t = rec_dir / "transcript.json"
    if t.exists():
        j = json.loads(t.read_text(encoding="utf-8"))
        for sg in j["segments"]:
            sg["label"] = who(sg["t0"], sg["t1"])
        t.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(rows)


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
