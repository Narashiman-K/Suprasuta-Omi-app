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
            from . import night
            s = self.sref()
            day = not night.in_window(s)
            jobs = [j for j in self.db.due_jobs()
                    if (self.kinds is None or j["kind"] in self.kinds) and j["kind"] not in self.exclude
                    # during the day, transcription runs only when asked for now
                    and not (day and j["kind"] in night.HEAVY and not (j["priority"] or 0))]
            if self.kinds is None:
                night.stay_awake(bool(jobs) and not day, s)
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
            except Preempted:
                # a "Transcribe now" arrived: this background job waits and runs again afterwards
                self.db.x("UPDATE jobs SET status='queued' WHERE id=?", (j["id"],))
                log.info("job %s paused for a job asked for now", j["id"])
            except Exception as e:
                from concurrent.futures.process import BrokenProcessPool
                crashed = isinstance(e, BrokenProcessPool)
                if crashed:  # the helper process died: never reuse it, start a fresh one for the next job
                    self._drop_pool()
                log.exception("job %s failed%s", j["id"], " (helper process crashed)" if crashed else "")
                why = ("The speech engine stopped unexpectedly on this recording. " if crashed else "") + str(e)[:400]
                if j["attempts"] < 2:  # same row again: at most 3 tries in all
                    self.db.retry_later(j["id"], why, 1 if crashed else 10)
                    self.db.set_status(j["rec_id"], "retrying", why[:300])
                else:
                    self.db.job_done(j["id"], "failed", why)
                    self.db.set_status(j["rec_id"], "error", why[:300])
            self._progress("")

    def _drop_pool(self):
        """Stop the helper process now (a crash, or a job asked for now must start straight away)."""
        p, self.pool = self.pool, None
        if p is not None:
            for proc in list(getattr(p, "_processes", {}).values()):
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                p.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def _run(self, j, rec):
        """Hands the job to a child process and relays its progress messages."""
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor
        if self.pool is None:
            self.pool = ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn"))
            self.q = mp.Manager().Queue()
        fut = self.pool.submit(_child, j, rec, self.sref(), self.keys, self.q)
        last_check = time.time()
        while not fut.done():
            # the slow lane only: a background job steps aside when "Transcribe now" is pressed, and night
            # transcription pauses when the night window ends (it carries on the next night)
            if self.kinds is None and not (j["priority"] or 0) and time.time() - last_check > 2:
                last_check = time.time()
                from . import night
                if j["kind"] in night.HEAVY and not night.in_window(self.sref()):
                    self._drop_pool()
                    raise Preempted()
                if self.db.q("SELECT 1 FROM jobs WHERE status='queued' AND COALESCE(priority,0)>0 AND run_after<=? "
                             "AND kind <> 'prepare' LIMIT 1", (datetime.now().isoformat(),)):
                    self._drop_pool()
                    raise Preempted()
            try:
                m = self.q.get(timeout=0.5)
            except Exception:
                continue
            if m.startswith("__cloud__"):
                self.cloud_warning = m[9:]
            else:
                self._progress(m)
        fut.result()  # re-raises a failure from the child



class Preempted(Exception):
    pass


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
        # transcription waits for the night (or "Transcribe now"); calls can go straight away if chosen
        if rec["source"].startswith("call-") and s.get("call_transcribe_now", False):
            db.enqueue(rid, "transcribe", datetime.now(), priority=1)
            db.set_status(rid, "queued (next)")
        else:
            db.set_status(rid, "ready, transcribes tonight" if s.get("night_auto", True) else "ready")
    elif j["kind"] in ("transcribe", "cloud"):
        db.set_status(rid, "transcribing")
        r = speech.process(db, rid, d, s, keys, lambda m: progress(f"{rid}: {m}"),
                           force_cloud=j["kind"] == "cloud")
        progress("__cloud__" + r.get("note", ""))
        db.set_status(rid, "transcribed", r.get("note") or None)
        try:
            from . import night
            night.write_day_transcript(db, rec["started"][:10])
        except Exception:
            log.exception("day transcript not written")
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
