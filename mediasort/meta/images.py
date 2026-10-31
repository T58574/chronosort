"""EXIF-метаданные изображений (JPEG, HEIC, TIFF, RAW)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from . import MediaMeta, local_naive

try:  # HEIC/HEIF поддержка, если установлен pillow-heif
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover - библиотека опциональна
    pillow_heif = None  # type: ignore[assignment]

EXIF_IFD_POINTER = 0x8769
GPS_IFD_POINTER = 0x8825

TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME_DIGITIZED = 36868
TAG_DATETIME = 306
TAG_MAKE = 271
TAG_MODEL = 272
TAG_ORIENTATION = 274


def _parse_exif_datetime(value: object) -> datetime | None:
    """Разобрать EXIF-дату вида '2023:08:15 12:34:56'."""
    if value is None:
        return None
    text = str(value).strip().replace("\x00", "")
    if not text:
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    try:  # иногда с субсекундами
        return datetime.fromisoformat(text.replace(":", "-", 2))
    except ValueError:
        return None


def _to_float(value: object) -> float:
    try:
        if isinstance(value, tuple):
            num, den = value[0], value[1]
            return float(num) / float(den) if den else 0.0
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _gps_decimal(values: object, ref: object) -> float | None:
    try:
        degrees, minutes, seconds = values  # type: ignore[misc]
    except (TypeError, ValueError):
        return None
    result = _to_float(degrees) + _to_float(minutes) / 60 + _to_float(seconds) / 3600
    if str(ref).upper() in ("S", "W"):
        result = -result
    return round(result, 7)


def read(path: str | Path) -> MediaMeta:
    """Прочитать EXIF. Возвращает пустую структуру, если данных нет."""
    from PIL import Image

    meta = MediaMeta()
    with Image.open(path) as image:
        meta.width, meta.height = image.size
        try:
            exif = image.getexif()
        except Exception:
            return meta
        if not exif:
            return meta

        meta.orientation = int(exif.get(TAG_ORIENTATION) or 0)
        meta.make = str(exif.get(TAG_MAKE) or "").strip()
        meta.model = str(exif.get(TAG_MODEL) or "").strip()

        exif_ifd: dict[int, object] = {}
        try:
            exif_ifd = dict(exif.get_ifd(EXIF_IFD_POINTER))
        except (KeyError, AttributeError, OSError):
            exif_ifd = {}

        date = None
        for tag, label in (
            (TAG_DATETIME_ORIGINAL, "exif:DateTimeOriginal"),
            (TAG_DATETIME_DIGITIZED, "exif:DateTimeDigitized"),
        ):
            date = _parse_exif_datetime(exif_ifd.get(tag) or exif.get(tag))
            if date is not None:
                meta.date, meta.date_source = date, label
                break
        if date is None:
            flat = _parse_exif_datetime(exif.get(TAG_DATETIME))
            if flat is not None:
                meta.date, meta.date_source = flat, "exif:DateTime"

        gps_ifd: dict[int, object] = {}
        try:
            gps_ifd = dict(exif.get_ifd(GPS_IFD_POINTER))
        except (KeyError, AttributeError, OSError):
            gps_ifd = {}
        if gps_ifd:
            lat = _gps_decimal(gps_ifd.get(2), gps_ifd.get(1))
            lon = _gps_decimal(gps_ifd.get(4), gps_ifd.get(3))
            if lat is not None and lon is not None:
                meta.gps = (lat, lon)

        if meta.date is not None:
            meta.date = local_naive(meta.date)
    return meta
