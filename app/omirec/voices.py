"""Who is speaking.

A voice is measured in short 2-second pieces, never as one long clip: a long clip often holds two people,
and one mixed measurement is enough to make two different people look alike. The pieces that do not sound
like the voice's main sound are dropped, so each voice is measured from clean, single-voice speech only.
The clip played in "Who is this?" is the longest clean stretch, so it holds one voice.

Names the owner gives are kept for good: re-checking a recording never asks about them again. The owner can
also answer "Not <name>" (that suggestion is not repeated) or "Skip" (mixed voices, noise, not worth naming).
Unnamed voices that sound the same across recordings are asked about once, as one entry.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import numpy as np

from . import speech
from .audio import SR

WIN, HOP, EDGE = 2.0, 1.0, 0.15  # piece length, step, and the edge of each turn left out (often overlaps)
MAX_WIN = 40                      # pieces measured per voice
MERGE_SAME = 0.80                 # two "speakers" in one recording that are really one person
MIN_ASK_S = 3.0                   # voices with less speech are not worth asking about
MARGIN = 0.08                     # the best person must beat the next one by this much
VOTE = 0.6                        # ...and most pieces must agree on that person
DUP = 0.97                        # a new sample this close to a saved one adds nothing
GROUP = 0.80                      # unnamed voices this alike across recordings are asked about together
NOT_SAME = 0.85                   # "Not <name>" also covers voices this close to the one rejected
KEEP = 40                         # saved samples per person


def _norm(v):
    return v / (np.linalg.norm(v) + 1e-9)


def _windows(turns):
    out = []
    for a, b, _ in sorted(turns, key=lambda t: t[1] - t[0], reverse=True):
        a2, b2 = a + EDGE, b - EDGE
        if b2 - a2 >= WIN:
            t = a2
            while t + WIN <= b2 + 1e-6:
                out.append((t, t + WIN, a))
                t += HOP
        elif b2 - a2 >= 1.0:
            out.append((a2, b2, a))
    if len(out) > MAX_WIN:
        out = [out[i] for i in np.linspace(0, len(out) - 1, MAX_WIN).round().astype(int)]
    return out


def _longer(best, run):
    key = lambda r: (r[-1][1] - r[0][0], float(np.mean([w[2] for w in r])))
    return run if best is None or key(run) > key(best) else best


def profile(audio: np.ndarray, turns) -> dict:
    """Per diarized speaker: clean voice measure, its clean pieces, speech time, purity and the clip to play."""
    prof = {}
    for spk in sorted({t[2] for t in turns}):
        mine = [t for t in turns if t[2] == spk]
        dur = sum(b - a for a, b, _ in mine)
        W = _windows(mine)
        if not W:  # only very short bits: measure them together
            a, b, _ = max(mine, key=lambda t: t[1] - t[0])
            e = speech.embed(np.concatenate([audio[int(x * SR):int(y * SR)] for x, y, _ in mine])[:8 * SR])
            prof[spk] = {"emb": e, "E": e[None], "dur": dur, "purity": 0.0, "sample": (a, min(b, a + 8.0))}
            continue
        E = np.stack([speech.embed(audio[int(a * SR):int(b * SR)]) for a, b, _ in W])
        c, keep = _norm(E.mean(0)), np.ones(len(E), bool)
        for _ in range(2):
            sims = E @ c
            keep = sims >= max(float(np.median(sims)) - 0.08, 0.45)
            if not keep.any():
                keep = sims >= sims.max()
            c = _norm(E[keep].mean(0))
        sims = E @ c
        runs: dict = {}
        for (a, b, tid), k, s in zip(W, keep, sims):
            if k:
                runs.setdefault(tid, []).append((a, b, float(s)))
        best = None
        for ws in runs.values():
            ws.sort()
            cur = [ws[0]]
            for w in ws[1:]:
                if w[0] - cur[-1][0] <= HOP + 1e-6:
                    cur.append(w)
                else:
                    best, cur = _longer(best, cur), [w]
            best = _longer(best, cur)
        prof[spk] = {"emb": c, "E": E[keep], "dur": dur, "purity": float(keep.mean()),
                     "sample": (best[0][0], min(best[-1][1], best[0][0] + 8.0))}
    return prof


class Bank:
    """The saved samples of every known person."""

    def __init__(self, db):
        self.p = {sid: (name, np.stack(e)) for sid, (name, e) in db.samples().items() if e}
        self.c = {sid: _norm(P.mean(0)) for sid, (_, P) in self.p.items()}

    def scores(self, e):
        out = [(float(np.sort(P @ e)[-3:].mean()), sid, name) for sid, (name, P) in self.p.items()]
        return sorted(out, reverse=True)

    def votes(self, E) -> Counter:
        if not self.p or not len(E):
            return Counter()
        ids = list(self.p)
        best = [ids[int(np.argmax([np.sort(self.p[i][1] @ e)[-3:].mean() for i in ids]))] for e in E]
        return Counter({k: v / len(best) for k, v in Counter(best).items()})

    def decide(self, e, E, match: float, rejected=frozenset()):
        """(speaker_id or None, best name, score, suggestion or None)."""
        sc = self.scores(e)
        if not sc:
            return None, None, -1.0, None
        (s1, sid, name), s2 = sc[0], (sc[1][0] if len(sc) > 1 else -1.0)
        v = self.votes(E).get(sid, 0.0)
        if s1 >= match and s1 - s2 >= MARGIN and v >= VOTE and sid not in rejected:
            return sid, name, s1, None
        ok = sid not in rejected and s1 >= match - 0.05 and s1 - s2 >= 0.04 and v >= 0.5
        return None, name, s1, (name if ok else None)


def learn(db, sid: int, e: np.ndarray, rid: str = "", force: bool = False, span=None) -> bool:
    """Save a sample unless it adds nothing, or (when not confirmed by the owner) sounds more like someone else."""
    b = Bank(db)
    if sid in b.p:
        if float((b.p[sid][1] @ e).max()) >= DUP:
            return False
        if not force and len(b.p[sid][1]) >= 3:
            own = float(e @ b.c[sid])
            if max((float(e @ c) for k, c in b.c.items() if k != sid), default=-1.0) >= own:
                return False
    db.add_sample(sid, e, rid, keep=KEEP, span=span)
    return True


def rejected(db, e) -> set:
    return {r["speaker_id"] for r in db.q("SELECT speaker_id, emb FROM voice_not")
            if float(np.frombuffer(r["emb"], dtype=np.float32) @ e) >= NOT_SAME}


def match_person(db, e, match=None):
    """Kept for older callers: (speaker_id, name, score) using the clean voice measure only."""
    sc = Bank(db).scores(e)
    if not sc:
        return None, None, -1.0
    (s1, sid, name), s2 = sc[0], (sc[1][0] if len(sc) > 1 else -1.0)
    if match is not None and (s1 < match or s1 - s2 < MARGIN):
        return None, name, s1
    return sid, name, s1


def owner_name(db, s: dict) -> str:
    """Whose microphone it is: the name set in Calls, else the person with the most voice samples."""
    if (s.get("owner_name") or "").strip():
        return s["owner_name"].strip()
    r = db.q("SELECT s.name, COUNT(v.id) n FROM speakers s JOIN voice_samples v ON v.speaker_id=s.id GROUP BY s.id ORDER BY n DESC LIMIT 1")
    return r[0]["name"] if r else "You"


def call_turns(turns, tmap, chan, step: float = 0.05, min_run: float = 0.6):
    """Calls: split each turn where the speaking side changes. Stretches where your microphone is clearly
    louder get cluster -1 (you); the rest keep their speaker. chan = loudness [mic, call] every 50 ms of the original."""
    from .audio import to_original
    eL, eR = chan.astype(np.float32)

    def side(t):
        f = int(to_original(t, tmap) / step)
        if f >= len(eL):
            return 0
        l, r = float(eL[f]), float(eR[f])
        return 1 if (l > 2 * r and l > 0.005) else (2 if (r > 2 * l and r > 0.005) else 0)
    out = []
    for a, b, spk in turns:
        sides = [side(t) for t in np.arange(a, b, step)]
        cur = next((x for x in sides if x), 2)
        runs: list[list] = []
        for i, x in enumerate(sides):
            cur = x or cur
            if runs and runs[-1][2] == cur:
                runs[-1][1] = i + 1
            else:
                runs.append([i, i + 1, cur])
        merged: list[list] = []
        for r in runs:
            if merged and (r[1] - r[0]) * step < min_run:
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        if len(merged) > 1 and (merged[0][1] - merged[0][0]) * step < min_run:
            merged[1][0] = merged.pop(0)[0]
        for i0, i1, x in merged:
            out.append((a + i0 * step, min(b, a + i1 * step), -1 if x == 1 else spk))
    return out


def assign_speakers(db, rid, audio, turns, match: float, prof: dict | None = None, fixed: dict | None = None) -> dict[int, str]:
    """fixed: clusters whose person is already known (in a call, -1 is the owner's microphone)."""
    fixed = fixed or {}
    prof = prof or profile(audio, turns)
    clusters = sorted(prof)
    root = {c: c for c in clusters}
    order = sorted(clusters, key=lambda c: -prof[c]["dur"])
    for i, a in enumerate(order):
        for b in order[i + 1:]:
            if a in fixed or b in fixed:
                continue
            if root[a] == a and root[b] == b and float(prof[a]["emb"] @ prof[b]["emb"]) >= MERGE_SAME:
                root[b] = a
    # names the owner gave in this recording win over any matching
    conf = {r["name"] for r in db.q("SELECT name FROM voice_confirmed WHERE rec_id=?", (rid,))}
    anchors = [(r["t0"], r["t1"], r["label"]) for r in db.q("SELECT t0,t1,label FROM segments WHERE rec_id=?", (rid,))
               if r["label"] in conf]
    bank = Bank(db)
    db.x("DELETE FROM rec_speakers WHERE rec_id=?", (rid,))
    labels: dict[int, str] = {}
    n = 0
    for spk in order:
        if root[spk] != spk:
            continue
        n += 1
        members = [c for c in clusters if root[c] == spk]
        P, dur, key = prof[spk], sum(prof[c]["dur"] for c in members), f"Speaker {n}"
        cov: dict = {}
        for a, b, c in turns:
            if c in members:
                for x, y, nm in anchors:
                    if min(b, y) > max(a, x):
                        cov[nm] = cov.get(nm, 0.0) + min(b, y) - max(a, x)
        sid = guess = None
        name, score = None, -1.0
        if spk in fixed:
            sid, name, score = db.speaker_id(fixed[spk]), fixed[spk], 1.0
            if dur >= MIN_ASK_S and P["purity"] >= 0.7:
                learn(db, sid, P["emb"], rid, span=P["sample"])  # the laptop microphone is another way your voice sounds
        elif cov:
            nm, ov = max(cov.items(), key=lambda kv: kv[1])
            if ov >= 0.6 * dur:
                sid, name, score = db.speaker_id(nm), nm, 1.0
        if sid is None:
            sid, name, score, guess = bank.decide(P["emb"], P["E"], match, rejected(db, P["emb"]))
            if sid is not None and score >= match + 0.08 and dur >= MIN_ASK_S and P["purity"] >= 0.7:
                learn(db, sid, P["emb"], rid, span=P["sample"])  # learn this voice a little more each time
        display = name if sid else key
        db.x("INSERT INTO rec_speakers(rec_id,label,name,speaker_id,score,guess,dur,sample_t0,sample_t1,emb,purity,wins,ign) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0)",
             (rid, key, display if sid else None, sid, round(score, 3), guess, round(dur, 1),
              P["sample"][0], P["sample"][1], P["emb"].tobytes(), round(P["purity"], 2), P["E"].astype(np.float32).tobytes()))
        for c in members:
            labels[c] = display
    return labels


def relabel(db, rid: str, rec_dir: Path, turns, labels):
    """Each transcript line takes the voice it overlaps most. No transcription is repeated."""
    def who(a, b):
        best, ov = None, 0.0
        for ta, tb, spk in turns:
            o = min(b, tb) - max(a, ta)
            if o > ov:
                best, ov = spk, o
        return labels.get(best, "Speaker ?") if best is not None else "Speaker ?"
    rows = db.q("SELECT id, t0, t1 FROM segments WHERE rec_id=?", (rid,))
    for r in rows:
        db.x("UPDATE segments SET label=? WHERE id=?", (who(r["t0"], r["t1"]), r["id"]))
    t = rec_dir / "transcript.json"
    if t.exists():
        j = json.loads(t.read_text(encoding="utf-8"))
        for sg in j["segments"]:
            sg["label"] = who(sg["t0"], sg["t1"])
        t.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(rows)


def _row_E(r):
    w = r["wins"]
    return np.frombuffer(w, dtype=np.float32).reshape(-1, len(np.frombuffer(r["emb"], dtype=np.float32))) if w else \
        np.frombuffer(r["emb"], dtype=np.float32)[None]


def _path(db, rid):
    r = db.q("SELECT path FROM recordings WHERE id=?", (rid,))
    return Path(r[0]["path"]) if r else None


def recheck(db, match: float):
    """After the owner names someone, look at every unnamed voice again."""
    bank = Bank(db)
    for r in db.q("SELECT rec_id, label, emb, wins FROM rec_speakers WHERE speaker_id IS NULL"):
        e = np.frombuffer(r["emb"], dtype=np.float32)
        sid, name, sc, guess = bank.decide(e, _row_E(r), match, rejected(db, e))
        p = _path(db, r["rec_id"])
        if sid is not None and p:
            speech._apply(db, r["rec_id"], r["label"], r["label"], name, sid, p)
            db.x("UPDATE rec_speakers SET score=? WHERE rec_id=? AND label=?", (round(sc, 3), r["rec_id"], r["label"]))
        else:
            db.x("UPDATE rec_speakers SET guess=?, score=? WHERE rec_id=? AND label=?",
                 (guess, round(sc, 3), r["rec_id"], r["label"]))


def name_speaker(db, rid: str, label: str, name: str, rec_dir: Path | None = None, match: float = 0.65, also=()):
    """The owner names a voice (and the same-sounding voices grouped with it). The same name may be given to
    several voices; they all become that person. Every other unnamed voice is then checked again."""
    name = name.strip()
    sid = db.speaker_id(name)
    done = 0
    for r_id, lab in [(rid, label), *[tuple(x) for x in also]]:
        row = db.q("SELECT name, emb, sample_t0, sample_t1 FROM rec_speakers WHERE rec_id=? AND label=?", (r_id, lab))
        p = rec_dir if r_id == rid and rec_dir else _path(db, r_id)
        if not row or not p:
            continue
        learn(db, sid, np.frombuffer(row[0]["emb"], dtype=np.float32), r_id, force=True,
              span=(row[0]["sample_t0"], row[0]["sample_t1"]))
        db.x("INSERT OR IGNORE INTO voice_confirmed(rec_id,name) VALUES(?,?)", (r_id, name))
        speech._apply(db, r_id, lab, row[0]["name"] or lab, name, sid, p)
        done += 1
    if not done:
        raise KeyError("unknown voice")
    recheck(db, match)


def reject(db, rid: str, label: str, name: str, also=()):
    """'Not <name>': never suggest that person for this voice (or one that sounds the same) again."""
    s = db.q("SELECT id FROM speakers WHERE name=?", (name,))
    for r_id, lab in [(rid, label), *[tuple(x) for x in also]]:
        row = db.q("SELECT emb FROM rec_speakers WHERE rec_id=? AND label=?", (r_id, lab))
        if row and s:
            db.x("INSERT INTO voice_not(speaker_id, emb) VALUES(?,?)", (s[0]["id"], row[0]["emb"]))
        db.x("UPDATE rec_speakers SET guess=NULL WHERE rec_id=? AND label=?", (r_id, lab))


def skip(db, items):
    for r_id, lab in items:
        db.x("UPDATE rec_speakers SET ign=1 WHERE rec_id=? AND label=?", (r_id, lab))


def unknown_groups(db, limit: int = 30) -> list[dict]:
    """Unnamed voices worth asking about; voices that sound the same across recordings form one entry."""
    rows = db.q("SELECT rs.rec_id, rs.label, rs.guess, rs.dur, rs.sample_t0, rs.sample_t1, rs.emb, rs.purity, r.started "
                "FROM rec_speakers rs JOIN recordings r ON r.id=rs.rec_id WHERE rs.speaker_id IS NULL "
                "AND COALESCE(rs.ign,0)=0 AND COALESCE(rs.dur,99) >= ? ORDER BY rs.dur DESC", (MIN_ASK_S,))
    groups: list[dict] = []
    for r in rows:
        e = np.frombuffer(r["emb"], dtype=np.float32)
        g = next((g for g in groups if float(g["_e"] @ e) >= GROUP), None)
        if g:
            g["members"].append([r["rec_id"], r["label"]])
            g["recs"].add(r["rec_id"])
            g["dur"] += r["dur"] or 0
            continue
        seg = db.q("SELECT text FROM segments WHERE rec_id=? AND t1>? AND t0<? ORDER BY t0", (r["rec_id"], r["sample_t0"], r["sample_t1"]))
        text = " ".join(x["text"] for x in seg if x["text"]).strip()
        groups.append({"_e": e, "rec_id": r["rec_id"], "label": r["label"], "guess": r["guess"], "dur": r["dur"] or 0,
                       "sample_t0": r["sample_t0"], "sample_t1": r["sample_t1"], "started": r["started"],
                       "text": (text[:157] + "...") if len(text) > 160 else text, "members": [], "recs": {r["rec_id"]}})
    out = []
    for g in groups[:limit]:
        g.pop("_e")
        g["recs"] = len(g["recs"])
        out.append(g)
    return out


def rebuild(db, s: dict, progress=print):
    """One-off clean-up: measure every voice again the clean way, keep every name the owner gave, and rebuild
    the saved samples from clean measures only. Transcripts are not redone."""
    match = float(s.get("voiceprint_match", 0.65))
    names = {r["name"] for r in db.q("SELECT name FROM speakers")}
    for r in db.q("SELECT DISTINCT rec_id, label FROM segments"):
        if r["label"] in names:
            db.x("INSERT OR IGNORE INTO voice_confirmed(rec_id,name) VALUES(?,?)", (r["rec_id"], r["label"]))
    recs = db.q("SELECT id, path FROM recordings WHERE id IN (SELECT DISTINCT rec_id FROM segments) ORDER BY started")
    work = []
    for i, rec in enumerate(recs, 1):
        progress(f"Measuring voices {i}/{len(recs)}")
        audio, _ = speech.load_speech(Path(rec["path"]))
        if not len(audio):
            continue
        turns = speech.diarize(audio, float(s.get("diarization_threshold", 0.5)))
        work.append((rec, audio, turns, profile(audio, turns)))
    db.x("CREATE TABLE IF NOT EXISTS voice_samples_before_rebuild AS SELECT * FROM voice_samples")
    db.x("DELETE FROM voice_samples")
    seeds = []
    for rec, audio, turns, prof in work:
        conf = {r["name"] for r in db.q("SELECT name FROM voice_confirmed WHERE rec_id=?", (rec["id"],))}
        anchors = [(r["t0"], r["t1"], r["label"]) for r in db.q("SELECT t0,t1,label FROM segments WHERE rec_id=?", (rec["id"],))
                   if r["label"] in conf]
        for spk, P in prof.items():
            cov: dict = {}
            for a, b, c in turns:
                if c == spk:
                    for x, y, nm in anchors:
                        if min(b, y) > max(a, x):
                            cov[nm] = cov.get(nm, 0.0) + min(b, y) - max(a, x)
            if cov:
                nm, ov = max(cov.items(), key=lambda kv: kv[1])
                if ov >= 0.6 * P["dur"] and P["purity"] >= 0.5:
                    seeds.append((P["purity"] * P["dur"], db.speaker_id(nm), P["emb"], rec["id"], P["sample"]))
    for _, sid, e, rid, span in sorted(seeds, key=lambda x: -x[0]):
        learn(db, sid, e, rid, span=span)
    for i, (rec, audio, turns, prof) in enumerate(work, 1):
        progress(f"Naming voices {i}/{len(work)}")
        labels = assign_speakers(db, rec["id"], audio, turns, match, prof)
        relabel(db, rec["id"], Path(rec["path"]), turns, labels)
    recheck(db, match)


def samples_of(db, sid: int) -> list[dict]:
    """A person's saved samples, each with the clip to play and a warning when it sounds more like someone else."""
    b = Bank(db)
    out = []
    for r in db.q("SELECT v.id, v.rec_id, v.emb, v.t0, v.t1, r.started FROM voice_samples v LEFT JOIN recordings r ON r.id=v.rec_id "
                  "WHERE v.speaker_id=? ORDER BY v.id DESC", (sid,)):
        e = np.frombuffer(r["emb"], dtype=np.float32)
        t0, t1 = r["t0"], r["t1"]
        if t0 is None:  # older samples: the closest measured voice in the same recording
            best = max(db.q("SELECT sample_t0, sample_t1, emb FROM rec_speakers WHERE rec_id=?", (r["rec_id"],)),
                       key=lambda x: float(np.frombuffer(x["emb"], dtype=np.float32) @ e), default=None)
            if best:
                t0, t1 = best["sample_t0"], best["sample_t1"]
        own = float(e @ b.c[sid]) if sid in b.c else 1.0
        other = max(((float(e @ c), b.p[k][0]) for k, c in b.c.items() if k != sid), default=(-1.0, ""))
        out.append({"id": r["id"], "rec_id": r["rec_id"], "started": r["started"], "t0": t0, "t1": t1,
                    "suspect": other[1] if other[0] >= own - 0.03 else None})
    return out


def drop_sample(db, sample_id: int, match: float):
    db.x("DELETE FROM voice_samples WHERE id=?", (sample_id,))
    recheck(db, match)


def move_sample(db, sample_id: int, name: str, match: float):
    db.x("UPDATE voice_samples SET speaker_id=? WHERE id=?", (db.speaker_id(name.strip()), sample_id))
    recheck(db, match)
