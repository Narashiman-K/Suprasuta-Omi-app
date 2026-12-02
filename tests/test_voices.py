import numpy as np

from omirec import speech
from omirec.db import DB


def unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def test_match_needs_score_and_margin(tmp_path):
    db = DB(tmp_path / "t.sqlite3")
    a, b = db.speaker_id("Asha"), db.speaker_id("Ravi")
    db.add_sample(a, unit([1, 0, 0]))
    db.add_sample(b, unit([0, 1, 0]))
    sid, name, sc = speech.match_person(db, unit([1, 0.1, 0]), 0.65)
    assert (sid, name) == (a, "Asha") and sc > 0.9
    sid, name, sc = speech.match_person(db, unit([1, 1, 0]), 0.65)   # halfway: not sure
    assert sid is None and name in ("Asha", "Ravi")


def test_same_name_twice_and_merge(tmp_path):
    db = DB(tmp_path / "t.sqlite3")
    for lab, v in (("Speaker 1", [1, 0, 0]), ("Speaker 2", [0.9, 0.1, 0])):
        db.x("INSERT INTO rec_speakers(rec_id,label,emb,sample_t0,sample_t1) VALUES('r',?,?,0,1)", (lab, unit(v).tobytes()))
        db.x("INSERT INTO segments(rec_id,t0,t1,label,text) VALUES('r',0,1,?, 'hi')", (lab,))
    db.add_recording({"id": "r", "source": "t", "started": "2026-12-02T10:00:00", "duration_s": 1}, str(tmp_path))
    speech.name_speaker(db, "r", "Speaker 1", "Narashiman", tmp_path)
    speech.name_speaker(db, "r", "Speaker 2", "Narashiman", tmp_path)   # used to crash
    assert {r["label"] for r in db.q("SELECT label FROM segments")} == {"Narashiman"}
    db.speaker_id("Simha")
    speech.merge_people(db, "Narashiman", "Simha")
    assert {r["label"] for r in db.q("SELECT label FROM segments")} == {"Simha"}
    assert [r["name"] for r in db.q("SELECT name FROM speakers")] == ["Simha"]
