import struct

from omirec import protocol as P


def note(pkt, idx, payload):
    return struct.pack("<HB", pkt, idx) + payload


def test_header():
    assert P.parse_audio_header(note(513, 0, b"ab")) == (513, 0, b"ab")


def test_assembler_single_and_fragmented():
    a = P.FrameAssembler()
    assert a.push(note(1, 0, b"A")) == []
    assert a.push(note(2, 0, b"B1")) == [b"A"]
    assert a.push(note(3, 1, b"B2")) == []
    assert a.push(note(4, 0, b"C")) == [b"B1B2"]
    assert a.flush() == [b"C"]
    assert a.lost_notifications == 0


def test_assembler_counts_gaps_and_wrap():
    a = P.FrameAssembler()
    a.push(note(65534, 0, b"x"))
    a.push(note(65535, 0, b"y"))
    a.push(note(0, 0, b"z"))  # wrap is not a loss
    assert a.lost_notifications == 0
    a.push(note(5, 0, b"w"))
    assert a.lost_notifications == 4


def test_assembler_drops_orphan_continuation():
    a = P.FrameAssembler()
    a.push(note(1, 0, b"A"))
    out = a.push(note(3, 1, b"tail"))  # packet 2 missing: never glue unrelated bytes
    assert out == [b"A"] and a.dropped_fragments == 1


def test_opus_toc_durations():
    assert P.opus_packet_samples_48k(bytes([(16 + 2) << 3])) == 480    # CELT 10 ms
    assert P.opus_packet_samples_48k(bytes([(16 + 3) << 3])) == 960    # CELT 20 ms
    assert P.opus_packet_samples_48k(bytes([(1 << 3) | 1])) == 1920    # SILK 20 ms x2
    assert P.opus_packet_samples_48k(bytes([(19 << 3) | 3, 3])) == 2880  # 3 frames of 20 ms


def test_ring_round_trip():
    assert P.encode_read(4, 2) == bytes([0x11, 0, 0, 0, 0, 0, 0, 0, 4, 0, 0, 0, 2])
    assert P.encode_advance(9) == bytes([0x12, 0, 0, 0, 0, 0, 0, 0, 9])
    assert P.encode_advance(9, ring_id=7)[0] == 0x15
    assert P.parse_done(bytes([0x04, 0, 0, 0, 0, 0, 0, 0, 0, 9])) == (0, 9)
    assert P.parse_read_begin(bytes([5]) + struct.pack(">QI", 3, 10)) == (3, 10)
    info = P.parse_info(bytes([2]) + struct.pack(">QQIQH", 1, 5, 100, 0, 444) + bytes([8]) + b"\x01" + struct.pack(">Q", 77))
    assert (info.read_seq, info.write_seq, info.packet_size, info.caps, info.ring_id) == (1, 5, 444, 8, 77)
    assert P.parse_ring_status(struct.pack("<4I", 10, 2, 99, 1)).unread_packets == 2
    assert P.is_ring_firmware("3.0.20") and not P.is_ring_firmware("3.0.19") and not P.is_ring_firmware("Unknown")


def test_reassembler_and_frames():
    payload = bytes([3]) + b"abc" + bytes([0, 0]) + bytes([2]) + b"de"
    rec = struct.pack(">I", 1700000000) + payload + bytes(440 - len(payload))
    r = P.RecordReassembler()
    assert r.append(rec[:100]) == []
    out = r.append(rec[100:] + rec[:10])
    assert out == [rec] and r.pending == 10
    assert P.parse_record_frames(rec) == [b"abc", b"de"]
    assert P.record_timestamp(rec) == 1700000000
    assert P.record_timestamp(struct.pack(">I", 0x80000005) + bytes(440)) == 0


def test_frames_boundary_rule():
    # a size byte whose frame would run to the very end is a dangling marker, not a frame
    audio = bytes([200]) + bytes(200) + bytes([238]) + bytes(238)
    rec = bytes(4) + audio[:440]
    frames = P.parse_record_frames(rec)
    assert frames == [bytes(200)]


def test_time_map_snaps_to_next_part():
    from omirec.audio import to_original
    tmap = [[0.0, 0.1, 4.5], [4.5, 7.0, 4.5], [9.0, 26.8, 5.5]]
    assert to_original(1.0, tmap) == 1.1
    assert to_original(8.9, tmap) == 26.8          # turn starting just before a cut
    assert abs(to_original(10.0, tmap) - 27.8) < 1e-9
    assert to_original(9.1, tmap, "end") == 11.5   # turn ending just after a cut
