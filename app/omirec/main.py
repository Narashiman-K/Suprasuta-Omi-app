"""Entry point: python -m omirec  (run from the app folder, see run.bat)."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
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
ALLOWED_FILES = {"original.ogg", "review-full.mp3", "review-trimmed.mp3", "transcript.json", "meta.json"}


class App:
    def __init__(self, tray=True):
        config.ensure_dirs()
        self.settings = config.load_settings()
        self.keys = config.load_keys()
        self.db = DB()
        self.tray = None
        self.device = DeviceManager(self.settings, self.on_recording_closed, self.on_state)
        self.worker = Worker(self.db, lambda: self.settings, self.keys, self.on_state)
        if tray:
            from .tray import Tray
            self.tray = Tray(f"http://127.0.0.1:{self.settings['port']}",
                             {"toggle": self.toggle_live, "sync": self.sync_from_tray, "quit": self.quit})
        self.loop: asyncio.AbstractEventLoop | None = None

    def on_state(self):
        if self.tray:
            self.tray.update(self.device.state)

    def on_recording_closed(self, meta: dict, d: Path):
        self.db.add_recording(meta, str(d), "captured")
        if meta.get("verified") is False:
            self.db.set_status(meta["id"], "check needed", meta.get("verify_note"))
        self.db.enqueue(meta["id"], "prepare", datetime.now())
        log.info("recording saved %s (%.1fs)", meta["id"], meta["duration_s"])

    def toggle_live(self):
        self.device.set_live(not self.device.state.get("recording"))

    def sync_from_tray(self):
        if self.loop:
            asyncio.run_coroutine_threadsafe(self.device.sync_storage(), self.loop)

    def quit(self):
        if self.loop:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)

    async def _shutdown(self):
        await self.device.disconnect()
        self.worker.stop = True
        if self.tray:
            self.tray.stop()
        os._exit(0)


class Pick(BaseModel):
    address: str


class When(BaseModel):
    when: str = "now"


class Name(BaseModel):
    label: str
    name: str


class Target(BaseModel):
    target: str = "English"


def build_api(app: App) -> FastAPI:
    api = FastAPI(title="Suprasuta Omi Recorder")
    static = Path(__file__).parent / "static"

    @api.get("/", response_class=HTMLResponse)
    def index():
        return (static / "index.html").read_text(encoding="utf-8")

    @api.get("/api/status")
    def status():
        q = app.db.q("SELECT kind, COUNT(*) n FROM jobs WHERE status IN ('queued','running') GROUP BY kind")
        return {"device": app.device.state, "info": app.device.info, "worker": app.worker.status,
                "cloud_warning": app.worker.cloud_warning, "queue": q,
                "address": app.settings.get("device_address"), "settings": app.settings}

    @api.post("/api/device/scan")
    async def scan():
        return await app.device.scan()

    @api.post("/api/device/use")
    def use(p: Pick):
        app.settings["device_address"] = p.address
        config.save_settings(app.settings)
        return {"ok": True}

    @api.post("/api/live/{on}")
    def live(on: str):
        app.device.set_live(on == "on")
        return app.device.state

    @api.post("/api/sync")
    async def sync():
        return {"message": await app.device.sync_storage()}

    @api.get("/api/recordings")
    def recordings():
        return app.db.q("SELECT * FROM recordings ORDER BY started DESC LIMIT 500")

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
        jobs = app.db.q("SELECT kind,status,run_after,error FROM jobs WHERE rec_id=? ORDER BY id DESC LIMIT 5", (rid,))
        return {"recording": r[0], "transcript": tr, "files": files, "jobs": jobs,
                "speakers": app.db.q("SELECT label,speaker_id,score,sample_t0,sample_t1 FROM rec_speakers WHERE rec_id=?", (rid,))}

    @api.get("/files/{rid}/{name}")
    def file(rid: str, name: str):
        r = app.db.q("SELECT path FROM recordings WHERE id=?", (rid,))
        if not r or name not in ALLOWED_FILES:
            raise HTTPException(404)
        return FileResponse(Path(r[0]["path"]) / name)

    @api.post("/api/recordings/{rid}/process")
    def process(rid: str, w: When):
        from .jobs import next_overnight
        when = datetime.now() if w.when == "now" else next_overnight(app.settings.get("overnight_hour", 1))
        kind = "cloud" if w.when == "cloud" else "transcribe"
        if w.when == "cloud":
            when = datetime.now()
        app.db.enqueue(rid, kind, when)
        app.db.set_status(rid, "queued" + (" overnight" if w.when == "overnight" else ""))
        return {"ok": True, "run_after": when.isoformat()}

    @api.post("/api/recordings/{rid}/translate")
    def translate(rid: str, t: Target):
        app.db.enqueue(rid, f"translate:{t.target}", datetime.now())
        return {"ok": True}

    @api.post("/api/recordings/{rid}/name")
    def name(rid: str, n: Name):
        r = app.db.q("SELECT path FROM recordings WHERE id=?", (rid,))
        if not r or not n.name.strip():
            raise HTTPException(400)
        speech.name_speaker(app.db, rid, n.label, n.name, Path(r[0]["path"]))
        return {"ok": True}

    @api.get("/api/unknown-voices")
    def unknown():
        return app.db.q("SELECT rs.rec_id, rs.label, rs.sample_t0, rs.sample_t1, r.started FROM rec_speakers rs "
                        "JOIN recordings r ON r.id=rs.rec_id WHERE rs.speaker_id IS NULL ORDER BY r.started DESC LIMIT 50")

    @api.get("/api/speakers")
    def speakers():
        return app.db.q("SELECT s.id, s.name, v.n samples FROM speakers s LEFT JOIN voiceprints v ON v.speaker_id=s.id ORDER BY s.name")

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


async def amain(no_browser=False):
    import uvicorn
    app = App()
    app.loop = asyncio.get_running_loop()
    app.worker.start()
    server = uvicorn.Server(uvicorn.Config(build_api(app), host="127.0.0.1", port=app.settings["port"], log_level="warning"))
    if not no_browser:
        app.loop.call_later(1.5, webbrowser.open, f"http://127.0.0.1:{app.settings['port']}")
    await asyncio.gather(server.serve(), app.device.run())


def main():
    config.ensure_dirs()
    h = RotatingFileHandler(config.LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h, logging.StreamHandler()],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(amain(no_browser="--no-browser" in sys.argv))


if __name__ == "__main__":
    main()
