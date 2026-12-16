"""Night transcription (2026122.0).

Transcription is heavy on this laptop (the offline engine runs at about 7x real time), so it happens at night:
  - between night_start and night_end (default 22:00 to 06:00) every new recording with speech is transcribed
    by itself (night_auto), calls first, then the rest oldest first; recordings can also be scheduled by hand
  - during the day nothing is transcribed unless "Transcribe now" is pressed (that always runs at once)
  - a job still running at night_end pauses and carries on the next night
  - the engine for the night batch is Gemini by default (fast; uses the free keys), with the offline engine as
    the fallback when the cloud is out of quota or unreachable; "offline" keeps everything on the laptop
  - while night work runs on mains power, Windows is kept from sleeping
  - after each transcription the day's combined transcript is rewritten: Merged\\<day> transcript.md
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from . import config
from .archive import day_name

log = logging.getLogger("omirec.night")
HEAVY = ("transcribe", "cloud")


def in_window(s: dict, now: datetime | None = None) -> bool:
    h = (now or datetime.now()).hour
    a, b = int(s.get("night_start", 22)), int(s.get("night_end", 6))
    return (a <= h or h < b) if a > b else (a <= h < b)


def window_start(s: dict, now: datetime | None = None) -> datetime:
    """Now if inside the window, else the next start."""
    now = now or datetime.now()
    if in_window(s, now):
        return now
    t = now.replace(hour=int(s.get("night_start", 22)), minute=0, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


def kind_for(s: dict, keys: dict) -> str:
    """'cloud' (Gemini, offline fallback) when chosen and a key exists, else 'transcribe' (offline)."""
    if s.get("night_engine", "cloud") == "cloud" and (keys.get("gemini") or keys.get("groq")):
        return "cloud"
    return "transcribe"


def _queue(db, r, kind, when, is_call):
    # calls sort first: they get a run_after a minute earlier than the rest
    db.enqueue(r["id"], kind, when - timedelta(minutes=1) if is_call else when)
    db.set_status(r["id"], "queued for tonight")


def schedule(db, ids, s: dict, keys: dict) -> int:
    """Owner's choice: these recordings are transcribed in the next night window."""
    when, kind, n = window_start(s), kind_for(s, keys), 0
    for rid in ids:
        r = db.q("SELECT id, source, speech_s FROM recordings WHERE id=?", (rid,))
        if r and (r[0]["speech_s"] or 0) >= 0.5:
            db.x("DELETE FROM jobs WHERE rec_id=? AND kind IN ('transcribe','cloud') AND status='queued'", (rid,))
            _queue(db, r[0], kind, when, r[0]["source"].startswith("call-"))
            n += 1
    return n


def auto_queue(db, s: dict, keys: dict) -> int:
    """At night: every recording with speech, finished at least 30 minutes ago, not transcribed yet and not
    already waiting, is queued (calls first)."""
    if not s.get("night_auto", True) or not in_window(s):
        return 0
    cutoff = (datetime.now() - timedelta(minutes=30)).isoformat()
    rows = db.q("SELECT r.id, r.source, r.path FROM recordings r WHERE COALESCE(r.speech_s,0) >= 0.5 AND r.started < ? "
                "AND r.status NOT IN ('transcribed','error') AND r.status NOT LIKE 'during a call%' "
                "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.rec_id=r.id AND j.kind IN ('transcribe','cloud') "
                "AND j.status IN ('queued','running'))", (cutoff,))
    n, kind = 0, kind_for(s, keys)
    for r in rows:
        if (Path(r["path"]) / "transcript.json").exists():
            continue
        _queue(db, r, kind, datetime.now(), r["source"].startswith("call-"))
        n += 1
    if n:
        log.info("night: %d recording(s) queued for transcription", n)
    return n


def waiting(db) -> int:
    return db.q("SELECT COUNT(*) n FROM jobs WHERE status='queued' AND kind IN ('transcribe','cloud')")[0]["n"]


_awake = False


def stay_awake(on: bool, s: dict):
    """Keep Windows from sleeping while night work runs, only on mains power."""
    global _awake
    try:
        import ctypes

        class PS(ctypes.Structure):
            _fields_ = [("ac", ctypes.c_byte), ("flag", ctypes.c_byte), ("pct", ctypes.c_byte), ("r", ctypes.c_byte),
                        ("life", ctypes.c_ulong), ("full", ctypes.c_ulong)]
        ps = PS()
        ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps))
        want = on and s.get("night_keep_awake", True) and ps.ac == 1
        if want != _awake:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x00000001 if want else 0))
            _awake = want
    except Exception:
        pass


def _hms(t: float) -> str:
    t = int(t or 0)
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def transcript_path(day: str) -> Path:
    from .merge import merged_dir
    d = datetime.fromisoformat(day)
    return merged_dir(d) / f"{day_name(d)} transcript.md"


def write_day_transcript(db, day: str) -> Path | None:
    """One readable file with every transcribed recording of the day, in order, with the names as they are now."""
    recs = db.q("SELECT id, source, started, path FROM recordings WHERE substr(started,1,10)=? ORDER BY started", (day,))
    parts = []
    for r in recs:
        segs = db.q("SELECT o0, label, text FROM segments WHERE rec_id=? ORDER BY t0", (r["id"],))
        segs = [x for x in segs if (x["text"] or "").strip()]
        if not segs:
            continue
        parts.append(f"\n## {r['started'][11:16]} · {r['source']}\n")
        parts += [f"- **{x['label']}** ({_hms(x['o0'])}): {x['text'].strip()}" for x in segs]
    if not parts:
        return None
    out = transcript_path(day)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(f"# Transcript, {day_name(datetime.fromisoformat(day))}\n" + "\n".join(parts) + "\n", encoding="utf-8")
    tmp.replace(out)
    return out
