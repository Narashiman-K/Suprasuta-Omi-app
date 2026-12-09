"""Windows system tray icon: red = recording, amber = syncing, blue = connected, grey = disconnected."""
from __future__ import annotations

import threading
import webbrowser

from PIL import Image, ImageDraw

COLOURS = {"call": (147, 51, 234), "recording": (220, 38, 38), "syncing": (234, 160, 20), "connected": (37, 99, 235), "off": (130, 130, 130)}


def _icon(colour):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((6, 6, 58, 58), fill=colour + (255,))
    d.ellipse((22, 22, 42, 42), fill=(255, 255, 255, 255))
    return img


class Tray:
    def __init__(self, url, actions: dict):
        import pystray
        self.pystray = pystray
        self.url = url
        self.current = None
        m = pystray.Menu(
            pystray.MenuItem("Open Omi Recorder", lambda: webbrowser.open(url), default=True),
            pystray.MenuItem("Start / pause recording", lambda: actions["toggle"]()),
            pystray.MenuItem("Sync pendant storage now", lambda: actions["sync"]()),
            pystray.MenuItem("Disconnect / connect pendant (for phone use)", lambda: actions["connect"]()),
            pystray.MenuItem("Quit", lambda: actions["quit"]()),
        )
        self.icon = pystray.Icon("SuprasutaOmi", _icon(COLOURS["off"]), "Omi Recorder: disconnected", m)
        threading.Thread(target=self.icon.run, daemon=True).start()

    def update(self, state: dict):
        if state.get("call"):
            key, tip = "call", f"Omi Recorder: recording call ({state['call']})"[:127]
        elif state.get("recording"):
            key, tip = "recording", "Omi Recorder: RECORDING"
        elif state.get("syncing"):
            key, tip = "syncing", "Omi Recorder: syncing pendant" + (f" {state['sync_pct']}%" if state.get("sync_pct") is not None else "")
        elif state.get("connection") == "connected":
            key, tip = "connected", "Omi Recorder: connected, not recording"
        elif state.get("connection") == "released":
            key, tip = "off", "Omi Recorder: pendant released for your phone"
        else:
            key, tip = "off", "Omi Recorder: disconnected"
        if key == "syncing" and key == self.current:
            self.icon.title = tip
        if key != self.current:
            self.current = key
            self.icon.icon = _icon(COLOURS[key])
            self.icon.title = tip
            if key in ("recording", "off"):
                try:
                    self.icon.notify(tip.split(": ", 1)[1].capitalize(), "Omi Recorder")
                except Exception:
                    pass

    def stop(self):
        self.icon.stop()
