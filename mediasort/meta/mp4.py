"""Минимальный парсер контейнера MP4/MOV: дата съёмки и размеры кадра.

Нужен, когда нет ни ffprobe, ни MediaInfo. Читает только заголовки
(moov), не трогая медиаданные.
"""

from __future__ import annotations

import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import local_naive

MP4_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
_CONTAINERS = {
    b"moov", b"trak", b"mdia", b"minf", b"stbl", b"udta", b"edts", b"moof", b"traf",
}
_MAX_BYTES = 48 * 1024 * 1024


def _read_head(path: Path, limit: int = _MAX_BYTES) -> bytes:
    with open(path, "rb") as handle:
        return handle.read(limit)


def _parse_mvhd(body: bytes, offset: int, out: dict) -> None:
    version = body[offset]
    if version == 1:
        created = struct.unpack(">Q", body[offset + 4: offset + 12])[0]
        timescale = struct.unpack(">I", body[offset + 20: offset + 24])[0]
        duration = struct.unpack(">Q", body[offset + 24: offset + 32])[0]
    else:
        created = struct.unpack(">I", body[offset + 4: offset + 8])[0]
        timescale = struct.unpack(">I", body[offset + 12: offset + 16])[0]
        duration = struct.unpack(">I", body[offset + 16: offset + 20])[0]
    if created > 0:
        try:
            out.setdefault(
                "date", local_naive(MP4_EPOCH + timedelta(seconds=created))
            )
        except OverflowError:
            pass
    if timescale and duration:
        out.setdefault("duration", duration / timescale)


def _parse_tkhd(body: bytes, offset: int, out: dict) -> None:
    version = body[offset]
    if version == 1:
        width_off, height_off = offset + 88, offset + 92
    else:
        width_off, height_off = offset + 76, offset + 80
    if height_off + 4 <= len(body):
        width = struct.unpack(">I", body[width_off: width_off + 4])[0] / 65536.0
        height = struct.unpack(">I", body[height_off: height_off + 4])[0] / 65536.0
        if width >= 1 and height >= 1:
            current = out.get("width", 0) * out.get("height", 0)
            if width * height > current:
                out["width"], out["height"] = int(width), int(height)


def _parse_day(body: bytes, offset: int, end: int, out: dict) -> None:
    """Найти data-бокс внутри ilst-элемента вида ©day и прочитать текст."""
    pos = offset
    while pos + 8 <= end:
        size = struct.unpack(">I", body[pos: pos + 4])[0]
        typ = body[pos + 4: pos + 8]
        if size < 8:
            break
        if typ == b"data":
            payload = body[pos + 16: pos + size]
            text = payload.decode("utf-8", "ignore").strip()
            if text and "date" not in out:
                for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                    try:
                        out["date"] = local_naive(datetime.strptime(text, fmt))
                        break
                    except ValueError:
                        continue
        pos += size


def _walk(buf: bytes, start: int, end: int, out: dict, depth: int = 0) -> None:
    if depth > 8:
        return
    pos = start
    while pos + 8 <= end:
        size = struct.unpack(">I", buf[pos: pos + 4])[0]
        typ = buf[pos + 4: pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack(">Q", buf[pos + 8: pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end + 8:
            return
        body_start = pos + header
        body_end = min(pos + size, end)

        try:
            if typ == b"mvhd":
                _parse_mvhd(buf, body_start, out)
            elif typ == b"tkhd":
                _parse_tkhd(buf, body_start, out)
            elif typ in _CONTAINERS:
                _walk(buf, body_start, body_end, out, depth + 1)
            elif typ == b"meta":
                _walk(buf, body_start + 4, body_end, out, depth + 1)
            elif typ[:1] == b"\xa9" and len(typ) == 4:
                _parse_day(buf, body_start, body_end, out)
        except (struct.error, IndexError):
            return
        pos += size
        if size <= 0:
            return


def parse(path: str | Path) -> dict:
    """Вернуть словарь с возможными ключами date, width, height, duration."""
    if Path(path).suffix.lower() not in {".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".f4v"}:
        return {}
    try:
        buf = _read_head(Path(path))
    except OSError:
        return {}
    out: dict = {}
    _walk(buf, 0, len(buf), out)
    return out
