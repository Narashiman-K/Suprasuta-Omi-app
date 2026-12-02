"""Minimal Ogg Opus writer and reader (RFC 7845). Packets are written byte for byte."""
from __future__ import annotations

import struct
from typing import BinaryIO, Iterator

from .protocol import opus_packet_samples_48k


def _crc_table() -> list[int]:
    t = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else (r << 1)
        t.append(r & 0xFFFFFFFF)
    return t


_CRC = _crc_table()


def ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC[((crc >> 24) & 0xFF) ^ b]
    return crc


class OggOpusWriter:
    """Writes Opus packets into an Ogg container without re-encoding.

    pre_skip is 0 so no decoded audio is trimmed at the start.
    """

    def __init__(self, fh: BinaryIO, input_rate: int = 16000, serial: int = 0x0A1B2C3D,
                 packets_per_page: int = 50, vendor: str = "Suprasuta Omi Recorder"):
        self.fh, self.serial, self.ppp = fh, serial, packets_per_page
        self.seq = 0
        self.granule = 0
        self.packets = 0
        self._pending: list[bytes] = []
        head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 0, input_rate, 0, 0)
        v = vendor.encode()
        tags = b"OpusTags" + struct.pack("<I", len(v)) + v + struct.pack("<I", 0)
        self._page([head], 0, bos=True)
        self._page([tags], 0)

    def _page(self, packets: list[bytes], granule: int, bos=False, eos=False):
        lacing = bytearray()
        for p in packets:
            n = len(p)
            lacing.extend([255] * (n // 255))
            lacing.append(n % 255)
        if len(lacing) > 255:
            raise ValueError("too many segments in one page")
        flags = (0x02 if bos else 0) | (0x04 if eos else 0)
        hdr = struct.pack("<4sBBqIII", b"OggS", 0, flags, granule, self.serial, self.seq, 0)
        page = bytearray(hdr + bytes([len(lacing)]) + lacing + b"".join(packets))
        struct.pack_into("<I", page, 22, ogg_crc(bytes(page)))
        self.fh.write(page)
        self.seq += 1

    def _segments(self, packets: list[bytes]) -> int:
        return sum(len(p) // 255 + 1 for p in packets)

    def write(self, packet: bytes):
        if not packet:
            return
        if self._pending and (len(self._pending) >= self.ppp or self._segments(self._pending + [packet]) > 255):
            self._page(self._pending, self.granule)
            self._pending = []
        self.granule += opus_packet_samples_48k(packet)
        self.packets += 1
        self._pending.append(packet)

    def close(self):
        self._page(self._pending, self.granule, eos=True)
        self._pending = []
        self.fh.flush()

    @property
    def seconds(self) -> float:
        return self.granule / 48000.0


def read_ogg_packets(fh: BinaryIO) -> Iterator[bytes]:
    """Yields packets (including the two header packets). Verifies page CRCs."""
    carry = b""
    while True:
        hdr = fh.read(27)
        if not hdr:
            return
        if len(hdr) < 27 or hdr[:4] != b"OggS":
            raise ValueError("bad Ogg page")
        nseg = hdr[26]
        lacing = fh.read(nseg)
        body = fh.read(sum(lacing))
        page = bytearray(hdr + lacing + body)
        crc = struct.unpack_from("<I", page, 22)[0]
        struct.pack_into("<I", page, 22, 0)
        if ogg_crc(bytes(page)) != crc:
            raise ValueError("Ogg CRC mismatch")
        pos = 0
        for lv in lacing:
            carry += body[pos:pos + lv]
            pos += lv
            if lv < 255:
                yield carry
                carry = b""
