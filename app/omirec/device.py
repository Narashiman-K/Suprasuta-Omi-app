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


def _stay_awake(on: bool):
    """Keep Windows from sleeping on its own while a sync runs (closing the lid still sleeps)."""
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


class DeviceManager:
    def __init__(self, settings: dict, on_closed: Callable[[dict, Path], None], on_state: Callable[[], None], db=None):
        self.db = db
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
        self.stop_sync = False   # set by the Stop button: ask the pendant to stop, keep everything already sent
        self.call_pause = False  # during a call the app stops listening; the pendant records to its own memory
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
    def poke(self):
        """Try to reach the pendant now instead of waiting for the next retry."""
        self._fails = 0
        if getattr(self, "_poke_ev", None):
            self._poke_ev.set()

    async def _pause(self, seconds: float):
        self._poke_ev = getattr(self, "_poke_ev", None) or asyncio.Event()
        self._poke_ev.clear()
        try:
            await asyncio.wait_for(self._poke_ev.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def run(self):
        """Keeps the pendant connected while the app runs. When it is out of reach, retries slow down
        (5, 10, 20, 40 s, then every minute) and the message stays the same, so the page does not jump.
        Nothing else in the app waits for the pendant."""
        self._fails = 0
        while not self._stop:
            addr = self.s.get("device_address")
            if self.hold or not self.s.get("auto_connect", True):
                if not self.hold and self.state["connection"] != "released":
                    self._set(connection="released", message="Pendant released (for your phone). Press Connect pendant "
                              "to use it here. Recordings, playback and transcription work as usual.")
                await self._pause(2)
                continue
            if not addr:  # first run: find the pendant automatically and remember it
                self._set(connection="searching", message="Looking for your Omi pendant")
                found = sorted(await self.scan(8.0), key=lambda d: -(d["rssi"] or -999))
                if found and self.on_found:
                    self.on_found(found[0]["address"])
                else:
                    await asyncio.sleep(10)
                continue
            self._connected_once = False
            try:
                await self._session(addr)
            except Exception as e:
                if self._fails < 2 or self._fails % 20 == 0:
                    log.warning("pendant not reached: %s", e)
            if self._connected_once:
                self._fails = 0
            else:
                self._fails += 1
            self._close_live("disconnected")
            wait = min(60, 5 * 2 ** min(self._fails, 4)) if self._fails else 5
            self._set(connection="disconnected" if self.s.get("auto_connect", True) else "released",
                      recording=False, syncing=False,
                      message=("Pendant not in reach (switched off, out of range or with the phone). "
                               "Recordings, playback and transcription work as usual; it reconnects by itself.")
                      if self._fails else "Pendant disconnected. Reconnecting.")
            await self._pause(wait)

    async def _session(self, addr: str):
        if not self._fails:  # quiet retries: no flicker between "connecting" and "not in reach"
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
            self._connected_once = True
            self._set(connection="connected", battery=bat[0] if bat else None,
                      message=f"Connected. Firmware {self.info['firmware']}, codec {P.CODECS.get(self.codec, self.codec)}")
            log.info("connected %s codec=%s", self.info, self.codec)
            await self._sync_clock(c)
            try:
                await c.start_notify(P.BATTERY_LEVEL, lambda _h, d: self._set(battery=d[0] if d else None))
            except Exception:
                pass
            if self.codec not in P.OPUS_CODECS:
                self._set(message=f"Codec {self.codec} not supported yet (Opus expected). Nothing recorded.")
                await disconnected.wait()
                return
            if not self.call_pause:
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

    async def _sync_clock(self, c):
        """The pendant stamps audio kept in its memory with its own clock. Set it right on every connect, as
        the official app does; without this it drifts (it was found 33 minutes fast)."""
        try:
            cur = await c.read_gatt_char(P.TIME_READ)
            dev = int.from_bytes(bytes(cur[:4]), "little") if cur else 0
            now = int(time.time())
            if abs(dev - now) > 2:
                await c.write_gatt_char(P.TIME_WRITE, now.to_bytes(4, "little"), response=True)
                log.info("pendant clock was %+d s off; corrected", dev - now)
            self.info["clock_offset_s"] = dev - now
        except Exception as e:
            log.info("pendant clock could not be checked (%s)", e)

    # ---------------------------------------------------------- live capture
    async def pause_for_call(self, on: bool):
        """On: stop listening, so the pendant keeps this time in its own memory (it syncs later, marked as
        'during call' and not transcribed). Off: listen again."""
        if on == self.call_pause:
            return
        self.call_pause = on
        c = self.client
        if on:
            self._close_live("call started")
            if c:
                try:
                    await c.stop_notify(P.AUDIO_DATA)
                except Exception:
                    pass
            self._set(recording=False, call_paused=True)
        else:
            if c:
                try:
                    await c.start_notify(P.AUDIO_DATA, self._on_audio)
                except Exception:
                    log.exception("could not resume pendant audio after the call")
            self._set(call_paused=False, recording=False)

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
        self.stop_sync = False
        self._set(syncing=True, sync_progress="Checking pendant storage", sync_pct=0)
        fast = self._fast_link(True)
        _stay_awake(True)  # a long sync must not be cut by Windows going to sleep on its own
        # live audio shares the Bluetooth link; pause it so the copy runs faster. The pendant keeps what it
        # hears meanwhile in its own memory, and that is copied by the next sync (nothing is lost)
        live_paused = False
        if not self.call_pause and self.client:
            try:
                self._close_live("sync")
                await self.client.stop_notify(P.AUDIO_DATA)
                live_paused = True
            except Exception:
                pass
        try:
            return await self._sync_ring()
        except Exception as e:
            log.exception("sync failed")
            self._set(message=f"Sync failed, nothing deleted from pendant: {e}")
            return f"failed: {e}"
        finally:
            self._set(syncing=False, sync_progress="", sync_pct=None)
            _stay_awake(False)
            if fast:
                self._fast_link(False, fast)
            if live_paused and not self.call_pause and self.client:
                try:
                    await self.client.start_notify(P.AUDIO_DATA, self._on_audio)
                except Exception:
                    log.exception("could not resume live audio after the sync")
            for u in (P.STORAGE_DATA, P.STORAGE_CONTROL):
                try:
                    await self.client.stop_notify(u)
                except Exception:
                    pass

    def _fast_link(self, on: bool, req=None):
        """Windows normally runs Bluetooth Low Energy in a power-saving mode that moves only about 9 KB a
        second. During a sync, ask for its throughput mode (Windows 11); afterwards go back to normal, which is
        kinder to the pendant's battery. Returns the request to release later, or None if not available."""
        if not on:
            try:
                req.close()
                log.info("bluetooth link back to balanced")
            except Exception:
                pass
            return None
        try:
            from winrt.windows.devices.bluetooth import BluetoothLEPreferredConnectionParameters as PCP
            dev = getattr(getattr(self.client, "_backend", None), "_requester", None)
            if dev is None:
                return None
            r = dev.request_preferred_connection_parameters(PCP.throughput_optimized)
            log.info("bluetooth link: throughput mode requested (status %s), mtu %s", getattr(r, "status", "?"),
                     getattr(self.client, "mtu_size", "?"))
            self._log_link(dev)
            return r
        except Exception as e:
            log.info("bluetooth throughput mode not available: %s", e)
            return None

    def _log_link(self, dev=None):
        """What Windows actually agreed with the pendant (Windows 11): interval in 1.25 ms units, and the radio mode."""
        try:
            dev = dev or getattr(getattr(self.client, "_backend", None), "_requester", None)
            p = dev.get_connection_parameters()
            phy = dev.get_connection_phy()
            log.info("bluetooth link now: interval %.2f ms, latency %s, timeout %s ms, phy tx %s rx %s",
                     p.connection_interval * 1.25, p.connection_latency, p.link_timeout * 10,
                     "2M" if phy.transmit_info.is_uncoded_2m_phy else ("1M" if phy.transmit_info.is_uncoded_1m_phy else "coded"),
                     "2M" if phy.receive_info.is_uncoded_2m_phy else ("1M" if phy.receive_info.is_uncoded_1m_phy else "coded"))
        except Exception as e:
            log.info("bluetooth link details not available: %s", e)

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
        self._cmd_char = cmd_char
        if info.dropped:
            log.warning("pendant reports %s dropped packets", info.dropped)
        expected = info.write_seq - info.read_seq
        import hashlib
        seen = {r["k"] for r in self.db.q("SELECT k FROM ring_seen")} if self.db else set()
        covered: set[str] = set()
        metas, problems, done, records = [], [], None, 0
        for attempt in (1, 2):
            self._set(sync_progress=f"Downloading {expected} blocks from pendant" + (" (second pass)" if attempt == 2 else ""))
            await c.write_gatt_char(cmd_char, P.encode_read(info.read_seq), response=True)
            asm = P.RobustReassembler(time.time(), info.packet_size or P.RECORD_SIZE)
            writers: list[tuple[RecordingWriter, list[str]]] = []
            dup: dict = {}
            try:
                await self._receive(asm, info, status, expected, seen, covered, writers, dup)
            except Exception:
                # keep everything already received: close, verify and record it, then report the failure
                for x, ks in writers:
                    m = x.close()
                    ok, why = (True, "") if m["frames"] == 0 else verify_playable(x.dir / "original.ogg", m["duration_s"])
                    m.update(verified=ok, verify_note=why, pendant_cleared=False, sync_problems=["sync broke off"])
                    from .archive import write_meta
                    write_meta(x.dir, m)
                    if ok:
                        for k in ks:
                            self.db.x("INSERT OR IGNORE INTO ring_seen(k, rec_id) VALUES(?,?)", (k, m["id"]))
                    if m["frames"] > 0:
                        self.on_closed(m, x.dir)
                raise
            done, records = self._last_done, self._last_records
            stopped = self.stop_sync
            for x, ks in writers:
                m = x.close()
                ok, why = (True, "no audio in these blocks") if m["frames"] == 0 else \
                    verify_playable(x.dir / "original.ogg", m["duration_s"])
                m["verified"], m["verify_note"] = ok, why
                if ok:
                    for k in ks:
                        self.db.x("INSERT OR IGNORE INTO ring_seen(k, rec_id) VALUES(?,?)", (k, m["id"]))
                    seen.update(ks)
                else:
                    problems.append(f"{m['id']}: {why}")
                metas.append((m, x))
            if asm.resyncs:
                log.warning("sync pass %s: %s damaged spots recovered (%s bytes lost)", attempt, asm.resyncs, asm.skipped_bytes)
            if stopped:
                break
            if not done or done[0] != 0:
                raise RuntimeError(f"pendant reported an incomplete transfer ({done})")
            expected = done[1] - info.read_seq
            if len(covered) >= expected or asm.resyncs == 0:
                break
        stopped = self.stop_sync
        if len(covered) < expected and not stopped:
            problems.append(f"{expected - len(covered)} of {expected} blocks were damaged in transfer; they stay on the pendant")
        cleared = False
        if not problems and done:
            use_id = info.ring_id if (info.caps & P.CAP_RING_ID and info.ring_id is not None) else None
            await c.write_gatt_char(cmd_char, P.encode_advance(done[1], use_id), response=True)
            ack = await self._wait((P.NOTIFY_ACK,), 5.0)
            cleared = bool(ack and len(ack) > 1 and ack[1] == 0)
            if not cleared:
                problems.append("pendant did not confirm freeing the space; audio stays on the pendant")
        from .archive import write_meta
        for m, x in metas:
            m["pendant_cleared"] = cleared
            m["sync_problems"] = problems
            write_meta(x.dir, m)
            if m["frames"] > 0:
                self.on_closed(m, x.dir)
            else:
                try:
                    from send2trash import send2trash
                    send2trash(str(x.dir))
                except Exception:
                    pass
        records = len(covered)
        if stopped:
            msg = (f"Sync stopped by you: {records:,} blocks copied and saved in {len(metas)} recording(s). "
                   "The rest stays on the pendant; the next sync carries on from there.")
        else:
            msg = (f"Synced {len(metas)} recording(s), {records:,} blocks. "
                   + ("Pendant space freed." if cleared else "Pendant NOT cleared: " + "; ".join(problems)))
        self._set(message=msg)
        return msg


    async def _receive(self, asm, info, status, expected, seen, covered, writers, dup):
        """One read pass: fills `writers` with (RecordingWriter, block keys) as blocks arrive."""
        import hashlib
        w, keys, last_ts, records, done = None, None, 0, 0, None
        t_start, stop_sent = time.monotonic(), False
        try:
            while True:
                if self.stop_sync and not stop_sent:
                    # the firmware's own stop: it finishes what is in flight, which is still received below
                    stop_sent = True
                    self._set(sync_progress=f"Stopping: saving the last blocks ({records:,} copied)")
                    try:
                        await self.client.write_gatt_char(self._cmd_char, bytes([P.CMD_STOP]), response=True)
                    except Exception:
                        log.warning("stop command not accepted")
                v = await self._wait((P.NOTIFY_DATA, P.NOTIFY_DONE, P.NOTIFY_READ_BEGIN, P.NOTIFY_ACK),
                                     6.0 if stop_sent else 20.0)
                if v is None:
                    if stop_sent:
                        break  # quiet after the stop: everything sent has arrived
                    raise RuntimeError("transfer stalled (no data for 20 s)")
                op = v[0]
                if op == P.NOTIFY_READ_BEGIN:
                    b = P.parse_read_begin(v)
                    if b and b[0] != info.read_seq:
                        raise RuntimeError("pendant started at an unexpected position")
                    if b and b[1]:
                        expected = b[1]
                    continue
                if op == P.NOTIFY_ACK:
                    if len(v) > 1 and v[1] != 0:
                        raise RuntimeError(f"pendant rejected read (status {v[1]})")
                    continue
                if op == P.NOTIFY_DONE:
                    done = P.parse_done(v)
                    break
                for rec, frames in asm.append(v[1:]):
                    records += 1
                    h = hashlib.sha1(rec).hexdigest()
                    dup[h] = dup.get(h, 0) + 1
                    key = f"{h}#{dup[h]}"  # identical silent blocks stay distinct by their order
                    covered.add(key)
                    if key in seen:
                        continue  # already saved by an earlier sync: never save twice
                    ts = P.record_timestamp(rec)
                    if w is None or (ts and last_ts and ts - last_ts > GAP_NEW_RECORDING_S):
                        if w:
                            writers.append((w, keys))
                        started = datetime.fromtimestamp(ts) if ts and status.rtc_valid else datetime.now()
                        w, keys = RecordingWriter("pendant", self.codec, self.info, started), []
                        w.extra["ring_start_seq"] = info.read_seq + records - 1
                    if ts:
                        last_ts = ts
                    w.raw(KIND_RING, rec)
                    for fr in frames:
                        w.frame(fr)
                    keys.append(key)
                    if records % 200 == 0:
                        if records % 6000 == 0:
                            self._log_link()
                        el = time.monotonic() - t_start
                        rate = records / el if el > 5 else 0
                        left = (expected - records) / rate if rate else 0
                        eta = (f" · {rate:.0f} blocks/s · about {int(left // 3600)} h {int(left % 3600 // 60)} min left"
                               if left >= 3600 else f" · {rate:.0f} blocks/s · about {int(left // 60) + 1} min left") if rate else ""
                        self._set(sync_progress=f"Downloaded {records:,} of {expected:,} blocks{eta}",
                                  sync_pct=min(99, records * 100 // max(1, expected)))
        finally:
            if w is not None:
                writers.append((w, keys))
            self._last_done, self._last_records = done, records
