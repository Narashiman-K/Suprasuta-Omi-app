"""BLE device layer: scan, connect, live capture, offline (ring) storage sync."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from bleak import BleakClient, BleakScanner

from . import protocol as P
from .archive import KIND_LIVE, KIND_RING, RecordingWriter, verify_playable

log = logging.getLogger("omirec.device")
GAP_NEW_RECORDING_S = 600  # a gap this long in offline audio starts a new recording


class DeviceManager:
    def __init__(self, settings: dict, on_closed: Callable[[dict, Path], None], on_state: Callable[[], None]):
        self.s = settings
        self.on_closed = on_closed
        self.on_state = on_state
        self.client: BleakClient | None = None
        self.info: dict = {}
        self.codec: int | None = None
        self.state = {"connection": "disconnected", "recording": False, "syncing": False,
                      "battery": None, "sync_progress": "", "sync_pct": None, "message": "", "lost_notifications": 0}
        self._live: RecordingWriter | None = None
        self._asm = P.FrameAssembler()
        self._live_paused = not settings.get("live_capture", True)
        self._stop = False
        self._storage_q: asyncio.Queue | None = None
        self.hold = False  # True while a firmware update owns the Bluetooth link
        self.on_found: Callable[[str], None] | None = None

    # ---------------------------------------------------------- helpers
    def _set(self, **kw):
        self.state.update(kw)
        try:
            self.on_state()
        except Exception:  # never let UI updates break capture
            log.exception("state callback failed")

    async def scan(self, seconds: float = 6.0) -> list[dict]:
        found = await BleakScanner.discover(timeout=seconds, return_adv=True)
        out = []
        for d, adv in found.values():
            name = d.name or adv.local_name or ""
            if "omi" in name.lower() or P.OMI_SERVICE in [u.lower() for u in adv.service_uuids]:
                out.append({"address": d.address, "name": name, "rssi": adv.rssi})
        return out

    async def _read(self, uuid: str) -> bytes | None:
        try:
            return bytes(await self.client.read_gatt_char(uuid))
        except Exception:
            return None

    # ---------------------------------------------------------- connection
    async def run(self):
        """Keeps the pendant connected (auto-reconnect) while the app runs."""
        while not self._stop:
            addr = self.s.get("device_address")
            if self.hold or not self.s.get("auto_connect", True):
                await asyncio.sleep(2)
                continue
            if not addr:  # first run: find the pendant automatically and remember it
                self._set(connection="searching", message="Looking for your Omi pendant")
                found = sorted(await self.scan(8.0), key=lambda d: -(d["rssi"] or -999))
                if found and self.on_found:
                    self.on_found(found[0]["address"])
                else:
                    await asyncio.sleep(10)
                continue
            try:
                await self._session(addr)
            except Exception as e:
                log.warning("session ended: %s", e)
                self._set(message=f"Connection lost: {e}")
            self._close_live("disconnected")
            self._set(connection="disconnected" if self.s.get("auto_connect", True) else "released",
                      recording=False, syncing=False)
            await asyncio.sleep(5)

    async def _session(self, addr: str):
        self._set(connection="connecting", message="Connecting to pendant")
        disconnected = asyncio.Event()
        async with BleakClient(addr, timeout=20.0, disconnected_callback=lambda _c: disconnected.set()) as c:
            self.client = c
            self.info = {
                "address": addr,
                "model": (await self._read(P.MODEL_NUMBER) or b"").decode(errors="ignore"),
                "firmware": (await self._read(P.FIRMWARE_REV) or b"").decode(errors="ignore"),
                "hardware": (await self._read(P.HARDWARE_REV) or b"").decode(errors="ignore"),
            }
            codec = await self._read(P.AUDIO_CODEC)
            self.codec = codec[0] if codec else None
            bat = await self._read(P.BATTERY_LEVEL)
            self._set(connection="connected", battery=bat[0] if bat else None,
                      message=f"Connected. Firmware {self.info['firmware']}, codec {P.CODECS.get(self.codec, self.codec)}")
            log.info("connected %s codec=%s", self.info, self.codec)
            try:
                await c.start_notify(P.BATTERY_LEVEL, lambda _h, d: self._set(battery=d[0] if d else None))
            except Exception:
                pass
            if self.codec not in P.OPUS_CODECS:
                self._set(message=f"Codec {self.codec} not supported yet (Opus expected). Nothing recorded.")
                await disconnected.wait()
                return
            await c.start_notify(P.AUDIO_DATA, self._on_audio)
            if self.s.get("auto_sync", True):
                asyncio.create_task(self.sync_storage())
            while (not disconnected.is_set() and not self._stop and not self.hold
                   and self.s.get("auto_connect", True)):
                await asyncio.sleep(1)
                self._maybe_rollover()
                tick = getattr(self, "_tick", 0) + 1
                self._tick = tick
                if tick % 30 == 0:  # battery every 30 s (notifications are not sent by all firmware)
                    b = await self._read(P.BATTERY_LEVEL)
                    if b:
                        self._set(battery=b[0])
        self.client = None

    async def release_for_update(self):
        """Closes the normal session so the firmware updater can use the link."""
        self.hold = True
        self._close_live("firmware update")
        for _ in range(30):
            if self.client is None:
                return
            await asyncio.sleep(0.5)

    async def disconnect(self):
        self._stop = True
        self._close_live("stopped")
        if self.client:
            await self.client.disconnect()

    # ---------------------------------------------------------- live capture
    def set_live(self, on: bool):
        self._live_paused = not on
        if not on:
            self._close_live("paused")
        self._set(recording=on and self.state["connection"] == "connected")

    def _on_audio(self, _h, data: bytearray):
        if self._live_paused:
            return
        data = bytes(data)
        if self._live is None:
            self._live = RecordingWriter("live", self.codec, self.info)
            self._asm = P.FrameAssembler()
            self._set(recording=True)
        self._live.raw(KIND_LIVE, data)
        try:
            for f in self._asm.push(data):
                self._live.frame(f)
        except ValueError:
            pass
        self.state["lost_notifications"] = self._asm.lost_notifications

    def _maybe_rollover(self):
        w = self._live
        if w and (datetime.now() - w.started).total_seconds() >= self.s.get("rollover_minutes", 60) * 60:
            self._close_live("rollover")

    def _close_live(self, reason: str):
        w, self._live = self._live, None
        if not w:
            return
        for f in self._asm.flush():
            w.frame(f)
        w.extra.update({"lost_notifications": self._asm.lost_notifications,
                        "dropped_fragments": self._asm.dropped_fragments, "closed_because": reason})
        meta = w.close()
        if self.state.get("recording"):
            self._set(recording=False)
        if meta["frames"] > 0:
            self.on_closed(meta, w.dir)

    # ---------------------------------------------------------- offline storage sync
    async def sync_storage(self) -> str:
        if self.state["syncing"]:
            return "Sync already running"
        if not self.client:
            return "Pendant not connected"
        fw = self.info.get("firmware")
        if not P.is_ring_firmware(fw):
            msg = f"Firmware {fw}: offline sync for this firmware is not supported yet"
            self._set(message=msg)
            return msg
        self._set(syncing=True, sync_progress="Checking pendant storage")
        try:
            return await self._sync_ring()
        except Exception as e:
            log.exception("sync failed")
            self._set(message=f"Sync failed, nothing deleted from pendant: {e}")
            return f"failed: {e}"
        finally:
            self._set(syncing=False, sync_progress="", sync_pct=None)
            for u in (P.STORAGE_DATA, P.STORAGE_CONTROL):
                try:
                    await self.client.stop_notify(u)
                except Exception:
                    pass

    async def _wait(self, opcodes: tuple[int, ...], timeout: float) -> bytes | None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                v = await asyncio.wait_for(self._storage_q.get(), timeout=max(0.05, end - time.monotonic()))
            except asyncio.TimeoutError:
                return None
            if v and v[0] in opcodes:
                return v
        return None

    async def _sync_ring(self) -> str:
        c = self.client
        self._storage_q = asyncio.Queue()
        notify_chars = []
        for u in (P.STORAGE_DATA, P.STORAGE_CONTROL):
            try:
                await c.start_notify(u, lambda _h, d: self._storage_q.put_nowait(bytes(d)))
                notify_chars.append(u)
            except Exception:
                pass
        status = P.parse_ring_status(await self._read(P.STORAGE_CONTROL) or b"")
        if status is None:
            raise RuntimeError("could not read storage status")
        if status.unread_packets == 0:
            self._set(message="Pendant storage: nothing new to sync")
            return "nothing to sync"
        # find which characteristic accepts commands
        cmd_char, info = None, None
        for u in (P.STORAGE_DATA, P.STORAGE_CONTROL):
            try:
                await c.write_gatt_char(u, bytes([P.CMD_INFO]), response=True)
            except Exception:
                continue
            v = await self._wait((P.NOTIFY_INFO,), 4.0)
            if v:
                cmd_char, info = u, P.parse_info(v)
                break
        if not info:
            raise RuntimeError("pendant did not answer the storage INFO command")
        log.info("ring info %s via %s", info, cmd_char)
        if info.dropped:
            log.warning("pendant reports %s dropped packets", info.dropped)
        expected = info.write_seq - info.read_seq
        self._set(sync_progress=f"Downloading {expected} blocks from pendant")
        await c.write_gatt_char(cmd_char, P.encode_read(info.read_seq), response=True)

        asm = P.RecordReassembler(info.packet_size or P.RECORD_SIZE)
        writers: list[RecordingWriter] = []
        w: RecordingWriter | None = None
        last_ts = 0
        records = 0
        begin = None
        done = None
        while True:
            v = await self._wait((P.NOTIFY_DATA, P.NOTIFY_DONE, P.NOTIFY_READ_BEGIN, P.NOTIFY_ACK), 20.0)
            if v is None:
                raise RuntimeError("transfer stalled (no data for 20 s)")
            op = v[0]
            if op == P.NOTIFY_READ_BEGIN:
                begin = P.parse_read_begin(v)
                if begin and begin[0] != info.read_seq:
                    raise RuntimeError("pendant started at an unexpected position")
                if begin:
                    expected = begin[1] or expected
                continue
            if op == P.NOTIFY_ACK:
                if len(v) > 1 and v[1] != 0:
                    raise RuntimeError(f"pendant rejected read (status {v[1]})")
                continue
            if op == P.NOTIFY_DONE:
                done = P.parse_done(v)
                break
            for rec in asm.append(v[1:]):
                ts = P.record_timestamp(rec)
                if w is None or (ts and last_ts and ts - last_ts > GAP_NEW_RECORDING_S):
                    if w:
                        writers.append(w)
                    started = datetime.fromtimestamp(ts) if ts and status.rtc_valid else datetime.now()
                    w = RecordingWriter("pendant", self.codec, self.info, started)
                    w.extra["ring_start_seq"] = info.read_seq + records
                if ts:
                    last_ts = ts
                w.raw(KIND_RING, rec)
                for f in P.parse_record_frames(rec):
                    w.frame(f)
                records += 1
                if records % 200 == 0:
                    self._set(sync_progress=f"Downloaded {records} of {expected} blocks",
                              sync_pct=min(99, records * 100 // max(1, expected)))
        if w:
            writers.append(w)
        metas = [x.close() for x in writers]
        if not done or done[0] != 0:
            raise RuntimeError(f"pendant reported an incomplete transfer ({done})")
        problems = []
        if asm.pending:
            problems.append(f"{asm.pending} stray bytes at the end")
        if records != (done[1] - info.read_seq):
            problems.append(f"received {records} blocks, pendant says {done[1] - info.read_seq}")
        for m, x in zip(metas, writers):
            ok, why = verify_playable(x.dir / "original.ogg", m["duration_s"])
            m["verified"], m["verify_note"] = ok, why
            if not ok:
                problems.append(f"{m['id']}: {why}")
        cleared = False
        if not problems:
            use_id = info.ring_id if (info.caps & P.CAP_RING_ID and info.ring_id is not None) else None
            await c.write_gatt_char(cmd_char, P.encode_advance(done[1], use_id), response=True)
            ack = await self._wait((P.NOTIFY_ACK,), 5.0)
            cleared = bool(ack and len(ack) > 1 and ack[1] == 0)
            if not cleared:
                problems.append("pendant did not confirm freeing the space; audio stays on the pendant")
        from .archive import write_meta
        for m, x in zip(metas, writers):
            m["pendant_cleared"] = cleared
            m["sync_problems"] = problems
            write_meta(x.dir, m)
            self.on_closed(m, x.dir)
        msg = (f"Synced {len(metas)} recording(s), {records} blocks. "
               + ("Pendant space freed." if cleared else "Pendant NOT cleared: " + "; ".join(problems)))
        self._set(message=msg)
        return msg
