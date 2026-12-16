"""ffmpeg helpers, MP3 review copies and silence removal (Silero VAD via sherpa-onnx)."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

import numpy as np

from . import config

SR = 16000
log = logging.getLogger("omirec.audio")
# Clean-up chain for listening copies only (the original is never changed):
# cut rumble below 70 Hz, neural speech denoise (RNNoise), remove steady hiss/hum, even out loudness.
# aformat=s16 before speechnorm: denoising a near-silent signal leaves tiny float values that made speechnorm run
# for hours (found on silent call tracks, 3 Dec 2026); rounding to 16-bit first fixes it with no audible change
CLEAN = "highpass=f=70,arnndn=m=rnnoise-sh.rnnn:mix=0.85,afftdn=nf=-30,aformat=sample_fmts=s16,speechnorm=e=3:r=0.0005:l=1"


def _af(clean: bool) -> list[str]:
    return ["-af", CLEAN] if clean and (config.MODELS / "rnnoise-sh.rnnn").exists() else []


def mp3_from_file(src: Path, dst: Path, bitrate="64k", clean=False):
    tmp = dst.with_suffix(".part.mp3")
    subprocess.run([config.ffmpeg_path(), "-v", "error", "-y", "-i", str(src), "-ac", "1", *_af(clean),
                    "-codec:a", "libmp3lame", "-b:a", bitrate, str(tmp)], check=True, cwd=str(config.MODELS))
    tmp.replace(dst)


def mp3_from_pcm(samples: np.ndarray, dst: Path, bitrate="64k", clean=False):
    tmp = dst.with_suffix(".part.mp3")
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
    subprocess.run([config.ffmpeg_path(), "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", "1",
                    "-i", "-", *_af(clean), "-codec:a", "libmp3lame", "-b:a", bitrate, str(tmp)],
                   input=pcm, check=True, cwd=str(config.MODELS))
    tmp.replace(dst)


def wav_bytes(samples: np.ndarray) -> bytes:
    import io
    import wave
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return b.getvalue()


def stream_pcm(src: Path, chunk_s: float = 30.0):
    """Yields float32 16 kHz mono chunks without loading the whole file."""
    p = subprocess.Popen([config.ffmpeg_path(), "-v", "error", "-i", str(src), "-f", "s16le",
                          "-ac", "1", "-ar", str(SR), "-"], stdout=subprocess.PIPE)
    n = int(chunk_s * SR) * 2
    try:
        while True:
            b = p.stdout.read(n)
            if not b:
                break
            yield np.frombuffer(b[: len(b) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
    finally:
        p.stdout.close()
        p.wait()


def remove_silence(src: Path, s: dict) -> tuple[np.ndarray, list[list[float]], float]:
    """Returns (speech-only samples, time map [[trim_start, orig_start, dur], ...], original seconds)."""
    import sherpa_onnx

    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(config.MODELS / "silero_vad.onnx")
    cfg.silero_vad.threshold = float(s.get("vad_threshold", 0.5))
    cfg.silero_vad.min_silence_duration = float(s.get("min_silence_s", 1.0))
    cfg.silero_vad.min_speech_duration = 0.25
    cfg.silero_vad.max_speech_duration = 60.0
    cfg.sample_rate = SR
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=120)
    win = cfg.silero_vad.window_size
    pieces, tmap = [], []
    trim_pos = 0
    total = 0
    buf = np.zeros(0, dtype=np.float32)

    def drain():
        nonlocal trim_pos
        while not vad.empty():
            seg = vad.front
            smp = np.asarray(seg.samples, dtype=np.float32)
            tmap.append([trim_pos / SR, seg.start / SR, len(smp) / SR])
            pieces.append(smp)
            trim_pos += len(smp)
            vad.pop()

    for chunk in stream_pcm(src):
        total += len(chunk)
        buf = np.concatenate([buf, chunk])
        k = len(buf) // win * win
        for i in range(0, k, win):
            vad.accept_waveform(buf[i:i + win])
        buf = buf[k:]
        drain()
    if len(buf):
        vad.accept_waveform(np.pad(buf, (0, win - len(buf))))
    vad.flush()
    drain()
    speech = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
    return speech, tmap, total / SR


def to_original(t: float, tmap: list[list[float]], edge: str = "start", snap: float = 0.35) -> float:
    """Maps a time on the speech-only timeline back to the original recording.

    A start time within `snap` seconds of the end of one speech part belongs to the next
    part (speaker turns are often detected a moment before a cut point); end times the reverse.
    """
    if not tmap:
        return t
    for i, (ts, os_, d) in enumerate(tmap):
        if ts - 1e-6 <= t <= ts + d + 1e-6:
            if edge == "start" and i + 1 < len(tmap) and ts + d - t < snap:
                return tmap[i + 1][1]
            if edge == "end" and i > 0 and t - ts < snap:
                return tmap[i - 1][1] + tmap[i - 1][2]
            return os_ + (t - ts)
    return tmap[-1][1] + tmap[-1][2]


def clean_to_file(src: Path, dst: Path) -> bool:
    """Noise-cleaned 16 kHz mono PCM written to a file (streams; fine for 8-hour recordings).
    Returns False, and leaves nothing behind, if the clean-up fails for any reason."""
    try:
        p = subprocess.run([config.ffmpeg_path(), "-nostdin", "-v", "error", "-y", "-i", str(src), "-ac", "1", "-ar", str(SR),
                            "-af", CLEAN, "-f", "s16le", str(dst)], cwd=str(config.MODELS),
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=3600)
        if p.returncode == 0 and dst.exists() and dst.stat().st_size > 0:
            return True
        log.warning("noise clean-up failed (%s): %s", p.returncode, p.stderr[:300])
    except Exception as e:
        log.warning("noise clean-up failed: %s", e)
    dst.unlink(missing_ok=True)
    return False


def prepare(rec_dir: Path, s: dict) -> dict:
    """Review MP3s (noise-cleaned when enabled) plus speech-only audio and its time map. Safe to re-run.
    The speech-only audio used for transcription always comes from the untouched original."""
    ogg = rec_dir / "original.ogg"
    if (rec_dir / "mix.ogg").exists():  # a call: the one clear track made from both sides
        ogg = rec_dir / "mix.ogg"
    elif (rec_dir / "original.flac").exists():  # a lossless call: make that track now, for this step only
        ogg = rec_dir / "mix.tmp.wav"
        m = json.loads((rec_dir / "meta.json").read_text(encoding="utf-8"))
        g = (1.0, 1.0) if m.get("levels_note") else (float(m.get("gain_you", 1.0)), float(m.get("gain_others", 1.0)))
        write_call_mix(rec_dir / "original.flac", np.load(rec_dir / "channels.npy"), ogg, g)  # newer calls are already level-corrected
    try:
        return _prepare(rec_dir, ogg, s)
    finally:
        if ogg.name == "mix.tmp.wav":
            ogg.unlink(missing_ok=True)


def side_mix(L: np.ndarray, R: np.ndarray, sr: int, eL=None, eR=None, step: float = 0.05,
             gL: float = 1.0, gR: float = 1.0) -> np.ndarray:
    """Calls: one clear track from both sides. Each 50 ms leans to whichever side is louder (smoothed), so an
    echo of the other people in your microphone does not double their voices."""
    f = int(sr * step)
    if eL is None:
        m = len(L) // f
        a = L[:m * f].astype(np.float32).reshape(m, f)
        b = R[:m * f].astype(np.float32).reshape(m, f)
        eL, eR = np.sqrt((a ** 2).mean(1)), np.sqrt((b ** 2).mean(1))
    eL, eR = np.asarray(eL, np.float32), np.asarray(eR, np.float32)
    w = eR / (eL + eR + 1e-6)
    w = np.convolve(w, np.ones(5) / 5, mode="same")
    w = np.repeat(w, f)
    n = len(L)
    w = np.concatenate([w, np.full(max(0, n - len(w)), w[-1] if len(w) else 0.5)])[:n]
    return (1 - w) * L.astype(np.float32) * gL + w * R.astype(np.float32) * gR


def write_call_mix(src: Path, chan: np.ndarray, out: Path, gains=(1.0, 1.0)):
    b = subprocess.run([config.ffmpeg_path(), "-v", "error", "-i", str(src), "-f", "s16le", "-ac", "2", "-ar", str(SR), "-"],
                       capture_output=True, check=True).stdout
    st = np.frombuffer(b, dtype="<i2").reshape(-1, 2)
    chan = chan.astype(np.float32)
    mix = side_mix(st[:, 0], st[:, 1], SR, chan[0], chan[1], 0.05, *gains)
    import wave
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.clip(mix, -32768, 32767).astype("<i2").tobytes())


def _prepare(rec_dir: Path, ogg: Path, s: dict) -> dict:
    br = s.get("mp3_bitrate", "64k")
    speech, tmap, orig_s = remove_silence(ogg, s)
    np.save(rec_dir / "speech-only.npy", (np.clip(speech, -1, 1) * 32767).astype("<i2"))
    (rec_dir / "speech-map.json").write_text(json.dumps(tmap), encoding="utf-8")
    clean = rec_dir / "clean.tmp.s16le"
    cleaned = s.get("clean_audio", True) and (config.MODELS / "rnnoise-sh.rnnn").exists() and clean_to_file(ogg, clean)
    try:
        if cleaned:
            pcm = np.memmap(clean, dtype="<i2", mode="r")
            if s.get("keep_full_mp3", True):
                mp3_from_pcm(np.asarray(pcm, dtype=np.float32) / 32768.0, rec_dir / "review-full.mp3", br)
            parts = [np.asarray(pcm[int(o * SR):int((o + d) * SR)], dtype=np.float32) / 32768.0 for _t, o, d in tmap]
            if parts:
                mp3_from_pcm(np.concatenate(parts), rec_dir / "review-trimmed.mp3", br)
            del pcm
        else:
            if s.get("keep_full_mp3", True):
                mp3_from_file(ogg, rec_dir / "review-full.mp3", br)
            if len(speech):
                mp3_from_pcm(speech, rec_dir / "review-trimmed.mp3", br)
    finally:
        clean.unlink(missing_ok=True)
    return {"original_s": round(orig_s, 2), "speech_s": round(len(speech) / SR, 2), "speech_parts": len(tmap),
            "noise_cleaned": bool(cleaned)}


def load_speech(rec_dir: Path) -> tuple[np.ndarray, list]:
    a = np.load(rec_dir / "speech-only.npy").astype(np.float32) / 32768.0
    tmap = json.loads((rec_dir / "speech-map.json").read_text(encoding="utf-8"))
    return a, tmap
