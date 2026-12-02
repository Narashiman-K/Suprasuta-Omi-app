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


def new_recording_dir(source: str, started: datetime | None = None) -> tuple[str, Path]:
    started = started or datetime.now()
    rid = started.strftime("%Y%m%d-%H%M%S") + "-" + source + "-" + uuid.uuid4().hex[:6]
    d = config.RECORDINGS / started.strftime("%Y") / started.strftime("%m") / started.strftime("%d") / rid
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
        self._raw.write(struct.pack("<BQH", kind, int(time.time() * 1000), len(data)) + data)
        self.raw_items += 1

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
