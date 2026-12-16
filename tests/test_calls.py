import json
import struct

import numpy as np
import pytest

calls = pytest.importorskip("omirec.calls")  # Windows only
from omirec import voices
from omirec.db import DB


def fake(monkeypatch, chains, windows=()):
    monkeypatch.setattr(calls, "_chain", lambda pid: chains.get(pid, []))
    monkeypatch.setattr(calls, "_windows", lambda: list(windows))


def test_teams_found_through_its_webview_child(monkeypatch):
    fake(monkeypatch, {7: [(7, "msedgewebview2.exe"), (5, "ms-teams.exe"), (1, "explorer.exe")]})
    d = calls.detect({}, [7])
    assert d["id"] == "teams" and d["pid"] == 5 and d["mode"] == "process"


def test_switched_off_app_and_own_helper_are_ignored(monkeypatch):
    fake(monkeypatch, {7: [(7, "zoom.exe")], 9: [(9, "callcapture.exe")]})
    assert calls.detect({"call_apps": {"zoom": False}}, [7, 9]) is None


def test_browser_only_with_a_call_site_title(monkeypatch):
    chains = {30: [(30, "msedge.exe"), (20, "msedge.exe"), (1, "explorer.exe")]}
    fake(monkeypatch, chains, [(20, "Inbox - Outlook - Microsoft Edge")])
    assert calls.detect({}, [30]) is None
    fake(monkeypatch, chains, [(20, "Meet - abc-defg-hij - Microsoft Edge")])
    d = calls.detect({}, [30])
    assert d["id"] == "meet-web" and d["pid"] == 20
    assert calls.still_using(d, [30]) and not calls.still_using(d, [])


def test_phone_link_uses_all_laptop_sound(monkeypatch):
    fake(monkeypatch, {4: [(4, "phoneexperiencehost.exe")]})
    assert calls.detect({}, [4])["mode"] == "system"


def _cap(path, blocks, sr=48000):
    with open(path, "wb") as f:
        f.write(b"OMICAP1\n" + struct.pack("<i", sr))
        for t, a in blocks:
            f.write(struct.pack("<qi", t, len(a)) + a.astype("<i2").tobytes())


def test_tracks_are_lined_up_by_time(tmp_path):
    one = np.full(4800, 1000, np.int16)  # 0.1 s
    _cap(tmp_path / "a.cap", [(10_000_000, one), (12_000_000, one)])   # at 1.0 s and 1.2 s
    blocks, sr = calls.read_cap(tmp_path / "a.cap")
    x = calls._track(blocks, sr, 10_000_000 - 5_000_000, 48000 * 2)   # track starts 0.5 s earlier
    assert x[:24000].max() == 0 and x[24000] == 1000 and x[24000 + 4800] == 0 and x[24000 + 9600] == 1000


def test_cut_off_last_block_is_tolerated(tmp_path):
    _cap(tmp_path / "a.cap", [(0, np.ones(480, np.int16))])
    with open(tmp_path / "a.cap", "ab") as f:
        f.write(struct.pack("<qi", 1, 480) + b"\x00" * 10)
    blocks, _ = calls.read_cap(tmp_path / "a.cap")
    assert len(blocks) == 1


def test_call_turns_split_by_side():
    tmap = [[0.0, 0.0, 10.0]]                     # speech time == original time
    eL = np.r_[np.full(40, 0.2), np.full(60, 0.0)].astype(np.float16)    # you speak for 2 s
    eR = np.r_[np.full(40, 0.0), np.full(60, 0.2)].astype(np.float16)    # then the call side for 3 s
    out = voices.call_turns([(0.0, 5.0, 3)], tmap, np.stack([eL, eR]))
    assert [(round(a, 1), round(b, 1), s) for a, b, s in out] == [(0.0, 2.0, -1), (2.0, 5.0, 3)]


def test_pendant_copy_during_a_call_is_not_transcribed(tmp_path):
    from omirec.jobs import _during_call
    db = DB(tmp_path / "t.sqlite3")
    db.add_recording({"id": "c", "source": "call-teams", "started": "2026-12-03T10:00:00", "duration_s": 600}, "x")
    assert _during_call(db, {"started": "2026-12-03T10:01:00", "duration_s": 300})
    assert not _during_call(db, {"started": "2026-12-03T09:55:00", "duration_s": 600})


def test_side_mix_takes_the_louder_side():
    from omirec.audio import side_mix
    sr = 16000
    L = np.r_[np.full(sr, 8000), np.full(sr, 400)].astype(np.int16)   # you, then a faint echo
    R = np.r_[np.zeros(sr), np.full(sr, 6000)].astype(np.int16)         # then the other side
    m = side_mix(L, R, sr)
    assert abs(m[sr // 2] - 8000) < 50 and abs(m[sr + sr // 2] - 6000) < 400


def test_level_correction_raises_quiet_speech_without_clipping():
    sr = 48000
    quiet = (np.sin(np.arange(sr * 4) / 7) * 150).astype(np.int16)     # about -46 dBFS
    g = calls._gain(quiet)
    assert 20 <= g <= 30
    loud = (np.sin(np.arange(sr * 4) / 7) * 30000).astype(np.int16)
    assert calls._gain(loud) == 1.0
    spiky = quiet.copy(); spiky[1000] = 20000                          # one loud click no longer keeps it quiet
    assert calls._gain(spiky) >= 20
    y = calls._limit(np.array([0.5, 0.95, 3.0, -3.0], dtype=np.float32))  # the soft limiter keeps it under full scale
    assert y[0] == 0.5 and 0.8 < y[1] < 1.0 and y[2] <= 1.0 and y[3] >= -1.0


def test_backup_track_used_when_app_track_is_silent(tmp_path, monkeypatch):
    from omirec.archive import write_meta
    monkeypatch.setattr(calls, "verify_playable", lambda p, d: (True, ""))
    monkeypatch.setattr(calls, "_encode", lambda pcm, ch, out, br, rate=48000: out.write_bytes(b"x"))
    sr, sec = 48000, 20
    voice = (np.sin(np.arange(sr * sec) / 5) * 3000).astype(np.int16)
    _cap(tmp_path / "mic.cap", [(0, np.zeros(sr * sec, np.int16))])
    _cap(tmp_path / "app.cap", [(0, np.zeros(sr * sec, np.int16))])
    _cap(tmp_path / "rest.cap", [(0, voice)])
    write_meta(tmp_path, {"id": "x", "started": "2026-12-04T10:00:00", "source": "call-whatsapp"})
    m = calls.finalize(tmp_path, {"call_min_s": 15})
    assert "silent" in m["capture"]
    ch = np.load(tmp_path / "channels.npy").astype(np.float32)
    assert ch[1].mean() > 0.05 and ch[0].max() == 0


def test_far_side_found_on_headset_output_when_app_tracks_are_silent():
    # 15 Dec 2026: WhatsApp with Bluetooth headphones; only the headset's call output had the other person
    assert calls._pick_far({"app": 1.2, "rest": 1.2, "out0": 0.0, "out1": 1800.0})[1] == ["out1"]
    assert calls._pick_far({"app": 900.0, "rest": 950.0, "out1": 960.0})[1] == ["app"]
    assert calls._pick_far({"app": 0.0, "rest": 900.0, "out1": 950.0})[1] == ["rest"]


def test_finalize_uses_best_microphone_and_headset_output(tmp_path, monkeypatch):
    from omirec.archive import write_meta
    monkeypatch.setattr(calls, "verify_playable", lambda p, d: (True, ""))
    monkeypatch.setattr(calls, "_encode", lambda pcm, ch, out, br, rate=48000: out.write_bytes(b"x"))
    sr, sec = 48000, 20
    voice = (np.sin(np.arange(sr * sec) / 5) * 3000).astype(np.int16)
    quiet = (voice // 20).astype(np.int16)
    _cap(tmp_path / "mic0.cap", [(0, quiet)])          # laptop microphone, far from the mouth
    _cap(tmp_path / "mic1.cap", [(0, voice)])          # the headset microphone
    _cap(tmp_path / "app.cap", [(0, np.zeros(sr * sec, np.int16))])
    _cap(tmp_path / "rest.cap", [(0, np.zeros(sr * sec, np.int16))])
    _cap(tmp_path / "out0.cap", [(0, voice)], sr=96000)  # the headset output, at another rate
    write_meta(tmp_path, {"id": "x", "started": "2026-12-15T18:17:05", "source": "call-whatsapp"})
    m = calls.finalize(tmp_path, {"call_min_s": 5})
    assert m["mic_track"] == "mic1" and m["far_tracks"] == ["out0"] and "output" in m["capture"]
    assert not list(tmp_path.glob("*.cap")) and not (tmp_path / "_work").exists()


def test_trim_keeps_the_call_and_moves_the_rest_aside(tmp_path):
    one = np.ones(480, np.int16)
    _cap(tmp_path / "mic0.cap", [(i * 10_000_000, one) for i in range(10)])   # one block per second
    calls.trim(tmp_path, 4.5)
    assert len(calls.read_cap(tmp_path / "mic0.cap")[0]) == 5
    assert len(calls.read_cap(tmp_path / "_untrimmed" / "mic0.cap")[0]) == 10
