"""Pendant firmware: ask Omi's official update service for the right version, download the
official OTA package, and install it over Bluetooth with MCUmgr (the same method the Omi app uses).

Safety: the new image is written to the spare slot and booted in TEST mode. MCUboot keeps the old
firmware; if the new one does not come back and get confirmed, the pendant reverts on the next restart.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import zipfile
from pathlib import Path

import httpx

from . import config

log = logging.getLogger("omirec.firmware")
API = "https://api.omi.me/v2/firmware/latest"
FW_DIR = config.DATA / "firmware"


def _v(s: str) -> tuple:
    try:
        return tuple(int(x) for x in str(s).split(".")[:3])
    except ValueError:
        return (0,)


def check(info: dict) -> dict:
    """Returns {'current','latest','update_available','zip_url','changelog'} from the official service."""
    params = {"device_model": info.get("model", ""), "firmware_revision": info.get("firmware", ""),
              "hardware_revision": info.get("hardware", ""), "manufacturer_name": "Based Hardware"}
    r = httpx.get(API, params=params, timeout=30)
    if r.status_code == 404:
        return {"current": info.get("firmware"), "latest": info.get("firmware"), "update_available": False}
    r.raise_for_status()
    j = r.json()
    latest = j.get("version")
    return {"current": info.get("firmware"), "latest": latest, "zip_url": j.get("zip_url"),
            "changelog": j.get("changelog", ""), "min_version": j.get("min_version"),
            "legacy_dfu": j.get("is_legacy_secure_dfu"),
            "update_available": _v(latest) > _v(info.get("firmware", "0"))}


def check_installable(chk: dict) -> dict:
    """Downloads the package (small) and decides up front whether this app can install it."""
    if not chk.get("update_available"):
        return chk
    try:
        read_package(download(chk["zip_url"]))
        chk.update(installable=True, reason="")
    except UnsupportedPackage as e:
        chk.update(installable=False, reason=str(e))
    except Exception as e:
        chk.update(installable=False, reason=f"Could not check the package: {e}")
    return chk


def download(url: str) -> Path:
    if not url.startswith("https://github.com/BasedHardware/omi/releases/download/"):
        raise ValueError("refusing a firmware package that is not from the official Omi releases")
    FW_DIR.mkdir(parents=True, exist_ok=True)
    dst = FW_DIR / url.rsplit("/", 1)[1]
    if not dst.exists():
        tmp = dst.with_suffix(".part")
        with httpx.stream("GET", url, follow_redirects=True, timeout=120) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for b in r.iter_bytes():
                    f.write(b)
        tmp.replace(dst)
    return dst


class UnsupportedPackage(Exception):
    pass


def read_package(zip_path: Path) -> tuple[bytes, dict]:
    """Accepts only a single main-core image with a real version number. Packages that also
    carry the Bluetooth radio (network core) firmware are refused: a failed radio update could
    leave the pendant unable to connect, so those go through the official Omi app."""
    with zipfile.ZipFile(zip_path) as z:
        if z.testzip() is not None:
            raise ValueError("firmware package is corrupt")
        m = json.loads(z.read("manifest.json"))
        files = m.get("files", [])
        if len(files) != 1:
            raise UnsupportedPackage(
                "This update also replaces the pendant's Bluetooth radio firmware. To stay safe, install it "
                "once with the official Omi app (Settings > Device Settings > Product Update), then come back.")
        f0 = files[0]
        if f0.get("soc") != "nrf5340" or str(f0.get("image_index")) != "0" or _v(f0.get("version_MCUBOOT", "0")) <= (0, 0, 0):
            raise UnsupportedPackage(f"This package cannot be verified safely ({f0.get('version_MCUBOOT')}); "
                                     "use the official Omi app for this update.")
        img = z.read(f0["file"])
        if len(img) != f0["size"]:
            raise ValueError("image size does not match manifest")
        if img[:4] != bytes.fromhex("3db8f396"):  # MCUboot image magic
            raise ValueError("not an MCUboot image")
    return img, f0


async def install(address: str, zip_path: Path, target: str, progress) -> str:
    from smpclient import SMPClient
    from smpclient.requests.image_management import ImageStatesRead, ImageStatesWrite
    from smpclient.requests.os_management import ResetWrite
    from smpclient.transport.ble import SMPBLETransport

    img, meta = read_package(zip_path)
    progress(f"Package OK: {meta['version_MCUBOOT']}, {len(img) // 1024} KB")
    async with SMPClient(SMPBLETransport(), address) as c:
        before = await c.request(ImageStatesRead())
        log.info("image states before: %s", before)
        last = -1
        async for off in c.upload(img, slot=0):
            pct = off * 100 // len(img)
            if pct != last:
                last = pct
                progress(f"Sending firmware: {pct}%")
        states = await c.request(ImageStatesRead())
        log.info("image states after upload: %s", states)
        new = [i for i in getattr(states, "images", []) if not i.active]
        if not new or str(new[0].version) != str(target):
            raise RuntimeError(f"uploaded image not found in spare slot ({states})")
        progress("Marking new firmware for a trial boot")
        r = await c.request(ImageStatesWrite(hash=new[0].hash, confirm=False))
        log.info("test write: %s", r)
        progress("Restarting pendant")
        try:
            await c.request(ResetWrite())
        except Exception:
            pass  # the pendant drops the link while resetting
    progress("Waiting for the pendant to come back (up to 2 minutes)")
    for attempt in range(12):
        await asyncio.sleep(10)
        try:
            async with SMPClient(SMPBLETransport(), address) as c:
                st = await c.request(ImageStatesRead())
                act = [i for i in st.images if i.active][0]
                if str(act.version) != str(target):
                    return f"Pendant restarted on {act.version}; the update did not take. Old firmware kept."
                if not act.confirmed:
                    await c.request(ImageStatesWrite(confirm=True))
                return f"Firmware updated to {target} and confirmed."
        except Exception as e:
            log.info("reconnect attempt %s: %s", attempt + 1, e)
    return "Pendant has not come back yet. Leave it on charge; it keeps the old firmware if the new one fails."
