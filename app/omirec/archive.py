"""Recording folders: untouched raw capture, Ogg Opus master, metadata and verification."""
from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import config
from .oggopus import OggOpusWriter

RAW_MAGIC = b"OMIRAW1\n"
KIND_LIVE, KIND_RING = 1, 2


def day_name(d: datetime) -> str:
    """'3rd Dec 2026'"""
    n = d.day
    suf = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf} {d.strftime('%b %Y')}"


def started_from_name(name: str) -> datetime | None:
    """'3rd Dec 2026 16-35-28 pendant' -> datetime"""
    import re
    m = re.match(r"(\d+)(?:st|nd|rd|th) (\w{3}) (\d{4}) (\d\d)-(\d\d)-(\d\d)", name)
    if not m:
        return None
    return datetime.strptime(f"{m[1]} {m[2]} {m[3]} {m[4]}:{m[5]}:{m[6]}", "%d %b %Y %H:%M:%S")


def folder_for(started: datetime, source: str) -> Path:
    """recordings/3rd Dec 2026/3rd Dec 2026 14-31-05 live (a number is added if the name is taken)."""
    base = config.RECORDINGS / day_name(started) / f"{day_name(started)} {started.strftime('%H-%M-%S')} {source}"
    d, n = base, 2
    while d.exists():
        d = base.with_name(f"{base.name} ({n})")
        n += 1
    return d


def new_recording_dir(source: str, started: datetime | None = None) -> tuple[str, Path]:
    started = started or datetime.now()
    rid = started.strftime("%Y%m%d-%H%M%S") + "-" + source + "-" + uuid.uuid4().hex[:6]
    d = folder_for(started, source)
    d.mkdir(parents=True, exist_ok=False)
    return rid, d


class RecordingWriter:
    """Writes every notification/record exactly as received (original.omiraw),
    plus the decoded-free Ogg Opus master (original.ogg) built from the same frames."""

    def __init__(self, source: str, codec: int, device: dict, started: datetime | None = None):
        self.started = started or datetime.now()
        self.rid, self.dir = new_recording_dir(source, self.started)
        self.source, self.codec, self.device = source, codec, device
        self._raw = open(self.dir / "original.omiraw", "wb")
        self._raw.write(RAW_MAGIC)
        self._ogg_fh = open(self.dir / "original.ogg", "wb")
        self.ogg = OggOpusWriter(self._ogg_fh)
        self.raw_items = 0
        self.bad_frames = 0
        self.closed = False
        self.extra: dict = {}

    def raw(self, kind: int, data: bytes):
        """Every block goes to disk as it arrives. Firmware 3.0.21 frees pendant storage as soon as a block is
        sent, so this file is the only copy: it is pushed through to the disk at least every 2 seconds."""
        self._raw.write(struct.pack("<BQH", kind, int(time.time() * 1000), len(data)) + data)
        self.raw_items += 1
        now = time.monotonic()
        if now - getattr(self, "_synced", 0) >= 2.0:
            self._raw.flush()
            os.fsync(self._raw.fileno())
            self._synced = now

    def frame(self, packet: bytes):
        try:
            self.ogg.write(packet)
        except ValueError:
            self.bad_frames += 1

    @property
    def seconds(self) -> float:
        return self.ogg.seconds

    def close(self) -> dict:
        if self.closed:
            return self.meta()
        self.ogg.close()
        for fh in (self._raw, self._ogg_fh):
            fh.flush()
            os.fsync(fh.fileno())
            fh.close()
        self.closed = True
        m = self.meta()
        m["sha256_raw"] = sha256(self.dir / "original.omiraw")
        m["sha256_ogg"] = sha256(self.dir / "original.ogg")
        write_meta(self.dir, m)
        return m

    def meta(self) -> dict:
        return {
            "id": self.rid, "source": self.source, "codec": self.codec, "device": self.device,
            "started": self.started.isoformat(timespec="seconds"),
            "ended": datetime.now().isoformat(timespec="seconds"),
            "frames": self.ogg.packets, "duration_s": round(self.ogg.seconds, 3),
            "raw_items": self.raw_items, "bad_frames": self.bad_frames, **self.extra,
        }


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_meta(d: Path, m: dict):
    tmp = d / "meta.json.tmp"
    tmp.write_text(json.dumps(m, indent=2), encoding="utf-8")
    tmp.replace(d / "meta.json")


def read_meta(d: Path) -> dict:
    return json.loads((d / "meta.json").read_text(encoding="utf-8"))


def iter_raw(path: Path):
    with open(path, "rb") as f:
        if f.read(len(RAW_MAGIC)) != RAW_MAGIC:
            raise ValueError("not an omiraw file")
        while True:
            h = f.read(11)
            if not h:
                return
            kind, ts, n = struct.unpack("<BQH", h)
            data = f.read(n)
            if len(data) != n:
                raise ValueError("truncated omiraw file")
            yield kind, ts, data


def verify_playable(ogg: Path, expected_seconds: float, tolerance: float = 0.15) -> tuple[bool, str]:
    """Decodes the whole file with ffmpeg. Passes only with zero decode errors and a
    decoded length matching the frame count."""
    cmd = [config.ffmpeg_path(), "-v", "error", "-i", str(ogg), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0 or p.stderr.strip():
        return False, "decode errors: " + p.stderr.decode(errors="ignore")[:500]
    decoded = len(p.stdout) / 2 / 16000
    if abs(decoded - expected_seconds) > tolerance + expected_seconds * 0.001:
        return False, f"length mismatch: decoded {decoded:.2f}s, expected {expected_seconds:.2f}s"
    return True, f"ok, {decoded:.2f}s decoded"


def recover_unfinished() -> list[tuple[dict, Path]]:
    """After a crash or forced stop: rebuild original.ogg and meta.json from original.omiraw
    for any recording that was never closed. The raw file itself is never modified."""
    from . import protocol as P

    out = []
    for raw in config.RECORDINGS.rglob("original.omiraw"):
        d = raw.parent
        if (d / "meta.json").exists():
            continue
        if raw.stat().st_size <= len(RAW_MAGIC):  # nothing was ever captured: remove the empty folder
            try:
                from send2trash import send2trash
                send2trash(str(d))
            except Exception:
                pass
            continue
        asm = P.FrameAssembler()
        packets, items, first_ts = [], 0, None
        try:
            for kind, ts, data in iter_raw(raw):
                first_ts = first_ts or ts
                items += 1
                if kind == KIND_LIVE:
                    packets += asm.push(data)
                elif kind == KIND_RING:
                    packets += P.parse_record_frames(data)
        except ValueError:
            pass  # a torn final entry: keep everything before it
        packets += asm.flush()
        with open(d / "original.ogg", "wb") as fh:
            w = OggOpusWriter(fh)
            for p in packets:
                try:
                    w.write(p)
                except ValueError:
                    pass
            w.close()
        rid = d.name.replace(" ", "_")
        started = started_from_name(d.name) or datetime.fromtimestamp((first_ts or 0) / 1000)
        m = {"id": rid, "source": d.name.split(" ")[4] if d.name.count(" ") >= 4 else "live", "codec": None, "device": {},
             "started": started.isoformat(timespec="seconds"),
             "ended": None, "frames": w.packets, "duration_s": round(w.seconds, 3), "raw_items": items,
             "lost_notifications": asm.lost_notifications, "recovered_after_crash": True,
             "sha256_raw": sha256(raw), "sha256_ogg": sha256(d / "original.ogg")}
        write_meta(d, m)
        out.append((m, d))
    return out
