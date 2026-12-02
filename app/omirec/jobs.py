"""Background job queue: 'prepare' (MP3 + silence removal) runs at once,
'transcribe' runs now or overnight. Jobs survive restarts (stored in SQLite)."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import audio, speech
from .archive import read_meta, write_meta

log = logging.getLogger("omirec.jobs")


def next_overnight(hour: int) -> datetime:
    now = datetime.now()
    t = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


class Worker(threading.Thread):
    def __init__(self, db, settings_ref, keys, on_state, kinds=None, exclude=()):
        super().__init__(daemon=True)
        self.kinds, self.exclude = kinds, exclude
        self.db, self.sref, self.keys, self.on_state = db, settings_ref, keys, on_state
        self.status = ""
        self.cloud_warning = ""
        self.stop = False

    def _progress(self, msg):
        self.status = msg
        self.on_state()

    def run(self):
        # jobs interrupted by a crash or shutdown go back in the queue
        self.db.x("UPDATE jobs SET status='queued' WHERE status='running' AND kind " +
                  ("IN" if self.kinds else "NOT IN") + " (%s)" % ",".join("'%s'" % k for k in (self.kinds or self.exclude)))
        idle_since = time.time()
        while not self.stop:
            jobs = [j for j in self.db.due_jobs()
                    if (self.kinds is None or j["kind"] in self.kinds) and j["kind"] not in self.exclude]
            if not jobs:
                if self.kinds is None and time.time() - idle_since > 600:
                    speech.unload_models()  # free memory when idle
                time.sleep(5)
                continue
            idle_since = time.time()
            j = jobs[0]
            self.db.x("UPDATE jobs SET status='running' WHERE id=?", (j["id"],))
            rec = self.db.q("SELECT * FROM recordings WHERE id=?", (j["rec_id"],))
            try:
                if not rec:
                    raise KeyError("recording missing")
                self._run(j, rec[0])
                self.db.job_done(j["id"], "done")
            except Exception as e:
                log.exception("job %s failed", j["id"])
                self.db.job_done(j["id"], "failed", str(e)[:500])
                self.db.set_status(j["rec_id"], "error", str(e)[:300])
                if j["attempts"] < 2:  # retry later
                    self.db.enqueue(j["rec_id"], j["kind"], datetime.now() + timedelta(minutes=10))
            self._progress("")

    def _run(self, j, rec):
        s, d, rid = self.sref(), Path(rec["path"]), rec["id"]
        if j["kind"] == "prepare":
            self._progress(f"{rid}: making MP3s and removing silence")
            info = audio.prepare(d, s)
            m = read_meta(d)
            m.update(info)
            write_meta(d, m)
            self.db.x("UPDATE recordings SET speech_s=?, status='ready' WHERE id=?", (info["speech_s"], rid))
            if (d / "transcript.json").exists():  # re-made audio copies only; keep the transcript
                self.db.set_status(rid, "transcribed")
                return
            if info["speech_s"] < 0.5:  # nothing said: keep the audio, skip transcription
                self.db.set_status(rid, "no speech")
                return
            when = datetime.now() if s.get("default_processing") == "now" else next_overnight(s.get("overnight_hour", 1))
            self.db.enqueue(rid, "transcribe", when)
            self.db.set_status(rid, "queued for transcription")
        elif j["kind"] in ("transcribe", "cloud"):
            self.db.set_status(rid, "transcribing")
            r = speech.process(self.db, rid, d, s, self.keys, lambda m: self._progress(f"{rid}: {m}"),
                               force_cloud=j["kind"] == "cloud")
            self.cloud_warning = r.get("note", "")
            self.db.set_status(rid, "transcribed", r.get("note") or None)
        elif j["kind"] == "voices":
            self._progress(f"{rid}: recognising voices")
            speech.reidentify(self.db, rid, d, s)
        elif j["kind"].startswith("mom:"):
            import json
            from . import summary
            _, engine, language = j["kind"].split(":", 2)
            self._progress(f"{rid}: writing minutes of meeting")
            t = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
            labels = self.db.q("SELECT label FROM segments WHERE rec_id=? ORDER BY t0", (rid,))
            for sg, row in zip(t["segments"], labels):
                sg["label"] = row["label"]
            out = summary.make_mom(rec, t["segments"], s, self.keys, engine, language)
            (d / "mom.json").write_text(json.dumps(out["json"], ensure_ascii=False, indent=1), encoding="utf-8")
            (d / "mom.md").write_text(out["markdown"], encoding="utf-8")
        elif j["kind"].startswith("translate:"):
            target = j["kind"].split(":", 1)[1]
            segs = self.db.q("SELECT id,text,lang FROM segments WHERE rec_id=?", (rid,))
            for n, sg in enumerate(segs, 1):
                self._progress(f"{rid}: translating {n}/{len(segs)}")
                if sg["text"] and not (target.lower() == "english" and sg["lang"] == "en"):
                    from . import ai
                    t, _ = ai.generate(f"Translate the following text into {target}. Keep names as they are. "
                                       f"Output only the translation.\n\n{sg['text']}", s, self.keys)
                    t = t.strip()
                else:
                    t = sg["text"]
                self.db.x("UPDATE segments SET translation=? WHERE id=?", (t, sg["id"]))
