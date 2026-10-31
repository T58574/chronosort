import struct
from datetime import datetime, timezone

from mediasort.meta import local_naive, mkv


def size_vint(length: int) -> bytes:
    """Короткий EBML-VINT размера (до 126 байт)."""
    assert length < 127
    return bytes([0x80 | length])


def elem(element_id: bytes, payload: bytes) -> bytes:
    return element_id + size_vint(len(payload)) + payload


def test_date_and_duration(tmp_path):
    target = datetime(2023, 8, 15, 12, 34, 56, tzinfo=timezone.utc)
    nanos = int((target - mkv.MKV_EPOCH).total_seconds() * 1_000_000_000)
    info = elem(
        b"\x15\x49\xa9\x66",
        elem(b"\x44\x61", nanos.to_bytes(8, "big", signed=True))
        + elem(b"\x44\x89", struct.pack(">d", 5000.0))
        + elem(b"\x2a\xd7\xb1", (1_000_000).to_bytes(3, "big")),
    )
    path = tmp_path / "clip.mkv"
    path.write_bytes(elem(b"\x18\x53\x80\x67", info))

    parsed = mkv.parse(path)
    assert parsed["date"] == local_naive(target)
    assert abs(parsed["duration"] - 5.0) < 1e-3


def test_broken_file(tmp_path):
    path = tmp_path / "x.mkv"
    path.write_bytes(b"\x00\x01\x02")
    assert mkv.parse(path) == {}
