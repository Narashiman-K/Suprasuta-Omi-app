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
        self.pool = None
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
                if self.pool is not None and time.time() - idle_since > 600:
                    self.pool.shutdown()  # idle for 10 minutes: free the memory the speech models use
                    self.pool = None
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
        """Hands the job to a child process and relays its progress messages."""
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor
        if self.pool is None:
            self.pool = ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn"))
            self.q = mp.Manager().Queue()
        fut = self.pool.submit(_child, j, rec, self.sref(), self.keys, self.q)
        while not fut.done():
            try:
                m = self.q.get(timeout=0.5)
            except Exception:
                continue
            if m.startswith("__cloud__"):
                self.cloud_warning = m[9:]
            else:
                self._progress(m)
        fut.result()  # re-raises a failure from the child



def _child(j, rec, s, keys, q):
    from .db import DB
    import logging
    logging.basicConfig(level=logging.WARNING)
    execute(DB(), j, rec, s, keys, lambda m: q.put(m))


def _during_call(db, rec) -> bool:
    """A pendant recording made while a call was being recorded: the call recording is the better copy."""
    a = datetime.fromisoformat(rec["started"]).timestamp()
    b = a + float(rec["duration_s"] or 0)
    if b <= a:
        return False
    cover = 0.0
    for c in db.q("SELECT started, duration_s FROM recordings WHERE source LIKE 'call-%'"):
        ca = datetime.fromisoformat(c["started"]).timestamp()
        cover += max(0.0, min(b, ca + float(c["duration_s"] or 0)) - max(a, ca))
    return cover >= 0.8 * (b - a)


def execute(db, j, rec, s, keys, progress):
    """Runs one job. Called inside a separate process so heavy work never blocks recording or the page."""
    d, rid = Path(rec["path"]), rec["id"]
    if j["kind"] == "prepare":
        progress(f"{rid}: making MP3s and removing silence")
        info = audio.prepare(d, s)
        m = read_meta(d)
        m.update(info)
        write_meta(d, m)
        db.x("UPDATE recordings SET speech_s=?, status='ready' WHERE id=?", (info["speech_s"], rid))
        if (d / "transcript.json").exists():  # re-made audio copies only; keep the transcript
            db.set_status(rid, "transcribed")
            return
        if not rec["source"].startswith("call-") and _during_call(db, rec):
            db.set_status(rid, "during a call (kept, not transcribed)")
            return
        if info["speech_s"] < 0.5:  # nothing said: keep the audio, skip transcription
            db.set_status(rid, "no speech")
            return
        when = datetime.now() if s.get("default_processing") == "now" else next_overnight(s.get("overnight_hour", 1))
        db.enqueue(rid, "transcribe", when)
        db.set_status(rid, "queued for transcription")
    elif j["kind"] in ("transcribe", "cloud"):
        db.set_status(rid, "transcribing")
        r = speech.process(db, rid, d, s, keys, lambda m: progress(f"{rid}: {m}"),
                           force_cloud=j["kind"] == "cloud")
        progress("__cloud__" + r.get("note", ""))
        db.set_status(rid, "transcribed", r.get("note") or None)
    elif j["kind"] == "voices":
        progress(f"{rid}: recognising voices")
        speech.reidentify(db, rid, d, s)
    elif j["kind"].startswith("mom:"):
        import json
        from . import summary
        _, engine, language = j["kind"].split(":", 2)
        progress(f"{rid}: writing minutes of meeting")
        t = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
        labels = db.q("SELECT label FROM segments WHERE rec_id=? ORDER BY t0", (rid,))
        for sg, row in zip(t["segments"], labels):
            sg["label"] = row["label"]
        out = summary.make_mom(rec, t["segments"], s, keys, engine, language)
        (d / "mom.json").write_text(json.dumps(out["json"], ensure_ascii=False, indent=1), encoding="utf-8")
        (d / "mom.md").write_text(out["markdown"], encoding="utf-8")
    elif j["kind"].startswith("translate:"):
        target = j["kind"].split(":", 1)[1]
        segs = db.q("SELECT id,text,lang FROM segments WHERE rec_id=?", (rid,))
        for n, sg in enumerate(segs, 1):
            progress(f"{rid}: translating {n}/{len(segs)}")
            if sg["text"] and not (target.lower() == "english" and sg["lang"] == "en"):
                from . import ai
                t, _ = ai.generate(f"Translate the following text into {target}. Keep names as they are. "
                                   f"Output only the translation.\n\n{sg['text']}", s, keys)
                t = t.strip()
            else:
                t = sg["text"]
            db.x("UPDATE segments SET translation=? WHERE id=?", (t, sg["id"]))
