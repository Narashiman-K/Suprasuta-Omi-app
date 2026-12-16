from datetime import datetime

from omirec import night
from omirec.db import DB


def test_window_wraps_past_midnight_and_can_be_daytime():
    s = {"night_start": 22, "night_end": 6}
    at = lambda h: datetime(2026, 12, 16, h, 30)
    assert night.in_window(s, at(23)) and night.in_window(s, at(2)) and not night.in_window(s, at(6))
    assert not night.in_window(s, at(14)) and night.window_start(s, at(14)) == datetime(2026, 12, 16, 22, 0)
    assert night.window_start(s, at(7)).day == 16 and night.window_start(s, at(23)) == at(23)
    assert night.in_window({"night_start": 1, "night_end": 5}, at(3)) and not night.in_window({"night_start": 1, "night_end": 5}, at(23))


def test_scheduled_calls_go_first_and_silent_ones_are_skipped(tmp_path):
    db = DB(tmp_path / "t.sqlite3")
    for rid, src, sp in (("a", "pendant", 60), ("b", "call-teams", 60), ("c", "pendant", 0)):
        db.add_recording({"id": rid, "source": src, "started": "2026-12-16T10:00:00", "duration_s": 60}, str(tmp_path))
        db.x("UPDATE recordings SET speech_s=? WHERE id=?", (sp, rid))
    s = {"night_start": 0, "night_end": 23}   # treat now as night so the jobs are due
    assert night.schedule(db, ["a", "b", "c"], s, {"gemini": ["k"]}) == 2
    order = [j["rec_id"] for j in db.due_jobs()]
    assert order == ["b", "a"] and {j["kind"] for j in db.due_jobs()} == {"cloud"}
    assert night.kind_for({"night_engine": "cloud"}, {}) == "transcribe"   # no key: offline


def test_day_transcript_lists_every_recording_in_order(tmp_path, monkeypatch):
    db = DB(tmp_path / "t.sqlite3")
    monkeypatch.setattr(night, "transcript_path", lambda day: tmp_path / "Merged" / "day transcript.md")
    for rid, t in (("r2", "2026-12-16T11:00:00"), ("r1", "2026-12-16T09:00:00")):
        db.add_recording({"id": rid, "source": "pendant", "started": t, "duration_s": 60}, str(tmp_path))
        db.x("INSERT INTO segments(rec_id,t0,t1,o0,o1,label,text) VALUES(?,0,1,0,1,'Narashiman',?)", (rid, "hello " + rid))
    p = night.write_day_transcript(db, "2026-12-16")
    txt = p.read_text(encoding="utf-8")
    assert txt.index("hello r1") < txt.index("hello r2") and "**Narashiman**" in txt
