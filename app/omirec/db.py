"""SQLite store for recordings, transcript segments, speakers, voiceprints and jobs."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta

import numpy as np

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings(
  id TEXT PRIMARY KEY, path TEXT, source TEXT, started TEXT, duration_s REAL,
  speech_s REAL, status TEXT, verified INTEGER DEFAULT 0, note TEXT);
CREATE TABLE IF NOT EXISTS segments(
  id INTEGER PRIMARY KEY, rec_id TEXT, t0 REAL, t1 REAL, o0 REAL, o1 REAL,
  label TEXT, text TEXT, lang TEXT, confidence REAL, engine TEXT, translation TEXT);
CREATE TABLE IF NOT EXISTS speakers(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS voiceprints(speaker_id INTEGER, emb BLOB, n INTEGER);
CREATE TABLE IF NOT EXISTS rec_speakers(
  rec_id TEXT, label TEXT, speaker_id INTEGER, score REAL, sample_t0 REAL, sample_t1 REAL, emb BLOB,
  PRIMARY KEY(rec_id, label));
CREATE TABLE IF NOT EXISTS voice_samples(id INTEGER PRIMARY KEY, speaker_id INTEGER, emb BLOB, rec_id TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS voice_confirmed(rec_id TEXT, name TEXT, PRIMARY KEY(rec_id, name));
CREATE TABLE IF NOT EXISTS voice_not(id INTEGER PRIMARY KEY, speaker_id INTEGER, emb BLOB);
CREATE TABLE IF NOT EXISTS ring_seen(k TEXT PRIMARY KEY, rec_id TEXT);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, rec_id TEXT, kind TEXT, status TEXT, run_after TEXT,
  attempts INTEGER DEFAULT 0, error TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS merged(
  id TEXT PRIMARY KEY, day TEXT, kind TEXT, fmt TEXT, path TEXT UNIQUE, parts TEXT,
  started TEXT, ended TEXT, duration_s REAL, created TEXT);
CREATE TABLE IF NOT EXISTS key_usage(provider TEXT, key_tail TEXT, day TEXT, calls INTEGER, exhausted INTEGER,
  PRIMARY KEY(provider, key_tail, day));
"""


class DB:
    def __init__(self, path=None):
        config.ensure_dirs()
        self.lock = threading.RLock()
        self.c = sqlite3.connect(str(path or config.DB_PATH), check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)
        try:  # "Transcribe now" goes ahead of overnight work (2026122.0)
            self.c.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        for col in ("t0 REAL", "t1 REAL"):  # where the sample is, to play it back (2026122.0)
            try:
                self.c.execute(f"ALTER TABLE voice_samples ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        for col in ("name TEXT", "guess TEXT", "dur REAL", "purity REAL", "wins BLOB", "ign INTEGER DEFAULT 0"):  # added in 1.2 and 2026122.0
            try:
                self.c.execute(f"ALTER TABLE rec_speakers ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        self.c.commit()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return cur.lastrowid

    # recordings
    def add_recording(self, meta: dict, path: str, status="captured"):
        self.x("INSERT OR REPLACE INTO recordings(id,path,source,started,duration_s,status) VALUES(?,?,?,?,?,?)",
               (meta["id"], path, meta["source"], meta["started"], meta["duration_s"], status))

    def set_status(self, rid, status, note=None):
        self.x("UPDATE recordings SET status=?, note=COALESCE(?,note) WHERE id=?", (status, note, rid))

    # jobs
    def enqueue(self, rid, kind, run_after: datetime, priority: int = 0):
        self.x("DELETE FROM jobs WHERE rec_id=? AND kind=? AND status='queued'", (rid, kind))
        self.x("INSERT INTO jobs(rec_id,kind,status,run_after,updated,priority) VALUES(?,?,?,?,?,?)",
               (rid, kind, "queued", run_after.isoformat(), datetime.now().isoformat(), priority))

    def due_jobs(self):
        """Jobs ready to run: ones asked for now first, then the oldest."""
        return self.q("SELECT * FROM jobs WHERE status='queued' AND run_after<=? "
                      "ORDER BY COALESCE(priority,0) DESC, run_after, id", (datetime.now().isoformat(),))

    def retry_later(self, jid, error, minutes=10):
        """Same job row again later (attempts kept), so a failing job cannot multiply."""
        self.x("UPDATE jobs SET status='queued', error=?, attempts=attempts+1, run_after=?, updated=? WHERE id=?",
               (error, (datetime.now() + timedelta(minutes=minutes)).isoformat(), datetime.now().isoformat(), jid))

    def job_done(self, jid, status, error=None):
        self.x("UPDATE jobs SET status=?, error=?, attempts=attempts+1, updated=? WHERE id=?",
               (status, error, datetime.now().isoformat(), jid))

    # speakers
    def speaker_id(self, name: str) -> int:
        r = self.q("SELECT id FROM speakers WHERE name=?", (name,))
        return r[0]["id"] if r else self.x("INSERT INTO speakers(name) VALUES(?)", (name,))

    def voiceprints(self):
        rows = self.q("SELECT v.speaker_id, v.emb, v.n, s.name FROM voiceprints v JOIN speakers s ON s.id=v.speaker_id")
        return [(r["speaker_id"], r["name"], np.frombuffer(r["emb"], dtype=np.float32), r["n"]) for r in rows]

    def add_voiceprint(self, sid: int, emb: np.ndarray):
        emb = (emb / (np.linalg.norm(emb) + 1e-9)).astype(np.float32)
        r = self.q("SELECT emb, n FROM voiceprints WHERE speaker_id=?", (sid,))
        if r:
            old, n = np.frombuffer(r[0]["emb"], dtype=np.float32), r[0]["n"]
            new = (old * n + emb) / (n + 1)
            new /= np.linalg.norm(new) + 1e-9
            self.x("UPDATE voiceprints SET emb=?, n=? WHERE speaker_id=?", (new.astype(np.float32).tobytes(), n + 1, sid))
        else:
            self.x("INSERT INTO voiceprints(speaker_id,emb,n) VALUES(?,?,1)", (sid, emb.tobytes()))

    def add_sample(self, sid: int, emb: np.ndarray, rec_id: str = "", keep: int = 40, span=None):
        emb = (emb / (np.linalg.norm(emb) + 1e-9)).astype(np.float32)
        t0, t1 = span or (None, None)
        self.x("INSERT INTO voice_samples(speaker_id,emb,rec_id,created,t0,t1) VALUES(?,?,?,?,?,?)",
               (sid, emb.tobytes(), rec_id, datetime.now().isoformat(), t0, t1))
        self.x("DELETE FROM voice_samples WHERE speaker_id=? AND id NOT IN "
               "(SELECT id FROM voice_samples WHERE speaker_id=? ORDER BY id DESC LIMIT ?)", (sid, sid, keep))

    def samples(self) -> dict[int, tuple[str, list[np.ndarray]]]:
        out: dict = {}
        for r in self.q("SELECT v.speaker_id, v.emb, s.name FROM voice_samples v JOIN speakers s ON s.id=v.speaker_id"):
            out.setdefault(r["speaker_id"], (r["name"], []))[1].append(np.frombuffer(r["emb"], dtype=np.float32))
        return out

    def to_json(self, rows):
        return json.loads(json.dumps(rows, default=str))
