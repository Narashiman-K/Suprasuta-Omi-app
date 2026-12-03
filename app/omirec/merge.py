"""Joins recordings (their silence-removed copies) into one MP3 or M4A, oldest first, with a chapter per
recording. Merged files are extra copies: the recordings themselves are never changed or removed."""
from __future__ import annotations

import json
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from . import config
from .archive import day_name

GAP_S = 0.8  # short pause between recordings


def _probe_seconds(p: Path) -> float:
    probe = str(Path(config.ffmpeg_path()).with_name("ffprobe.exe"))
    try:
        out = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(p)],
                             capture_output=True, text=True, timeout=60).stdout
        return float(json.loads(out)["format"]["duration"])
    except Exception:
        return 0.0


def merge(recs: list[dict], out: Path, fmt: str = "m4a", title: str = "") -> Path:
    """recs: rows with path, started, source. Uses review-trimmed.mp3 (falls back to review-full.mp3)."""
    items = []
    for r in sorted(recs, key=lambda r: r["started"]):
        d = Path(r["path"])
        src = d / "review-trimmed.mp3" if (d / "review-trimmed.mp3").exists() else d / "review-full.mp3"
        if src.exists():
            items.append((src, r))
    if not items:
        raise ValueError("None of these recordings has audio ready yet.")
    ff = config.ffmpeg_path()
    with tempfile.TemporaryDirectory(dir=config.RUNTIME / "tmp") as tmp:
        tmp = Path(tmp)
        gap = tmp / "gap.mp3"
        subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", str(GAP_S),
                        "-c:a", "libmp3lame", "-b:a", "64k", str(gap)], check=True)
        lst, meta, t = [], [";FFMETADATA1", f"title={title or out.stem}"], 0.0
        for i, (src, r) in enumerate(items):
            dur = _probe_seconds(src)
            st = datetime.fromisoformat(r["started"])
            meta += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(t * 1000)}", f"END={int((t + dur) * 1000)}",
                     f"title={st.strftime('%H:%M')} {r['source']}"]
            lst.append(f"file '{src.as_posix()}'")
            t += dur
            if i < len(items) - 1:
                lst.append(f"file '{gap.as_posix()}'")
                t += GAP_S
        (tmp / "list.txt").write_text("\n".join(lst), encoding="utf-8")
        (tmp / "meta.txt").write_text("\n".join(meta), encoding="utf-8")
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_name(out.stem + ".part" + out.suffix)
        codec = ["-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart"] if fmt == "m4a" else ["-c:a", "libmp3lame", "-b:a", "64k", "-id3v2_version", "3"]
        subprocess.run([ff, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
                        "-i", str(tmp / "meta.txt"), "-map_metadata", "1", "-map_chapters", "1", "-ac", "1", *codec, str(part)],
                       check=True, timeout=7200)
        part.replace(out)
    return out


def selection_path(recs: list[dict], fmt: str) -> Path:
    first = min(recs, key=lambda r: r["started"])
    a = datetime.fromisoformat(first["started"])
    b = datetime.fromisoformat(max(recs, key=lambda r: r["started"])["started"])
    return merged_dir(a) / f"{day_name(a)} {a.strftime('%H-%M')} to {b.strftime('%H-%M')} ({len(recs)} recordings).{fmt}"


def day_master_path(day: datetime, fmt: str) -> Path:
    return merged_dir(day) / f"{day_name(day)} master.{fmt}"


def merged_dir(day: datetime) -> Path:
    """Every merged file of a day (selections and the day master) lives in <day>\\Merged."""
    return config.RECORDINGS / day_name(day) / "Merged"
