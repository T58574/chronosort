"""Метаданные видео: MediaInfo (если есть) + собственные парсеры."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from . import MediaMeta, local_naive

_DATE_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}):(\d{2}))?"
)


def _parse_date_text(text: object) -> datetime | None:
    if not text:
        return None
    match = _DATE_RE.search(str(text))
    if not match:
        return None
    year, month, day, hour, minute, second = match.groups()
    try:
        dt = datetime(
            int(year), int(month), int(day),
            int(hour or 0), int(minute or 0), int(second or 0),
        )
    except ValueError:
        return None
    if str(text).strip().upper().startswith("UTC"):
        dt = dt.replace(tzinfo=timezone.utc)
        dt = local_naive(dt)
    return dt


def _from_mediainfo(path: Path) -> MediaMeta:
    from pymediainfo import MediaInfo

    meta = MediaMeta()
    info = MediaInfo.parse(str(path))
    general = next((t for t in info.tracks if t.track_type == "General"), None)
    videos = [t for t in info.tracks if t.track_type == "Video"]

    if general is not None:
        for attribute, label in (
            ("recorded_date", "video:recorded"),
            ("encoded_date", "video:encoded"),
            ("tagged_date", "video:tagged"),
            ("file_created_date", "video:created"),
        ):
            date = _parse_date_text(getattr(general, attribute, None))
            if date is not None:
                meta.date, meta.date_source = date, label
                break
        duration = getattr(general, "duration", None)
        try:
            meta.duration = float(duration) / 1000.0 if duration else 0.0
        except (TypeError, ValueError):
            meta.duration = 0.0
        # Контейнер и кодек нужны, чтобы не перекодировать уже сжатое видео.
        meta.extra["container"] = str(getattr(general, "format", "") or "").upper()
        bitrate = getattr(general, "overall_bit_rate", None)
        try:
            meta.extra["bitrate"] = int(bitrate) if bitrate else 0
        except (TypeError, ValueError):
            meta.extra["bitrate"] = 0

    #: Есть ли вообще видеопоток. У записей с телефона бывает только звук
    #: (AAC) под расширением .mp4 — такое нельзя перекодировать в видео.
    meta.extra["has_video"] = bool(videos)

    if videos:
        track = videos[0]
        meta.extra["video_codec"] = str(getattr(track, "format", "") or "").upper()
        try:
            meta.width = int(track.width or 0)
            meta.height = int(track.height or 0)
        except (TypeError, ValueError):
            pass
        if not meta.duration:
            try:
                meta.duration = float(track.duration or 0) / 1000.0
            except (TypeError, ValueError):
                pass
        rotation = getattr(track, "rotation", None)
        try:
            if rotation is not None and abs(float(rotation)) % 180 == 90:
                meta.width, meta.height = meta.height, meta.width
        except (TypeError, ValueError):
            pass
    return meta


def read(path: str | Path) -> MediaMeta:
    """Собрать метаданные видео, комбинируя доступные источники."""
    from . import mkv, mp4

    p = Path(path)
    meta = MediaMeta()
    warnings: list[str] = []

    try:
        meta = _from_mediainfo(p)
    except Exception as exc:
        warnings.append(f"MediaInfo недоступен ({exc.__class__.__name__})")

    if meta.date is None or not meta.width or not meta.duration:
        parsed: dict = {}
        try:
            parsed = mp4.parse(p) or mkv.parse(p)
        except Exception:
            parsed = {}
        if parsed:
            if meta.date is None and parsed.get("date"):
                meta.date = parsed["date"]
                meta.date_source = "video:container"
            if not meta.width and parsed.get("width"):
                meta.width = int(parsed["width"])
                meta.height = int(parsed.get("height") or 0)
            if not meta.duration and parsed.get("duration"):
                meta.duration = float(parsed["duration"])

    meta.warnings.extend(warnings)
    return meta
