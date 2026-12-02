import io
import subprocess

import pytest

from omirec import archive, config
from omirec.oggopus import OggOpusWriter, read_ogg_packets


@pytest.fixture(scope="module")
def opus_packets(tmp_path_factory):
    d = tmp_path_factory.mktemp("ogg")
    src = d / "src.ogg"
    subprocess.run([config.ffmpeg_path(), "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                    "-ar", "16000", "-ac", "1", "-c:a", "libopus", "-frame_duration", "20", "-b:a", "32k", str(src)],
                   check=True)
    with open(src, "rb") as f:
        pk = list(read_ogg_packets(f))
    assert pk[0].startswith(b"OpusHead") and pk[1].startswith(b"OpusTags")
    return pk[2:]


def test_ogg_round_trip_is_byte_exact(opus_packets):
    buf = io.BytesIO()
    w = OggOpusWriter(buf)
    for p in opus_packets:
        w.write(p)
    w.close()
    buf.seek(0)
    again = list(read_ogg_packets(buf))[2:]
    assert again == opus_packets
    assert abs(w.seconds - len(opus_packets) * 0.02) < 1e-9


def test_writer_raw_and_verify(opus_packets, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDINGS", tmp_path)
    w = archive.RecordingWriter("test", 21, {"model": "test"})
    for p in opus_packets:
        w.raw(archive.KIND_LIVE, b"\x00\x00\x00" + p)
        w.frame(p)
    m = w.close()
    assert m["frames"] == len(opus_packets) and len(m["sha256_ogg"]) == 64
    raw = list(archive.iter_raw(w.dir / "original.omiraw"))
    assert [r[2][3:] for r in raw] == opus_packets
    ok, why = archive.verify_playable(w.dir / "original.ogg", m["duration_s"])
    assert ok, why


def test_verify_catches_corruption(opus_packets, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDINGS", tmp_path)
    w = archive.RecordingWriter("test", 21, {})
    for p in opus_packets:
        w.frame(p)
    m = w.close()
    ogg = w.dir / "original.ogg"
    data = bytearray(ogg.read_bytes())
    data[len(data) // 2] ^= 0xFF
    ogg.write_bytes(bytes(data))
    ok, _ = archive.verify_playable(ogg, m["duration_s"])
    assert not ok


def test_recover_unfinished(opus_packets, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDINGS", tmp_path)
    w = archive.RecordingWriter("live", 21, {})
    for n, p in enumerate(opus_packets):
        w.raw(archive.KIND_LIVE, (n & 0xFFFF).to_bytes(2, "little") + b"\x00" + p)
    w._raw.flush()  # simulate a crash: never closed, no meta.json
    w._raw.close()
    w._ogg_fh.close()
    rec = archive.recover_unfinished()
    assert len(rec) == 1
    m, d = rec[0]
    assert m["frames"] == len(opus_packets) and m["recovered_after_crash"]
    ok, why = archive.verify_playable(d / "original.ogg", m["duration_s"])
    assert ok, why
