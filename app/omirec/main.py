"""Entry point: python -m omirec  (run from the app folder, see run.bat)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid
import webbrowser
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel

from . import config, speech
from .db import DB
from .device import DeviceManager
from .jobs import Worker

log = logging.getLogger("omirec")
ALLOWED_FILES = {"original.ogg", "original.flac", "review-full.mp3", "review-trimmed.mp3", "transcript.json", "meta.json", "mom.md"}


class App:
    def __init__(self, tray=True):
        config.ensure_dirs()
        self.settings = config.load_settings()
        self.keys = config.load_keys()
        self.db = DB()
        self.tray = None
        self.device = DeviceManager(self.settings, self.on_recording_closed, self.on_state, self.db)
        from .calls import CallRecorder
        self.calls = CallRecorder(self)
        # fast lane (MP3s, silence removal) never waits behind a long transcription
        self.fast = Worker(self.db, lambda: self.settings, self.keys, self.on_state, kinds=("prepare",))
        self.worker = Worker(self.db, lambda: self.settings, self.keys, self.on_state, exclude=("prepare",))
        if tray:
            from .tray import Tray
            self.tray = Tray(f"http://127.0.0.1:{self.settings['port']}",
                             {"toggle": self.toggle_live, "sync": self.sync_from_tray, "connect": self.toggle_connect, "quit": self.quit})
        self.loop: asyncio.AbstractEventLoop | None = None
        self.fw = {"status": "", "check": None, "busy": False, "pct": None, "result": None, "result_id": 0}
        self.device.on_found = self.remember

    def remember(self, address: str):
        self.settings["device_address"] = address
        config.save_settings(self.settings)
        log.info("pendant remembered: %s", address)

    async def firmware_update(self):
        from . import firmware
        self.fw["busy"] = True
        import re

        def say(m):
            self.fw["status"] = m
            p = re.search(r"(\d+)%", m)
            self.fw["pct"] = int(p.group(1)) if p else self.fw["pct"]
            log.info("firmware: %s", m)

        self.fw.update(pct=0, result=None)
        try:
            info = dict(self.device.info)
            chk = await asyncio.to_thread(lambda: firmware.check_installable(firmware.check(info)))
            self.fw["check"] = chk
            if not chk.get("update_available"):
                say(f"Already on the latest released firmware ({chk.get('current')}).")
                return
            if (self.device.state.get("battery") or 0) < 40:
                say("Charge the pendant above 40% before updating.")
                return
            say(f"Downloading official firmware {chk['latest']}")
            z = await asyncio.to_thread(firmware.download, chk["zip_url"])
            await asyncio.to_thread(firmware.read_package, z)  # validate before touching the pendant
            await self.device.release_for_update()
            say(await firmware.install(info["address"], z, chk["latest"], say))
            self.fw["pct"] = 100
        except firmware.UnsupportedPackage as e:
            say(str(e))
        except Exception as e:
            log.exception("firmware update failed")
            say(f"Update stopped: {e}. The pendant keeps its current firmware.")
        finally:
            self.fw["result"] = self.fw["status"]
            self.fw["result_id"] += 1
            self.fw["busy"] = False
            self.device.hold = False

    def on_state(self):
        if self.tray:
            c = getattr(self, "calls", None)
            self.tray.update({**self.device.state, "call": c.cur["label"] if c and c.cur else None})

    def on_recording_closed(self, meta: dict, d: Path):
        self.db.add_recording(meta, str(d), "captured")
        if meta.get("verified") is False:
            self.db.set_status(meta["id"], "check needed", meta.get("verify_note"))
        self.db.enqueue(meta["id"], "prepare", datetime.now())
        log.info("recording saved %s (%.1fs)", meta["id"], meta["duration_s"])

    def set_connected(self, on: bool):
        """Off: let go of the pendant so the phone can connect. Stays off (even after a restart)
        until Connect is pressed."""
        self.settings["auto_connect"] = on
        config.save_settings(self.settings)
        if on:
            self.device.poke()
        self.device._set(message="Connecting to pendant" if on else
                         "Pendant released. Your phone can connect to it now. Press Connect to take it back.")

    def toggle_connect(self):
        self.set_connected(not self.settings.get("auto_connect", True))

    def toggle_live(self):
        self.device.set_live(not self.device.state.get("recording"))

    def sync_from_tray(self):
        if self.loop:
            asyncio.run_coroutine_threadsafe(self.device.sync_storage(), self.loop)

    def quit(self):
        if self.loop:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)

    async def _shutdown(self):
        await self.calls.stop()  # finish a call recording properly before quitting
        await self.device.disconnect()
        self.worker.stop = True
        if self.tray:
            self.tray.stop()
        os._exit(0)


class Pick(BaseModel):
    address: str


class When(BaseModel):
    when: str = "now"


class Ids(BaseModel):
    ids: list[str]


class Name(BaseModel):
    label: str
    name: str
    also: list[list[str]] = []   # same-sounding voices in other recordings, named together


class VoiceIn(BaseModel):
    rec_id: str = ""
    label: str = ""
    name: str = ""
    also: list[list[str]] = []


class KeyIn(BaseModel):
    provider: str
    key: str = ""


class Select(BaseModel):
    provider: str
    model: str = ""
    ollama_url: str = ""


class Merge(BaseModel):
    src: str
    dst: str


class MergeIn(BaseModel):
    ids: list[str]
    fmt: str = "m4a"


class DayIn(BaseModel):
    day: str  # YYYY-MM-DD
    fmt: str = ""


class Mom(BaseModel):
    engine: str = "gemini"
    language: str = "English"


class Target(BaseModel):
    target: str = "English"


def build_api(app: App) -> FastAPI:
    from fastapi.staticfiles import StaticFiles
    api = FastAPI(title="Suprasuta Omi Recorder")
    static = Path(__file__).parent / "static"
    api.mount("/static", StaticFiles(directory=static), name="static")

    @api.get("/", response_class=HTMLResponse)
    def index():
        return (static / "index.html").read_text(encoding="utf-8")

    @api.get("/api/status")
    def status():
        q = app.db.q("SELECT kind, COUNT(*) n FROM jobs WHERE status IN ('queued','running') GROUP BY kind")
        from . import RELEASE
        return {"release": RELEASE, "firmware": app.fw, "worker2": app.fast.status, "autostart": autostart_path().exists(), "device": app.device.state, "info": app.device.info, "worker": app.worker.status,
                "cloud_warning": app.worker.cloud_warning, "queue": q,
                "address": app.settings.get("device_address"), "settings": app.settings, "calls": app.calls.status()}

    @api.post("/api/calls/start")
    async def call_start():
        if app.calls.cur:  # already recording this call: nothing to do
            return app.calls.status()
        await app.calls.start(app.calls.detected, manual=True)
        if not app.calls.cur:
            raise HTTPException(400, app.calls.error or "Could not start")
        return app.calls.status()

    @api.post("/api/calls/stop")
    async def call_stop():
        await app.calls.stop(by_user=True)
        return app.calls.status()

    @api.post("/api/device/scan")
    async def scan():
        return await app.device.scan()

    @api.post("/api/device/use")
    def use(p: Pick):
        app.settings["device_address"] = p.address
        config.save_settings(app.settings)
        return {"ok": True}

    @api.post("/api/quit")
    def quit_app():
        app.quit()
        return {"ok": True}

    @api.post("/api/device/connect/{on}")
    def connect(on: str):
        app.set_connected(on == "on")
        return {"auto_connect": app.settings["auto_connect"]}

    @api.post("/api/device/forget")
    def forget():
        app.settings["device_address"] = None
        config.save_settings(app.settings)
        return {"ok": True}

    @api.post("/api/firmware/check")
    async def fw_check():
        from . import firmware
        if not app.device.info:
            raise HTTPException(400, "Pendant not connected")
        info = dict(app.device.info)
        app.fw["check"] = await asyncio.to_thread(lambda: firmware.check_installable(firmware.check(info)))
        return app.fw["check"]

    @api.post("/api/firmware/update")
    async def fw_update():
        if app.fw["busy"]:
            return {"message": "Update already running"}
        if app.device.state.get("connection") != "connected":
            raise HTTPException(400, "Pendant not connected")
        c = app.fw.get("check") or {}
        if c.get("installable") is False:
            raise HTTPException(400, c.get("reason", "This update cannot be installed here"))
        app.fw.update(busy=True, pct=0, status="Starting update")
        asyncio.create_task(app.firmware_update())
        return {"message": "Update started"}

    @api.post("/api/autostart/{on}")
    def autostart(on: str):
        p = autostart_path()
        if on == "on":
            py = config.RUNTIME / "venv" / "Scripts" / "pythonw.exe"
            p.write_text(f'@start "" /d "{config.ROOT / "app"}" "{py}" -m omirec --no-browser\r\n', encoding="utf-8")
        elif p.exists():
            p.unlink()
        return {"autostart": p.exists()}

    @api.post("/api/live/{on}")
    def live(on: str):
        app.device.set_live(on == "on")
        return app.device.state

    @api.post("/api/sync")
    async def sync():
        if not app.device.client:
            app.device.poke()
            return {"message": "Pendant not connected yet; it syncs by itself once it connects."}
        if app.device.state.get("syncing"):
            return {"message": "A sync is already running (see the bar at the top)."}
        asyncio.create_task(app.device.sync_storage())  # runs in the background; the page stays usable
        return {"message": "Sync started. Progress shows in the bar at the top; you can keep using the app."}

    @api.post("/api/sync/stop")
    def sync_stop():
        app.device.stop_sync = True
        return {"ok": True}

    @api.get("/api/recordings")
    def recordings(day: str = "all"):
        """day: YYYY-MM-DD for one day (the page shows today by default), or 'all'."""
        if day != "all":
            return app.db.q("SELECT * FROM recordings WHERE substr(started,1,10)=? ORDER BY started DESC", (day[:10],))
        return app.db.q("SELECT * FROM recordings ORDER BY started DESC LIMIT 500")

    @api.get("/api/days")
    def days():
        """Days that have recordings (newest first), with counts; today is always included."""
        rows = app.db.q("SELECT substr(started,1,10) day, COUNT(*) n, SUM(COALESCE(speech_s,0)) speech_s, "
                        "SUM(status='no speech') silent FROM recordings GROUP BY day ORDER BY day DESC")
        today = datetime.now().date().isoformat()
        if not rows or rows[0]["day"] != today:
            rows.insert(0, {"day": today, "n": 0, "speech_s": 0, "silent": 0})
        from . import night
        for r in rows:
            r["transcript"] = night.transcript_path(r["day"]).exists()
        return rows

    @api.get("/api/recordings/{rid}")
    def recording(rid: str):
        r = app.db.q("SELECT * FROM recordings WHERE id=?", (rid,))
        if not r:
            raise HTTPException(404)
        t = Path(r[0]["path"]) / "transcript.json"
        tr = __import__("json").loads(t.read_text(encoding="utf-8")) if t.exists() else None
        if tr:  # labels and translations live in the DB too; keep them in step
            rows = app.db.q("SELECT t0,label,translation FROM segments WHERE rec_id=? ORDER BY t0", (rid,))
            for sg, row in zip(tr["segments"], rows):
                sg["label"], sg["translation"] = row["label"], row["translation"]
        files = [f for f in ALLOWED_FILES if (Path(r[0]["path"]) / f).exists()]
        mp = Path(r[0]["path"]) / "mom.json"
        mom = {"json": __import__("json").loads(mp.read_text(encoding="utf-8")),
               "markdown": (Path(r[0]["path"]) / "mom.md").read_text(encoding="utf-8")} if mp.exists() else None
        jobs = app.db.q("SELECT kind,status,run_after,error FROM jobs WHERE rec_id=? ORDER BY id DESC LIMIT 5", (rid,))
        return {"recording": r[0], "transcript": tr, "files": files, "jobs": jobs, "mom": mom,
                "speakers": app.db.q("SELECT label,speaker_id,score,sample_t0,sample_t1 FROM rec_speakers WHERE rec_id=?", (rid,))}

    @api.get("/files/{rid}/{name}")
    def file(rid: str, name: str):
        r = app.db.q("SELECT path FROM recordings WHERE id=?", (rid,))
        if not r or name not in ALLOWED_FILES:
            raise HTTPException(404)
        return FileResponse(Path(r[0]["path"]) / name)

    @api.post("/api/recordings/{rid}/process")
    def process(rid: str, w: When):
        from . import night
        if w.when in ("overnight", "tonight"):  # scheduled for the night window
            night.schedule(app.db, [rid], app.settings, app.keys)
            return {"ok": True, "run_after": night.window_start(app.settings).isoformat()}
        kind = "cloud" if w.when == "cloud" else "transcribe"
        app.db.enqueue(rid, kind, datetime.now(), priority=1)  # "Transcribe now": ahead of everything, any time
        app.db.set_status(rid, "queued (next)")
        return {"ok": True, "run_after": datetime.now().isoformat()}

    @api.post("/api/recordings/schedule")
    def schedule(x: Ids):
        from . import night
        n = night.schedule(app.db, x.ids, app.settings, app.keys)
        return {"scheduled": n, "at": night.window_start(app.settings).isoformat(timespec="minutes")}

    @api.get("/api/night")
    def night_status():
        from . import night
        s = app.settings
        return {"in_window": night.in_window(s), "start": s.get("night_start", 22), "end": s.get("night_end", 6),
                "auto": s.get("night_auto", True), "engine": night.kind_for(s, app.keys), "waiting": night.waiting(app.db),
                "next": night.window_start(s).isoformat(timespec="minutes"), "running": app.worker.status}

    @api.get("/api/day-transcript/{day}")
    def day_transcript(day: str):
        from . import night
        p = night.transcript_path(day[:10])
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="text/markdown", filename=p.name)

    @api.get("/api/recordings/{rid}/mp3/{kind}")
    def mp3(rid: str, kind: str):
        """Download the recording as MP3: 'full' = the whole raw recording, 'trimmed' = silence removed."""
        from . import audio
        r = app.db.q("SELECT path, started FROM recordings WHERE id=?", (rid,))
        if not r or kind not in ("full", "trimmed", "raw"):
            raise HTTPException(404)
        d = Path(r[0]["path"])
        f = d / f"review-{kind}.mp3"
        if kind == "full" and not f.exists():  # no clean copy kept: give the raw recording instead
            kind, f = "raw", d / "review-raw.mp3"
        if not f.exists():
            if kind == "trimmed":
                raise HTTPException(404, "Silence-trimmed MP3 not made yet")
            src = d / "original.ogg" if (d / "original.ogg").exists() else d / "original.flac"
            audio.mp3_from_file(src, f, app.settings.get("mp3_bitrate", "64k"))
        tag = {"full": " (clean)", "trimmed": " (clean, silence removed)", "raw": " (raw, as recorded)"}[kind]
        name = f"Omi {r[0]['started'].replace('T', ' ').replace(':', '-')}{tag}.mp3"
        return FileResponse(f, media_type="audio/mpeg", filename=name)

    def _delete(rid: str):
        from send2trash import send2trash
        r = app.db.q("SELECT path FROM recordings WHERE id=?", (rid,))
        if not r:
            return False
        p = Path(r[0]["path"])
        if p.exists():
            send2trash(str(p))  # Windows Recycle Bin: can be restored from there
        for t in ("segments", "rec_speakers", "jobs"):
            app.db.x(f"DELETE FROM {t} WHERE rec_id=?", (rid,))
        app.db.x("DELETE FROM recordings WHERE id=?", (rid,))
        log.info("recording %s moved to the Recycle Bin", rid)
        return True

    @api.delete("/api/recordings/{rid}")
    def delete_recording(rid: str):
        if not _delete(rid):
            raise HTTPException(404)
        return {"ok": True}

    @api.post("/api/recordings/delete-silent")
    def delete_silent(day: str = "all"):
        q, a = "SELECT id FROM recordings WHERE status='no speech'", ()
        if day != "all":
            q, a = q + " AND substr(started,1,10)=?", (day[:10],)
        ids = [x["id"] for x in app.db.q(q, a)]
        return {"deleted": sum(_delete(i) for i in ids)}

    # ---------------------------------------------------------------- AI connections (keys never returned)
    @api.get("/api/ai")
    def ai_info():
        from . import ai
        st = {"provider": app.settings.get("ai_provider", "gemini"), "models": app.settings.get("ai_models", {}),
              "ollama_url": app.settings.get("ollama_url"), "keys": ai.key_status(app.keys), "names": ai.PROVIDERS}
        try:
            st["ollama_models"] = ai.list_models("ollama", app.settings, app.keys)
        except Exception:
            st["ollama_models"] = None  # Ollama not running
        return st

    @api.get("/api/ai/models/{provider}")
    def ai_models(provider: str):
        from . import ai
        try:
            return ai.list_models(provider, app.settings, app.keys)
        except Exception as e:
            raise HTTPException(400, ai.safe(e))

    @api.post("/api/ai/key")
    def ai_key(k: KeyIn):
        from . import ai
        if k.provider not in ("gemini", "openai", "anthropic"):
            raise HTTPException(400)
        ai.set_key(k.provider, k.key or None)
        if not k.key:
            return {"ok": True, "message": "Key removed"}
        try:
            n = len(ai.list_models(k.provider, app.settings, app.keys))
            return {"ok": True, "message": f"Key saved and working ({n} models available)"}
        except Exception as e:
            return {"ok": False, "message": "Key saved, but the check failed: " + ai.safe(e)[:200]}

    @api.post("/api/ai/select")
    def ai_select(x: Select):
        from . import ai
        if x.provider not in ai.PROVIDERS:
            raise HTTPException(400)
        app.settings["ai_provider"] = x.provider
        models = dict(app.settings.get("ai_models") or {})
        if x.model:
            models[x.provider] = x.model
        app.settings["ai_models"] = models
        if x.ollama_url.startswith(("http://127.0.0.1", "http://localhost")):
            app.settings["ollama_url"] = x.ollama_url.rstrip("/")
        config.save_settings(app.settings)
        return {"ok": True}

    @api.post("/api/ai/test")
    async def ai_test():
        from . import ai
        try:
            txt, used = await asyncio.to_thread(ai.generate, "Reply with exactly: OK", app.settings, app.keys)
            return {"ok": True, "message": f"{used} answered: {txt.strip()[:40]}"}
        except Exception as e:
            return {"ok": False, "message": ai.safe(e)[:300]}

    @api.post("/api/merge")
    async def merge_sel(m: MergeIn):
        try:
            p = await asyncio.to_thread(merge_selection, app, m.ids, "mp3" if m.fmt == "mp3" else "m4a")
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])
        os.startfile(p.parent)
        return {"path": str(p)}

    @api.get("/api/merged")
    def merged_list():
        return app.db.q("SELECT * FROM merged ORDER BY started DESC")

    @api.get("/api/merged/{mid}/file")
    def merged_file(mid: str, dl: int = 0):
        r = app.db.q("SELECT path FROM merged WHERE id=?", (mid,))
        if not r or not Path(r[0]["path"]).exists():
            raise HTTPException(404)
        p = Path(r[0]["path"])
        return FileResponse(p, media_type="audio/mp4" if p.suffix == ".m4a" else "audio/mpeg",
                            filename=p.name if dl else None)

    @api.delete("/api/merged/{mid}")
    def merged_delete(mid: str):
        drop_merged(app, mid)
        return {"ok": True}

    @api.post("/api/daymaster")
    async def day_master(x: DayIn):
        p = await asyncio.to_thread(make_day_master, app, x.day, x.fmt or app.settings.get("day_master_format", "m4a"))
        if not p:
            raise HTTPException(400, "No speech recorded on that day yet")
        os.startfile(p.parent)
        return {"path": str(p)}

    @api.post("/api/recordings/{rid}/open-folder")
    def open_folder(rid: str):
        r = app.db.q("SELECT path FROM recordings WHERE id=?", (rid,))
        if not r:
            raise HTTPException(404)
        os.startfile(r[0]["path"])  # opens File Explorer on this PC
        return {"ok": True}

    @api.post("/api/recordings/{rid}/mom")
    def mom(rid: str, m: Mom):
        r = app.db.q("SELECT path FROM recordings WHERE id=?", (rid,))
        if not r or not (Path(r[0]["path"]) / "transcript.json").exists():
            raise HTTPException(400, "Transcribe the recording first")
        lang = (m.language or "English").replace(":", " ").strip()[:30]
        from . import ai
        eng = m.engine if m.engine in ai.PROVIDERS else "current"
        app.db.enqueue(rid, f"mom:{eng}:{lang}", datetime.now())
        return {"ok": True}

    @api.post("/api/recordings/{rid}/voices")
    def recheck_voices(rid: str):
        app.db.enqueue(rid, "voices", datetime.now())
        return {"ok": True}

    @api.post("/api/recordings/{rid}/translate")
    def translate(rid: str, t: Target):
        app.db.enqueue(rid, f"translate:{t.target}", datetime.now())
        return {"ok": True}

    @api.post("/api/recordings/{rid}/name")
    def name(rid: str, n: Name):
        r = app.db.q("SELECT path FROM recordings WHERE id=?", (rid,))
        if not r or not n.name.strip():
            raise HTTPException(400)
        speech.name_speaker(app.db, rid, n.label, n.name, Path(r[0]["path"]),
                            float(app.settings.get("voiceprint_match", 0.65)), also=n.also)
        return {"ok": True}

    @api.get("/api/speakers/{sid}/samples")
    def speaker_samples(sid: int):
        from . import voices
        return voices.samples_of(app.db, sid)

    @api.delete("/api/samples/{sample_id}")
    def sample_drop(sample_id: int):
        from . import voices
        voices.drop_sample(app.db, sample_id, float(app.settings.get("voiceprint_match", 0.65)))
        return {"ok": True}

    @api.post("/api/samples/{sample_id}/move")
    def sample_move(sample_id: int, v: VoiceIn):
        from . import voices
        if not v.name.strip():
            raise HTTPException(400)
        voices.move_sample(app.db, sample_id, v.name, float(app.settings.get("voiceprint_match", 0.65)))
        return {"ok": True}

    @api.post("/api/voices/reject")
    def voice_reject(v: VoiceIn):
        from . import voices
        voices.reject(app.db, v.rec_id, v.label, v.name, v.also)
        return {"ok": True}

    @api.post("/api/voices/skip")
    def voice_skip(v: VoiceIn):
        from . import voices
        voices.skip(app.db, [(v.rec_id, v.label), *[tuple(x) for x in v.also]])
        return {"ok": True}

    @api.get("/api/unknown-voices")
    def unknown():
        from . import voices
        return voices.unknown_groups(app.db)

    @api.get("/api/speakers")
    def speakers():
        return app.db.q("SELECT s.id, s.name, COUNT(v.id) samples FROM speakers s LEFT JOIN voice_samples v "
                        "ON v.speaker_id=s.id GROUP BY s.id ORDER BY s.name")

    @api.post("/api/speakers/merge")
    def merge(m: Merge):
        speech.merge_people(app.db, m.src.strip(), m.dst.strip())
        return {"ok": True}

    @api.post("/api/settings")
    def settings(s: dict):
        for k, v in s.items():
            if k in config.DEFAULTS:
                app.settings[k] = v
        config.save_settings(app.settings)
        return app.settings

    @api.get("/api/log", response_class=PlainTextResponse)
    def logtail():
        return "\n".join(config.LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]) if config.LOG_PATH.exists() else ""

    return api


def _save_merged(app, recs, out: Path, fmt: str, kind: str):
    """Write the merged file and list it (one row per file; re-making a file updates its row)."""
    from . import merge
    merge.merge(recs, out, fmt, title=out.stem)
    recs = sorted(recs, key=lambda r: r["started"])
    old = app.db.q("SELECT id FROM merged WHERE path=?", (str(out),))
    mid = old[0]["id"] if old else "m-" + uuid.uuid4().hex[:10]
    app.db.x("INSERT OR REPLACE INTO merged VALUES(?,?,?,?,?,?,?,?,?,?)",
             (mid, recs[0]["started"][:10], kind, fmt, str(out), json.dumps([r["id"] for r in recs]),
              recs[0]["started"], recs[-1]["started"], merge._probe_seconds(out), datetime.now().isoformat(timespec="seconds")))
    log.info("%s written: %s (%d recordings)", kind, out, len(recs))
    return out


def drop_merged(app, mid: str):
    """Merged files are copies, but they still go to the Recycle Bin rather than being erased."""
    from send2trash import send2trash
    r = app.db.q("SELECT path FROM merged WHERE id=?", (mid,))
    if r and Path(r[0]["path"]).exists():
        send2trash(r[0]["path"])
    app.db.x("DELETE FROM merged WHERE id=?", (mid,))


def merge_selection(app, ids: list[str], fmt: str) -> Path:
    """ids can mix recordings and earlier merged files. A merged file stands for its recordings, so adding
    recordings to it re-makes it from the originals (no quality lost, no recording twice) and the older
    merged selection is replaced. Day masters are never replaced this way."""
    from . import merge
    rec_ids, replaced = [], []
    for i in ids:
        if i.startswith("m-"):
            m = app.db.q("SELECT * FROM merged WHERE id=?", (i,))
            if m:
                rec_ids += json.loads(m[0]["parts"] or "[]")
                if m[0]["kind"] == "selection":
                    replaced.append(m[0])
        else:
            rec_ids.append(i)
    recs = [r[0] for r in (app.db.q("SELECT * FROM recordings WHERE id=?", (i,)) for i in dict.fromkeys(rec_ids)) if r]
    if len(recs) < 2:
        raise ValueError("Choose at least two recordings (or a merged file and more recordings)")
    out = merge.selection_path(recs, fmt)
    _save_merged(app, recs, out, fmt, "selection")
    for m in replaced:
        if m["path"] != str(out):
            drop_merged(app, m["id"])
    return out


def make_day_master(app, day: str, fmt: str):
    """All recordings of one day with speech, merged into 'Merged\\<day> master.<fmt>'."""
    from . import merge
    recs = app.db.q("SELECT * FROM recordings WHERE substr(started,1,10)=? AND COALESCE(speech_s,0) >= 0.5", (day,))
    if not recs:
        return None
    return _save_merged(app, recs, merge.day_master_path(datetime.fromisoformat(day), fmt), fmt, "master")


async def night_loop(app):
    """In the night window: queue every new recording with speech (calls first). Checked every 5 minutes."""
    from . import night
    while True:
        try:
            await asyncio.to_thread(night.auto_queue, app.db, app.settings, app.keys)
        except Exception:
            log.exception("night queue")
        await asyncio.sleep(300)


async def day_master_loop(app):
    """After the overnight hour, (re)make yesterday's and older masters that are missing or out of date."""
    from . import merge
    while True:
        await asyncio.sleep(900)
        s = app.settings
        if not s.get("day_master_auto", True) or datetime.now().hour < s.get("overnight_hour", 1):
            continue
        today = datetime.now().date().isoformat()
        for r in app.db.q("SELECT substr(started,1,10) d, MAX(started) last FROM recordings "
                          "WHERE COALESCE(speech_s,0) >= 0.5 GROUP BY d"):
            if r["d"] >= today:
                continue
            fmt = s.get("day_master_format", "m4a")
            out = merge.day_master_path(datetime.fromisoformat(r["d"]), fmt)
            paths = [Path(x["path"]) / "review-trimmed.mp3" for x in app.db.q(
                "SELECT path FROM recordings WHERE substr(started,1,10)=? AND COALESCE(speech_s,0) >= 0.5", (r["d"],))]
            newest = max((p.stat().st_mtime for p in paths if p.exists()), default=0)
            if not out.exists() or out.stat().st_mtime < newest:
                try:
                    await asyncio.to_thread(make_day_master, app, r["d"], fmt)
                except Exception:
                    log.exception("day master failed for %s", r["d"])


def autostart_path() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Suprasuta Omi Recorder.cmd"


async def amain(no_browser=False):
    import uvicorn
    app = App()
    app.loop = asyncio.get_running_loop()
    from .archive import recover_unfinished
    for meta, d in recover_unfinished():
        log.warning("recovered unfinished recording %s (%.1fs)", meta["id"], meta["duration_s"])
        app.on_recording_closed(meta, d)
    await asyncio.to_thread(app.calls.recover)
    app.fast.start()
    app.worker.start()
    server = uvicorn.Server(uvicorn.Config(build_api(app), host="127.0.0.1", port=app.settings["port"], log_level="warning"))
    if not no_browser:
        app.loop.call_later(1.5, webbrowser.open, f"http://127.0.0.1:{app.settings['port']}")
    await asyncio.gather(server.serve(), app.device.run(), day_master_loop(app), app.calls.run(), night_loop(app))


def main():
    config.ensure_dirs()
    # already running (it starts with Windows)? Then just show it and leave: a second copy cannot use the same
    # address and would otherwise linger in the background
    try:
        import json as _json
        import socket
        port = int(_json.loads(config.SETTINGS_PATH.read_text(encoding="utf-8")).get("port", 8765)) \
            if config.SETTINGS_PATH.exists() else 8765
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            if "--no-browser" not in sys.argv:
                webbrowser.open(f"http://127.0.0.1:{port}")
            return
    except OSError:
        pass
    if os.name == "nt":  # never let a crashing helper (ffmpeg) pop up a Windows error dialog
        import ctypes
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
    # pythonw.exe (no console) has no stdout/stderr; give them somewhere to go
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(config.DATA / "stderr.log", "a", encoding="utf-8", buffering=1)
    h = RotatingFileHandler(config.LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h, logging.StreamHandler()],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(amain(no_browser="--no-browser" in sys.argv))
    except BaseException:
        logging.getLogger("omirec").exception("the app stopped")
    finally:
        os._exit(0)  # never leave background threads running after the app has stopped


if __name__ == "__main__":
    main()
