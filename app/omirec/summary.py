"""Minutes of meeting (MoM) from a transcript.

The model fills a fixed structure from the transcript only. Every topic, decision and action carries
the recording times it came from, so each line can be checked by clicking it. Owners must be a named
attendee or 'To be confirmed'; anything not said in the meeting is written as 'Not stated'.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta

import httpx

log = logging.getLogger("omirec.summary")
NS = "Not stated"

PROMPT = """You are writing formal minutes of meeting (MoM) from a meeting transcript.
Write in {language}, in plain professional British English style if English. Never use the words
"Speaker 1", "Speaker 2" and so on; refer to people by the names given in the attendee list.

STRICT RULES
- Use only what is said in the transcript. Do not invent names, dates, numbers, decisions or tasks.
- If something is not mentioned (venue, due date, next meeting, owner), write exactly "{ns}".
- An owner must be one of these attendees: {attendees}; otherwise write "To be confirmed".
- Convert relative dates ("tomorrow", "next Friday") to a date using the meeting date {date} ({weekday}),
  and keep the original words in brackets, e.g. "2026-12-04 (Friday)".
- Every topic, decision, action and open issue must list the transcript times [hh:mm:ss] it is based on.
- Keep points short and specific. Merge repeated points.

Return JSON only, in exactly this shape:
{{"title": "...", "purpose": "...", "venue": "place or mode if said (e.g. office, video call), else {ns}", "summary": "3 to 5 sentences: what the meeting was about and its outcome",
 "attendees_present": ["names who spoke"],
 "topics": [{{"topic": "...", "points": ["..."], "times": ["hh:mm:ss"]}}],
 "decisions": [{{"decision": "...", "times": ["hh:mm:ss"]}}],
 "actions": [{{"action": "...", "owner": "...", "due": "...", "how": "how it will be done or tracked",
              "report_to": "who it is reported back to, or {ns}", "times": ["hh:mm:ss"]}}],
 "open_issues": [{{"issue": "... (risk, blocker or question still open)", "owner": "...", "times": ["hh:mm:ss"]}}],
 "parking_lot": ["items raised but deferred"],
 "next_meeting": {{"when": "...", "where": "...", "agenda": ["..."]}},
 "conclusion": "2 to 3 sentences"}}

MEETING DATE: {date} {weekday}, started {start}, length {length}
ATTENDEES: {attendees}

TRANSCRIPT
{transcript}
"""


def hms(t: float) -> str:
    t = int(max(0, t))
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"


def _people(segments) -> dict[str, str]:
    """Display names: named voices keep their name; unnamed 'Speaker N' becomes 'Participant N (unnamed)'."""
    out = {}
    for s in segments:
        lab = s["label"]
        m = re.fullmatch(r"Speaker (\d+)", lab)
        out[lab] = f"Participant {m.group(1)} (unnamed)" if m else lab
    return out


def build_prompt(rec: dict, segments: list[dict], language: str) -> tuple[str, list[str]]:
    names = _people(segments)
    started = datetime.fromisoformat(rec["started"])
    lines = [f"[{hms(s['o0'])}] {names[s['label']]}: {s['text']}" for s in segments if s.get("text")]
    attendees = sorted(set(names.values()))
    p = PROMPT.format(language=language, ns=NS, attendees=", ".join(attendees), date=started.date().isoformat(),
                      weekday=started.strftime("%A"), start=started.strftime("%H:%M"),
                      length=str(timedelta(seconds=int(rec.get("duration_s") or 0))), transcript="\n".join(lines))
    return p, attendees


def _gemini(prompt: str, keys: list[str], models: list[str]) -> tuple[str, str]:
    for key in keys:
        for model in models:
            try:
                r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                               headers={"x-goog-api-key": key},
                               timeout=httpx.Timeout(120.0, connect=15.0),
                               json={"contents": [{"parts": [{"text": prompt}]}],
                                     "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}})
            except httpx.HTTPError as e:
                log.warning("gemini: %s", e)
                continue
            if r.status_code in (404, 429, 500, 503):
                continue
            if r.status_code in (401, 403):
                break
            if r.status_code == 200:
                return r.json()["candidates"][0]["content"]["parts"][0]["text"], f"Gemini ({model})"
    raise RuntimeError("Gemini is not available right now (free quota used up or offline). Try 'Offline'.")


def _ollama(prompt: str, s: dict) -> tuple[str, str]:
    model = s.get("summary_model", "gemma4:12b")
    r = httpx.post(f"{s['ollama_url']}/api/generate", timeout=3600,
                   json={"model": model, "prompt": prompt, "stream": False, "format": "json",
                         "options": {"temperature": 0.1, "num_ctx": 32768}})
    r.raise_for_status()
    return r.json()["response"], f"Offline ({model})"


def _clean(d: dict, attendees: list[str], seg_times: list[str]) -> dict:
    """Mechanical checks: owners must be attendees; times must exist in the transcript."""
    allowed = set(attendees)
    valid = set(seg_times)

    def fix_times(x):
        x["times"] = [t for t in x.get("times", []) if t in valid]
        return x
    for key in ("topics", "decisions", "actions", "open_issues"):
        d[key] = [fix_times(x) for x in d.get(key, []) if isinstance(x, dict)]
    for x in d["actions"] + d["open_issues"]:
        if x.get("owner") not in allowed and x.get("owner") != NS:
            x["owner"] = "To be confirmed"
        for k in ("due", "how", "report_to"):
            x.setdefault(k, NS)
    d.setdefault("next_meeting", {})
    for k in ("when", "where"):
        d["next_meeting"].setdefault(k, NS)
    d["next_meeting"].setdefault("agenda", [])
    for k in ("title", "purpose", "summary", "conclusion"):
        d.setdefault(k, NS)
    d.setdefault("parking_lot", [])
    return d


def to_markdown(d: dict, rec: dict, attendees: list[str]) -> str:
    started = datetime.fromisoformat(rec["started"])
    t = lambda x: (" _(at " + ", ".join(x.get("times", [])) + ")_") if x.get("times") else ""
    L = [f"# Minutes of meeting: {d['title']}", "",
         "| | |", "|---|---|",
         f"| Date and time | {started.strftime('%A %d %B %Y, %H:%M')} |",
         f"| Duration | {timedelta(seconds=int(rec.get('duration_s') or 0))} |",
         "| Venue / mode | " + (d.get("venue") or NS) + " |",
         "| Present | " + ", ".join(d.get("attendees_present") or attendees) + " |",
         f"| Purpose | {d['purpose']} |", "",
         "## Summary", d["summary"], "", "## Topics discussed"]
    for i, x in enumerate(d["topics"], 1):
        L.append(f"**{i}. {x.get('topic', '')}**{t(x)}")
        L += [f"- {p}" for p in x.get("points", [])]
        L.append("")
    L += ["## Decisions"] + ([f"{i}. {x.get('decision', '')}{t(x)}" for i, x in enumerate(d["decisions"], 1)] or [NS]) + [""]
    L += ["## Action items", "| # | Action | Owner | Due | How / tracking | Reports to |", "|---|---|---|---|---|---|"]
    L += [f"| {i} | {x.get('action', '')}{t(x)} | {x['owner']} | {x['due']} | {x['how']} | {x['report_to']} |"
          for i, x in enumerate(d["actions"], 1)] or [f"| | {NS} | | | | |"]
    L += ["", "## Open issues and risks"] + ([f"- {x.get('issue', '')} (owner: {x.get('owner', 'To be confirmed')}){t(x)}"
                                            for x in d["open_issues"]] or [NS])
    if d["parking_lot"]:
        L += ["", "## Parking lot (raised, deferred)"] + [f"- {p}" for p in d["parking_lot"]]
    nm = d["next_meeting"]
    L += ["", "## Next meeting", f"- When: {nm['when']}", f"- Where: {nm['where']}"]
    L += [f"- Agenda: {a}" for a in nm["agenda"]]
    L += ["", "## Conclusion", d["conclusion"], "",
          "---",
          f"_Prepared from the recording of {started.strftime('%d %B %Y')}. Times in brackets point to the recording. "
          "Please send corrections within two working days; otherwise these minutes stand as agreed._"]
    return "\n".join(L)


def make_mom(rec: dict, segments: list[dict], s: dict, keys: dict, engine: str, language: str) -> dict:
    if not segments:
        raise ValueError("Transcribe the recording first.")
    prompt, attendees = build_prompt(rec, segments, language)
    if engine == "offline":
        raw, used = _ollama(prompt, s)
    else:
        try:
            raw, used = _gemini(prompt, keys.get("gemini", []), s.get("gemini_models", ["gemini-2.5-flash"]))
        except RuntimeError:
            raw, used = _ollama(prompt, s)
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M)
    d = _clean(json.loads(raw), attendees, [hms(x["o0"]) for x in segments])
    d["engine"], d["language"] = used, language
    d["created"] = datetime.now().isoformat(timespec="seconds")
    d["unnamed"] = [a for a in attendees if a.endswith("(unnamed)")]
    return {"json": d, "markdown": to_markdown(d, rec, attendees)}
