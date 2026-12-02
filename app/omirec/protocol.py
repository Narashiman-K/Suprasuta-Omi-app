"""Omi BLE protocol: UUIDs, live packet assembly, Opus TOC parsing, ring storage protocol.

Sources: docs.omi.me/doc/developer/Protocol and BasedHardware/omi
(app/lib/services/devices/ring_protocol.dart, sdks/device/dart/lib/uuids.dart).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

OMI_SERVICE = "19b10000-e8f2-537e-4f6c-d104768a1214"
AUDIO_DATA = "19b10001-e8f2-537e-4f6c-d104768a1214"
AUDIO_CODEC = "19b10002-e8f2-537e-4f6c-d104768a1214"
STORAGE_SERVICE = "30295780-4301-eabd-2904-2849adfeae43"
STORAGE_DATA = "30295781-4301-eabd-2904-2849adfeae43"
STORAGE_CONTROL = "30295782-4301-eabd-2904-2849adfeae43"
BATTERY_LEVEL = "00002a19-0000-1000-8000-00805f9b34fb"
FIRMWARE_REV = "00002a26-0000-1000-8000-00805f9b34fb"
MODEL_NUMBER = "00002a24-0000-1000-8000-00805f9b34fb"
HARDWARE_REV = "00002a27-0000-1000-8000-00805f9b34fb"
SERIAL_NUMBER = "00002a25-0000-1000-8000-00805f9b34fb"

CODECS = {0: "pcm16", 1: "pcm8", 10: "mulaw16", 11: "mulaw8", 20: "opus", 21: "opus_fs320"}
OPUS_CODECS = (20, 21)


# ---------------------------------------------------------------- live audio
def parse_audio_header(data: bytes) -> tuple[int, int, bytes]:
    """[packet_number:u16 LE][index:u8][payload]."""
    if len(data) < 3:
        raise ValueError("audio notification shorter than 3 bytes")
    return int.from_bytes(data[0:2], "little"), data[2], bytes(data[3:])


@dataclass
class FrameAssembler:
    """Rebuilds codec frames from live notifications.

    A notification with index 0 starts a new frame; index > 0 continues the
    current one (only when the packet number is the next one). Gaps in the
    packet counter are counted as lost notifications, never invented.
    """

    last_packet: int | None = None
    lost_notifications: int = 0
    dropped_fragments: int = 0
    _buf: bytearray = field(default_factory=bytearray)
    _open: bool = False

    def push(self, data: bytes) -> list[bytes]:
        pkt, idx, payload = parse_audio_header(data)
        out: list[bytes] = []
        contiguous = True
        if self.last_packet is not None:
            expected = (self.last_packet + 1) & 0xFFFF
            if pkt != expected:
                contiguous = False
                self.lost_notifications += (pkt - expected) & 0xFFFF
        self.last_packet = pkt
        if idx == 0:
            if self._open and self._buf:
                out.append(bytes(self._buf))
            self._buf = bytearray(payload)
            self._open = True
        elif self._open and contiguous:
            self._buf.extend(payload)
        else:
            # continuation of a frame whose start we never received
            if self._open and self._buf:
                out.append(bytes(self._buf))
            self._buf = bytearray()
            self._open = False
            self.dropped_fragments += 1
        return out

    def flush(self) -> list[bytes]:
        out = [bytes(self._buf)] if self._open and self._buf else []
        self._buf = bytearray()
        self._open = False
        return out


# ---------------------------------------------------------------- Opus TOC
def opus_packet_samples_48k(packet: bytes) -> int:
    """Duration of an Opus packet in 48 kHz samples (RFC 6716 section 3.1)."""
    if not packet:
        raise ValueError("empty Opus packet")
    toc = packet[0]
    config = toc >> 3
    if config < 12:  # SILK
        frame = (480, 960, 1920, 2880)[config % 4]
    elif config < 16:  # Hybrid
        frame = (480, 960)[config % 2]
    else:  # CELT
        frame = (120, 240, 480, 960)[config % 4]
    code = toc & 3
    if code == 0:
        n = 1
    elif code in (1, 2):
        n = 2
    else:
        if len(packet) < 2:
            raise ValueError("Opus code-3 packet without frame count")
        n = packet[1] & 0x3F
    return frame * n


# ---------------------------------------------------------------- ring storage (firmware 3.0.20+)
RECORD_SIZE = 444
NOTIFY_ACK, NOTIFY_INFO, NOTIFY_DATA, NOTIFY_DONE, NOTIFY_READ_BEGIN, NOTIFY_LIVE_MARK = 1, 2, 3, 4, 5, 6
CMD_INFO, CMD_READ, CMD_ADVANCE, CMD_CLEAR, CMD_ADVANCE_ID, CMD_STOP = 0x10, 0x11, 0x12, 0x13, 0x15, 0x03
CAP_RING_ID = 0x08
TIMESTAMP_UPTIME_FLAG = 0x80000000


def is_ring_firmware(version: str | None) -> bool:
    try:
        parts = [int(p) for p in (version or "").strip().split(".")[:3]]
    except ValueError:
        return False
    if len(parts) < 3:
        return False
    return tuple(parts) >= (3, 0, 20)


@dataclass
class RingStatus:
    used_bytes: int
    unread_packets: int
    free_bytes: int
    rtc_valid: int


def parse_ring_status(v: bytes) -> RingStatus | None:
    if len(v) < 16:
        return None
    return RingStatus(*struct.unpack_from("<4I", v, 0))


@dataclass
class RingInfo:
    read_seq: int
    write_seq: int
    capacity: int
    dropped: int
    packet_size: int
    caps: int = 0
    ring_id: int | None = None


def parse_info(v: bytes) -> RingInfo | None:
    if len(v) < 31 or v[0] != NOTIFY_INFO:
        return None
    r, w, cap, dropped, psize = struct.unpack_from(">QQIQH", v, 1)
    caps = v[31] if len(v) >= 32 else 0
    ring_id = struct.unpack_from(">Q", v, 33)[0] if len(v) >= 41 else None
    return RingInfo(r, w, cap, dropped, psize, caps, ring_id)


def parse_done(v: bytes) -> tuple[int, int] | None:
    """Returns (status, next_seq)."""
    if len(v) < 10 or v[0] != NOTIFY_DONE:
        return None
    return v[1], struct.unpack_from(">Q", v, 2)[0]


def parse_read_begin(v: bytes) -> tuple[int, int] | None:
    """Returns (start_seq, packet_count)."""
    if len(v) < 13 or v[0] != NOTIFY_READ_BEGIN:
        return None
    return struct.unpack_from(">QI", v, 1)


def encode_read(start_seq: int, count: int | None = None) -> bytes:
    if count:
        return struct.pack(">BQI", CMD_READ, start_seq, count)
    return struct.pack(">BQ", CMD_READ, start_seq)


def encode_advance(new_read_seq: int, ring_id: int | None = None) -> bytes:
    if ring_id is not None:
        return struct.pack(">BQQ", CMD_ADVANCE_ID, ring_id, new_read_seq)
    return struct.pack(">BQ", CMD_ADVANCE, new_read_seq)


class RecordReassembler:
    """NOTIFY_DATA chunks are not aligned to records; rebuild 444-byte records."""

    def __init__(self, size: int = RECORD_SIZE):
        self.size = size
        self._buf = bytearray()

    def append(self, chunk: bytes) -> list[bytes]:
        self._buf.extend(chunk)
        out = []
        while len(self._buf) >= self.size:
            out.append(bytes(self._buf[: self.size]))
            del self._buf[: self.size]
        return out

    @property
    def pending(self) -> int:
        return len(self._buf)


def record_timestamp(record: bytes) -> int:
    """Epoch seconds, or 0 when the record carries a since-boot (uptime) time."""
    raw = int.from_bytes(record[0:4], "big")
    return 0 if raw & TIMESTAMP_UPTIME_FLAG else raw


def parse_record_frames(record: bytes) -> list[bytes]:
    """Audio payload after the 4-byte timestamp: packed [size:1][frame:size], zero padding."""
    audio = record[4:]
    frames, off, n = [], 0, len(audio)
    while off < n - 1:
        size = audio[off]
        if size == 0:
            off += 1
            continue
        if off + 1 + size >= n:  # firmware writes a dangling size byte at the boundary
            break
        frames.append(bytes(audio[off + 1 : off + 1 + size]))
        off += size + 1
    return frames
