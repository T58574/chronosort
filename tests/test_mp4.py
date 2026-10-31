import struct
from datetime import datetime, timezone

from mediasort.meta import local_naive, mp4


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def test_mvhd_date_and_duration(tmp_path):
    target = datetime(2023, 8, 15, 12, 34, 56, tzinfo=timezone.utc)
    created = int((target - mp4.MP4_EPOCH).total_seconds())
    payload = (
        b"\x00\x00\x00\x00"
        + struct.pack(">IIII", created, created, 1000, 5000)
        + b"\x00" * 80
    )
    path = tmp_path / "clip.mp4"
    path.write_bytes(box(b"moov", box(b"mvhd", payload)))

    parsed = mp4.parse(path)
    assert parsed["date"] == local_naive(target)
    assert abs(parsed["duration"] - 5.0) < 1e-6


def test_tkhd_dimensions(tmp_path):
    payload = bytearray(100)
    payload[0] = 0  # version 0
    struct.pack_into(">I", payload, 76, 1920 << 16)
    struct.pack_into(">I", payload, 80, 1080 << 16)
    path = tmp_path / "clip.mp4"
    path.write_bytes(box(b"moov", box(b"trak", box(b"tkhd", bytes(payload)))))

    parsed = mp4.parse(path)
    assert parsed["width"] == 1920
    assert parsed["height"] == 1080


def test_garbage_file_is_safe(tmp_path):
    path = tmp_path / "broken.mp4"
    path.write_bytes(b"\xff" * 64)
    assert mp4.parse(path) == {}
