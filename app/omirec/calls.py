"""Call recording on Windows.

Finding a call: CallCapture --watch asks Windows every second which programs have an active microphone
session (the same information the volume mixer uses). When a call app starts using the microphone, recording starts by itself and the tray
icon shows it; a few seconds after the app lets go of the microphone, recording stops. A browser counts only
when one of its windows shows a call site (Meet, Teams, Zoom, Webex, WhatsApp, Telegram, Zoho, Jitsi); once
started it keeps recording while the browser holds the microphone, even if you switch tabs.

What is recorded: two tracks kept apart by CallCapture.exe: your microphone ("You") and only the call app's own
sound (the other people). Notifications and music from other apps stay out. Both tracks are written to disk as
they arrive, so a crash loses at most a second, and they are lined up by their time stamps at the end.

What is kept, in the usual day folder (source "call-<app>"):
  original.flac  both tracks (left: you, right: the call), lossless at 16 kHz (the rate transcription uses),
                 about 110 MB an hour. With the "opus" setting instead: original.ogg (about 25 MB an hour) plus
                 mix.ogg, the one clear track for transcription (each moment takes whichever side is speaking)
  channels.npy   loudness of each side every 50 ms, used to label your lines as you
"""
from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import re
import struct
import subprocess
import threading
import time
import winreg
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import numpy as np

from . import config
from .archive import new_recording_dir, read_meta, verify_playable, write_meta

log = logging.getLogger("omirec.calls")

HELPER = config.RUNTIME / "bin" / "CallCapture.exe"
SR = 48000
FRAME = 0.05            # loudness step stored in channels.npy
STOP_GRACE = 6.0        # seconds without the microphone before a call counts as ended
CAM = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"

APPS = {  # id: (shown name, program names, Store app key prefixes)
    "teams": ("Microsoft Teams", ("ms-teams.exe", "teams.exe"), ("MSTeams_", "MicrosoftTeams_")),
    "zoom": ("Zoom", ("zoom.exe",), ()),
    "zoho": ("Zoho Meeting", ("zohomeeting.exe",), ()),
    "webex": ("Webex", ("webex.exe", "ciscocollabhost.exe", "atmgr.exe", "webexhost.exe"), ("Cisco.Webex",)),
    "whatsapp": ("WhatsApp", ("whatsapp.exe", "whatsapp.root.exe"), ("5319275A.WhatsAppDesktop_",)),
    "telegram": ("Telegram", ("telegram.exe",), ("TelegramMessengerLLP.TelegramDesktop_",)),
    "phonelink": ("Phone Link", ("phoneexperiencehost.exe",), ("Microsoft.YourPhone_",)),
}
BROWSERS = ("msedge.exe", "brave.exe", "chrome.exe", "firefox.exe", "opera.exe", "vivaldi.exe")
SITES = [("meet", "Google Meet", r"\bMeet\b|meet\.google"), ("teams", "Microsoft Teams", r"\bTeams\b"),
         ("zoom", "Zoom", r"\bZoom\b"), ("webex", "Webex", r"\bWebex\b"), ("whatsapp", "WhatsApp", r"WhatsApp"),
         ("telegram", "Telegram", r"\bTelegram\b"), ("zoho", "Zoho Meeting", r"\bZoho\b"), ("jitsi", "Jitsi", r"\bJitsi\b")]
APP_CHOICES = {**{k: v[0] for k, v in APPS.items()}, "meet": "Google Meet (browser)"}


# ------------------------------------------------------------------ detection
def mic_in_use() -> list[str]:
    """Programs (lower-case .exe names) and Store apps (package names) using the microphone right now."""
    out = []
    for sub, packaged in ((CAM, True), (CAM + r"\NonPackaged", False)):
        try:
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub)
        except OSError:
            continue
        with k:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if name == "NonPackaged":
                    continue
                try:
                    with winreg.OpenKey(k, name) as kk:
                        start = winreg.QueryValueEx(kk, "LastUsedTimeStart")[0]
                        stop = winreg.QueryValueEx(kk, "LastUsedTimeStop")[0]
                except OSError:
                    continue
                if start and stop == 0:
                    out.append(name if packaged else name.split("#")[-1].lower())
    return out


def _uses(users, exes, pkgs) -> bool:
    return any(u in exes for u in users) or any(u.startswith(p) for u in users for p in pkgs)


def _windows() -> list[tuple[int, str]]:
    user32 = ctypes.windll.user32
    res = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _):
        if user32.IsWindowVisible(h):
            n = user32.GetWindowTextLengthW(h)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(h, buf, n + 1)
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
                res.append((pid.value, buf.value))
        return True
    user32.EnumWindows(cb, 0)
    return res


def _root_pid(names) -> int | None:
    import psutil
    procs = [p for p in psutil.process_iter(["pid", "name", "ppid", "create_time"]) if (p.info["name"] or "").lower() in names]
    if not procs:
        return None
    pids = {p.info["pid"] for p in procs}
    roots = [p for p in procs if p.info["ppid"] not in pids] or procs
    return min(roots, key=lambda p: p.info["create_time"] or 0).info["pid"]


def _browser_root(pid: int) -> int:
    import psutil
    try:
        p = psutil.Process(pid)
        name = p.name().lower()
        while p.parent() and p.parent().name().lower() == name:
            p = p.parent()
        return p.pid
    except Exception:
        return pid


def _chain(pid: int) -> list[tuple[int, str]]:
    """The process and its parents: (pid, lower-case program name)."""
    import psutil
    out = []
    try:
        p = psutil.Process(pid)
        while p is not None and len(out) < 8:
            out.append((p.pid, p.name().lower()))
            p = p.parent()
    except Exception:
        pass
    return out


def detect(s: dict, pids: list[int] | None) -> dict | None:
    """pids: processes with an active microphone session (from the watcher). None: watcher not running, so
    fall back to Windows' microphone-use record (only updated by some Windows builds while in use)."""
    on = s.get("call_apps") or {}
    mode = "system" if s.get("call_capture") == "system" else "process"
    if pids is None:
        users = mic_in_use()
        for aid, (label, exes, pkgs) in APPS.items():
            if on.get(aid, True) and _uses(users, exes, pkgs):
                pid = _root_pid(exes)
                return {"id": aid, "label": label, "pid": pid, "mode": "system" if aid == "phonelink" or not pid else mode,
                        "exes": list(exes), "root": pid}
        return None
    chains = [c for c in (_chain(p) for p in pids) if c and c[0][1] != "callcapture.exe"]
    for aid, (label, exes, _pkgs) in APPS.items():
        if not on.get(aid, True):
            continue
        for ch in chains:
            hits = [pid for pid, n in ch if n in exes]
            if hits:
                return {"id": aid, "label": label, "pid": hits[-1], "root": hits[-1], "exes": list(exes),
                        "mode": "system" if aid == "phonelink" else mode}
    if s.get("call_browsers", True):
        wins = None
        for ch in chains:
            hits = [(pid, n) for pid, n in ch if n in BROWSERS]
            if not hits:
                continue
            root, name = hits[-1]
            wins = wins if wins is not None else _windows()
            for wp, title in wins:
                if wp != root:
                    continue
                for sid, label, rx in SITES:
                    if on.get(sid, True) and re.search(rx, title, re.I):
                        return {"id": sid + "-web", "label": label + " (browser)", "pid": root, "root": root,
                                "exes": [name], "mode": mode, "title": title[:120]}
    return None


def still_using(cur: dict, pids: list[int] | None) -> bool:
    if pids is None:
        return _uses(mic_in_use(), set(cur["exes"]), tuple(APPS.get(cur["id"], ("", (), ()))[2]))
    for p in pids:
        ch = _chain(p)
        if any(pid == cur.get("root") or (n in cur["exes"] and not cur["id"].endswith("-web")) for pid, n in ch):
            return True
    return False


# ------------------------------------------------------------------ files
def read_cap(p: Path):
    """[(QPC time in 100 ns, int16 samples)], sample rate. Tolerates a cut-off last block."""
    if not p.exists():
        return [], SR
    b = p.read_bytes()
    if b[:8] != b"OMICAP1\n":
        return [], SR
    sr = struct.unpack("<i", b[8:12])[0]
    i, out = 12, []
    while i + 12 <= len(b):
        t, n = struct.unpack("<qi", b[i:i + 12])
        i += 12
        if n < 0 or i + 2 * n > len(b):
            break
        out.append((t, np.frombuffer(b[i:i + 2 * n], dtype="<i2")))
        i += 2 * n
    return out, sr


def _track(blocks, sr, t0, n):
    x = np.zeros(n, dtype=np.int16)
    for t, a in blocks:
        if sr != SR:  # the helper normally delivers 48 kHz; resample anything else simply
            a = np.interp(np.arange(int(len(a) * SR / sr)) * sr / SR, np.arange(len(a)), a).astype(np.int16)
        i = int(round((t - t0) * SR / 1e7))
        if i < n:
            x[i:i + len(a)] = a[:n - i]
    return x


def _energy(x):
    f = int(SR * FRAME)
    m = len(x) // f
    return np.sqrt(np.mean((x[:m * f].astype(np.float32) / 32768.0).reshape(m, f) ** 2, axis=1)) if m else np.zeros(0)


def _encode(pcm: np.ndarray, ch: int, out: Path, bitrate: str):
    """Opus (.ogg) at the given bitrate, or lossless FLAC at 16 kHz (.flac, the rate transcription uses)."""
    tmp = out.with_suffix(".tmp.s16le")
    pcm.astype("<i2").tofile(tmp)
    part = out.with_name(out.stem + ".part" + out.suffix)
    codec = (["-c:a", "flac", "-ar", "16000", "-sample_fmt", "s16", "-compression_level", "8"] if out.suffix == ".flac"
             else ["-c:a", "libopus", "-b:a", bitrate, "-application", "audio"])
    try:
        subprocess.run([config.ffmpeg_path(), "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", str(ch), "-i", str(tmp),
                        *codec, str(part)], check=True, timeout=7200, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        part.replace(out)
    finally:
        tmp.unlink(missing_ok=True)


def _active_s(x: np.ndarray, thr: float = 0.003) -> float:
    return float((_energy(x) > thr).sum() * FRAME)


def _gain(x: np.ndarray, target: float = 0.06, most: float = 20.0) -> float:
    """Level correction for one side: brings its speech to a normal level (median speech RMS about -24 dBFS),
    never more than 20x and never so much that the loudest moment clips. The original file is not changed."""
    e = _energy(x)
    act = e[e > 0.002]
    if len(act) < 20:
        return 1.0
    peak = float(np.abs(x).max()) / 32768.0 or 1e-6
    return round(float(max(1.0, min(target / float(np.median(act)), most, 0.9 / peak))), 2)


def finalize(folder: Path, s: dict) -> dict | None:
    """Lines up the two tracks and writes the files. Returns the finished meta, or None for a call shorter
    than the minimum (sent to the Recycle Bin). The raw tracks are removed only after the result plays back."""
    meta = read_meta(folder)
    mic, sr1 = read_cap(folder / "mic.cap")
    app, sr2 = read_cap(folder / "app.cap")
    rest, sr3 = read_cap(folder / "rest.cap")
    if not mic and not app and not rest:
        n = 0
    else:
        firsts = [b[0][0] for b in (mic, app, rest) if b]
        t0 = min(firsts)
        ends = [b[-1][0] + int(len(b[-1][1]) * 1e7 / sr) for b, sr in ((mic, sr1), (app, sr2), (rest, sr3)) if b]
        n = int(round((max(ends) - t0) * SR / 1e7))
    dur = n / SR
    if dur < float(s.get("call_min_s", 15)):
        from send2trash import send2trash
        send2trash(str(folder))
        log.info("call shorter than %.0f s discarded (%.1f s)", float(s.get("call_min_s", 15)), dur)
        return None
    L, R = _track(mic, sr1, t0, n), _track(app, sr2, t0, n)
    if rest:  # the call app's own track was (nearly) silent: its sound is played by another process; use the backup
        X = _track(rest, sr3, t0, n)
        a_app, a_all = _active_s(R), _active_s(X)
        if a_all > 2.0 and a_app < 0.5 * a_all:
            R = X
            meta["capture"] = "all sound except this app (the call app's own track was silent)"
            log.info("call %s: app track had %.0f s of sound, backup %.0f s; using the backup", meta["id"], a_app, a_all)
    gL, gR = _gain(L), _gain(R)
    flac = s.get("call_format", "flac") != "opus"
    orig = folder / ("original.flac" if flac else "original.ogg")
    _encode(np.stack([L, R], 1).reshape(-1), 2, orig, s.get("call_bitrate", "56k"))
    eL, eR = _energy(L) * gL, _energy(R) * gR  # loudness after level correction
    np.save(folder / "channels.npy", np.stack([eL, eR]).astype(np.float16))
    if not flac:  # with Opus, keep the one clear track for transcription; with FLAC it is made when needed
        from .audio import side_mix
        mix = side_mix(L, R, SR, eL, eR, FRAME, gL, gR)
        _encode(np.clip(mix, -32768, 32767).astype(np.int16), 1, folder / "mix.ogg", "48k")
    ok, note = verify_playable(orig, dur)
    if ok:
        for f in ("mic.cap", "app.cap", "rest.cap"):
            (folder / f).unlink(missing_ok=True)
    meta.update(duration_s=round(dur, 2), ended=datetime.fromisoformat(meta["started"]).timestamp() + dur,
                verified=ok, verify_note=None if ok else note, status="saved", format=orig.suffix[1:], gain_you=gL, gain_others=gR,
                you_s=round(float((eL > 0.01).sum() * FRAME), 1), others_s=round(float((eR > 0.01).sum() * FRAME), 1))
    meta["ended"] = datetime.fromtimestamp(meta["ended"]).isoformat(timespec="seconds")
    write_meta(folder, meta)
    return meta


def unfinished() -> list[Path]:
    """Call folders left by a crash or power cut: tracks on disk but no finished file."""
    return [d for d in config.RECORDINGS.glob("*/*") if d.is_dir() and " call-" in d.name
            and (d / "meta.json").exists() and not (d / "original.ogg").exists() and not (d / "original.flac").exists()
            and any((d / f).exists() for f in ("mic.cap", "app.cap", "rest.cap"))]


# ------------------------------------------------------------------ recorder
class CallRecorder:
    def __init__(self, app):
        self.app = app
        self.cur: dict | None = None
        self.detected: dict | None = None
        self.levels = {"mic": 0.0, "app": 0.0}
        self.last: dict | None = None
        self.error = ""
        self.busy = False
        self.suppress = None  # a call the owner stopped by hand: do not restart it until that call ends
        self.mic_pids: list[int] | None = None  # processes using a microphone right now (watcher)
        self.render_pids: list[int] = []        # processes playing sound right now (for diagnosis)
        self._watch = None

    @property
    def s(self):
        return self.app.settings

    def status(self) -> dict:
        c = self.cur
        if self.last is None:  # after a restart: the newest call recording on disk
            r = self.app.db.q("SELECT id, source, started, duration_s FROM recordings WHERE source LIKE 'call-%' "
                              "ORDER BY started DESC LIMIT 1")
            self.last = {"id": r[0]["id"], "app": r[0]["source"][5:].replace("-web", " (browser)").title(),
                         "seconds": r[0]["duration_s"], "started": r[0]["started"]} if r else {}
        return {"enabled": self.s.get("calls_enabled", True), "auto": self.s.get("calls_auto", True),
                "helper": HELPER.exists(), "recording": bool(c), "saving": self.busy,
                "app": c["label"] if c else None, "manual": bool(c and c["manual"]), "mode": c["mode"] if c else None,
                "seconds": round(time.time() - c["t"]) if c else 0, "levels": self.levels if c else None,
                "detected": self.detected["label"] if self.detected else None, "last": self.last or None, "error": self.error,
                "apps": APP_CHOICES}

    def _watcher(self):
        """CallCapture --watch: which processes have an active microphone session, every second."""
        import json
        if self._watch and self._watch.poll() is None:
            return
        if not HELPER.exists():
            self.mic_pids = None
            return
        p = subprocess.Popen([str(HELPER), "--watch", "--parent", str(os.getpid())], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._watch = p

        def read():
            for line in p.stdout:
                try:
                    j = json.loads(line)
                    if j.get("ev") == "mic":
                        self.mic_pids = j["pids"]
                        self.render_pids = j.get("render", [])
                except Exception:
                    pass
            self.mic_pids = None
        threading.Thread(target=read, daemon=True).start()

    async def run(self):
        miss = 0.0
        while True:
            await asyncio.sleep(2)
            self._watcher()
            if not self.s.get("calls_enabled", True) and not self.cur:
                self.detected = None
                continue
            try:
                pids = None if self.mic_pids is None else list(self.mic_pids)
                self.detected = await asyncio.to_thread(detect, self.s, pids)
                if not self.detected or (self.suppress and self.detected["id"] != self.suppress):
                    self.suppress = None
                if self.cur:  # note which processes play sound during the call (shows where an app's call audio comes from)
                    seen = self.cur.setdefault("render_seen", {})
                    for p in self.render_pids:
                        if p not in seen:
                            ch = _chain(p)
                            seen[p] = "" if not ch or ch[0][1] == "callcapture.exe" else " < ".join(n for _, n in ch[:4])
                if self.cur and not self.cur["manual"]:
                    alive = self.cur["proc"].poll() is None
                    using = alive and await asyncio.to_thread(still_using, self.cur, pids)
                    miss = 0.0 if using else miss + 2
                    if miss >= STOP_GRACE or not alive:
                        miss = 0.0
                        await self.stop()
                elif (not self.cur and self.detected and self.s.get("calls_auto", True) and not self.busy
                      and self.detected["id"] != self.suppress):
                    await self.start(self.detected)
            except Exception as e:
                log.exception("call watcher")
                self.error = str(e)[:200]

    def _spawn(self, folder: Path, d: dict, system: bool):
        args = [str(HELPER), "--mic", str(folder / "mic.cap"), "--app", str(folder / "app.cap"), "--parent", str(os.getpid())]
        args += ["--system"] if system or not d.get("pid") else ["--pid", str(d["pid"]), "--rest", str(folder / "rest.cap")]
        p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        first = p.stdout.readline()
        if '"error"' in first or not first:
            p.kill()
            return None, first
        return p, first

    async def start(self, d: dict | None = None, manual: bool = False):
        if self.cur or not HELPER.exists():
            if not HELPER.exists():
                self.error = "Call capture helper is missing. Run scripts\\setup.ps1 again."
            return
        d = d or {"id": "manual", "label": "Laptop sound", "pid": None, "mode": "system", "exes": []}
        started = datetime.now()
        rid, folder = new_recording_dir("call-" + d["id"], started)
        system = d["mode"] == "system"
        p, first = await asyncio.to_thread(self._spawn, folder, d, system)
        if p is None and not system:  # the app's own sound could not be opened: fall back to all laptop sound
            log.warning("app-only capture failed (%s); using all laptop sound", first.strip())
            system = True
            p, first = await asyncio.to_thread(self._spawn, folder, d, True)
        if p is None:
            self.error = "Could not start call recording: " + first.strip()[:200]
            from send2trash import send2trash
            send2trash(str(folder))
            return
        self.error = ""
        meta = {"id": rid, "source": "call-" + d["id"], "started": started.isoformat(timespec="seconds"), "kind": "call",
                "app": d["label"], "capture": "all laptop sound" if system else "call app only",
                "window": d.get("title"), "status": "recording", "duration_s": 0}
        write_meta(folder, meta)
        self.cur = {**d, "rid": rid, "folder": folder, "proc": p, "t": time.time(), "manual": manual,
                    "mode": "system" if system else "process"}
        threading.Thread(target=self._read_levels, args=(p,), daemon=True).start()
        log.info("call recording started: %s (%s) -> %s", d["label"], self.cur["mode"], folder)
        if self.s.get("call_pause_pendant", True):
            await self.app.device.pause_for_call(True)
        self.app.on_state()

    def _read_levels(self, p):
        import json
        for line in p.stdout:
            try:
                j = json.loads(line)
                if j.get("ev") == "level":
                    self.levels = {"mic": j["mic"], "app": j["app"]}
                elif j.get("ev") == "error":
                    self.error = j.get("msg", "")[:200]
            except Exception:
                pass

    async def stop(self, by_user: bool = False):
        c, self.cur = self.cur, None
        if not c:
            return
        if by_user and self.detected:
            self.suppress = self.detected["id"]
        self.busy = True
        try:
            try:
                c["proc"].stdin.write("stop\n")
                c["proc"].stdin.flush()
            except Exception:
                pass
            try:
                await asyncio.to_thread(c["proc"].wait, 10)
            except Exception:
                c["proc"].kill()
            await self.app.device.pause_for_call(False)
            self.app.on_state()
            try:
                m = read_meta(c["folder"])
                m["sound_from"] = sorted(set(v for v in c.get("render_seen", {}).values() if v))
                m["app_pid"] = c.get("pid")
                write_meta(c["folder"], m)
            except Exception:
                pass
            meta = await asyncio.to_thread(finalize, c["folder"], self.s)
            if meta:
                self.app.on_recording_closed(meta, c["folder"])
                self.last = {"id": meta["id"], "app": meta["app"], "seconds": meta["duration_s"], "started": meta["started"]}
            log.info("call recording stopped: %s", c["label"])
        except Exception as e:
            log.exception("finishing the call recording failed")
            self.error = f"Saving the call failed: {e}. The raw tracks are kept and will be finished at the next start."
        finally:
            self.busy = False
            self.app.on_state()

    def recover(self):
        for d in unfinished():
            try:
                meta = finalize(d, self.s)
                if meta:
                    self.app.on_recording_closed(meta, d)
                    log.info("unfinished call recovered: %s", d)
            except Exception:
                log.exception("could not recover call %s", d)
