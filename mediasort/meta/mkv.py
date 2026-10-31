"""Минимальный парсер MKV/WebM: дата съёмки из Info/DateUTC."""

from __future__ import annotations

import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import local_naive

MKV_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)

ID_SEGMENT = b"\x18\x53\x80\x67"
ID_INFO = b"\x15\x49\xa9\x66"
ID_DATE_UTC = b"\x44\x61"
ID_DURATION = b"\x44\x89"
ID_TIMECODE_SCALE = b"\x2a\xd7\xb1"
ID_TRACKS = b"\x16\x54\xae\x6b"
ID_TRACK_ENTRY = b"\xae"
ID_PIXEL_WIDTH = b"\xb0"
ID_PIXEL_HEIGHT = b"\xba"

_MAX_BYTES = 16 * 1024 * 1024


def _vint(data: bytes, pos: int, *, keep_marker: bool) -> tuple[int, int]:
    """Прочитать EBML VINT. Возвращает (значение, длина в байтах)."""
    if pos >= len(data):
        raise IndexError("конец данных")
    first = data[pos]
    if first == 0:
        raise ValueError("нулевой VINT")
    length = 1
    mask = 0x80
    while not (first & mask):
        mask >>= 1
        length += 1
        if length > 8:
            raise ValueError("слишком длинный VINT")
    value = first if keep_marker else (first & (mask - 1))
    for i in range(1, length):
        value = (value << 8) | data[pos + i]
    return value, length


def _read_child(data: bytes, pos: int, end: int) -> tuple[bytes, int, int]:
    """Вернуть (id, начало данных, конец данных) для элемента."""
    elem_id, id_len = _vint(data, pos, keep_marker=True)
    size, size_len = _vint(data, pos + id_len, keep_marker=False)
    id_bytes = data[pos: pos + id_len]
    body_start = pos + id_len + size_len
    body_end = min(body_start + size, end)
    return id_bytes, body_start, body_end


def _uint(body: bytes) -> int:
    return int.from_bytes(body, "big") if body else 0


def _float(body: bytes) -> float:
    if len(body) == 4:
        return struct.unpack(">f", body)[0]
    if len(body) == 8:
        return struct.unpack(">d", body)[0]
    return 0.0


def parse(path: str | Path) -> dict:
    """Вернуть словарь с возможными ключами date, width, height, duration."""
    if Path(path).suffix.lower() not in {".mkv", ".webm", ".mka"}:
        return {}
    try:
        with open(path, "rb") as handle:
            data = handle.read(_MAX_BYTES)
    except OSError:
        return {}

    out: dict = {}
    idx = data.find(ID_INFO)
    if idx < 0:
        idx = data.find(ID_SEGMENT)
        if idx < 0:
            return {}
        return out

    try:
        _, start, end = _read_child(data, idx, len(data))
    except (IndexError, ValueError):
        return out

    timecode_scale = 1_000_000
    duration_value = 0.0
    pos = start
    while pos < end:
        try:
            elem_id, body_start, body_end = _read_child(data, pos, end)
        except (IndexError, ValueError):
            break
        body = data[body_start:body_end]
        if elem_id == ID_DATE_UTC and len(body) == 8:
            nanos = int.from_bytes(body, "big", signed=True)
            try:
                out["date"] = local_naive(MKV_EPOCH + timedelta(microseconds=nanos / 1000))
            except OverflowError:
                pass
        elif elem_id == ID_DURATION:
            duration_value = _float(body)
        elif elem_id == ID_TIMECODE_SCALE:
            timecode_scale = _uint(body) or timecode_scale
        pos = body_end
        if body_end <= pos - 1:
            break

    if duration_value:
        out["duration"] = duration_value * timecode_scale / 1e9

    # Размеры кадра ищем в Tracks (обычно сразу после Info).
    tracks_idx = data.find(ID_TRACKS, max(0, idx))
    if tracks_idx > 0:
        try:
            _, t_start, t_end = _read_child(data, tracks_idx, len(data))
            pos = t_start
            while pos < t_end:
                elem_id, body_start, body_end = _read_child(data, pos, t_end)
                if elem_id == ID_TRACK_ENTRY:
                    inner = body_start
                    while inner < body_end:
                        cid, c_start, c_end = _read_child(data, inner, body_end)
                        body = data[c_start:c_end]
                        if cid == ID_PIXEL_WIDTH:
                            out["width"] = _uint(body)
                        elif cid == ID_PIXEL_HEIGHT:
                            out["height"] = _uint(body)
                        inner = c_end
                pos = body_end
        except (IndexError, ValueError):
            pass
    return out
