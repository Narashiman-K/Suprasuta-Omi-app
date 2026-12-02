"""End-to-end check without the pendant: two synthetic Windows voices -> Opus -> archive ->
MP3s + silence removal -> speaker separation -> offline transcription. Uses a separate test data folder."""
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from omirec import config  # noqa: E402

config.DATA = config.RUNTIME / "smoke-data"
config.RECORDINGS = config.DATA / "recordings"
config.DB_PATH = config.DATA / "smoke.sqlite3"
config.ensure_dirs()

from omirec import archive, audio, speech  # noqa: E402
from omirec.db import DB  # noqa: E402
from omirec.oggopus import read_ogg_packets  # noqa: E402

LINES = [
    ("David", "Good morning. Shall we review the project plan for the recorder app today?"),
    ("Zira", "Yes, let us start with the Bluetooth connection and the offline storage sync."),
    ("David", "The original audio must never be changed. We keep it exactly as the pendant sends it."),
    ("Zira", "Agreed. After that we can test speaker separation and the transcripts."),
]

tmp = Path(tempfile.mkdtemp(dir=config.RUNTIME / "tmp"))
wavs = []
for i, (voice, text) in enumerate(LINES):
    out = tmp / f"{i}.wav"
    ps = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          f"$v=$s.GetInstalledVoices()|%{{$_.VoiceInfo.Name}}|?{{$_ -like '*{voice}*'}}|select -First 1; if($v){{$s.SelectVoice($v)}}; "
          f"$s.SetOutputToWaveFile('{out}'); $s.Speak('{text}'); $s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
    wavs.append(out)
# speech, 2 s pauses, and one 20 s silence in the middle
ff = config.ffmpeg_path()
lst = tmp / "list.txt"
sil2, sil20 = tmp / "s2.wav", tmp / "s20.wav"
for p, d in ((sil2, 2), (sil20, 20)):
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono", "-t", str(d), str(p)], check=True)
order = [wavs[0], sil2, wavs[1], sil20, wavs[2], sil2, wavs[3]]
lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in order))
conv = tmp / "conv.ogg"
subprocess.run([ff, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-ar", "16000", "-ac", "1",
                "-c:a", "libopus", "-frame_duration", "20", "-b:a", "32k", str(conv)], check=True)
with open(conv, "rb") as f:
    packets = list(read_ogg_packets(f))[2:]

db = DB()
w = archive.RecordingWriter("smoke", 21, {"model": "synthetic"})
for p in packets:
    w.raw(archive.KIND_LIVE, b"\x00\x00\x00" + p)
    w.frame(p)
meta = w.close()
ok, why = archive.verify_playable(w.dir / "original.ogg", meta["duration_s"])
print("archive:", meta["frames"], "frames,", meta["duration_s"], "s, playable:", ok, why)
db.add_recording(meta, str(w.dir))

t = time.time()
info = audio.prepare(w.dir, config.load_settings())
print("prepare:", info, f"{time.time() - t:.1f}s")
s = config.load_settings()
s["cloud_fallback"] = False
t = time.time()
res = speech.process(db, meta["id"], w.dir, s, {}, progress=print)
print("process:", res, f"{time.time() - t:.1f}s")
import json  # noqa: E402
for sg in json.loads((w.dir / "transcript.json").read_text(encoding="utf-8"))["segments"]:
    print(f"[{sg['o0']:6.1f}s] {sg['label']:10} ({sg['lang']}, {sg['confidence']}) {sg['text']}")
print("files:", sorted(p.name for p in w.dir.iterdir()))
