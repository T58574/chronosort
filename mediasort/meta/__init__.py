"""Извлечение метаданных медиафайлов."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class MediaMeta:
    """Всё, что удалось узнать о файле."""

    date: datetime | None = None
    date_source: str = ""
    make: str = ""
    model: str = ""
    width: int = 0
    height: int = 0
    duration: float = 0.0
    gps: tuple[float, float] | None = None
    orientation: int = 0
    warnings: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def camera(self) -> str:
        parts = [p for p in (self.make, self.model) if p]
        return " ".join(parts)

    @property
    def resolution(self) -> tuple[int, int]:
        return (self.width, self.height)

    @property
    def pixels(self) -> int:
        return self.width * self.height

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date.isoformat() if self.date else None,
            "date_source": self.date_source,
            "make": self.make,
            "model": self.model,
            "width": self.width,
            "height": self.height,
            "duration": self.duration,
            "gps": list(self.gps) if self.gps else None,
            "orientation": self.orientation,
            "warnings": list(self.warnings),
            "extra": self.extra,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MediaMeta":
        date = None
        if data.get("date"):
            try:
                date = datetime.fromisoformat(data["date"])
            except ValueError:
                date = None
        gps = data.get("gps")
        return cls(
            date=date,
            date_source=data.get("date_source", ""),
            make=data.get("make", ""),
            model=data.get("model", ""),
            width=int(data.get("width") or 0),
            height=int(data.get("height") or 0),
            duration=float(data.get("duration") or 0),
            gps=(float(gps[0]), float(gps[1])) if gps else None,
            orientation=int(data.get("orientation") or 0),
            warnings=list(data.get("warnings") or []),
            extra=dict(data.get("extra") or {}),
        )


def read_meta(path: str | Path, kind: str) -> MediaMeta:
    """Собрать метаданные. Никогда не бросает исключений на битых файлах."""
    from . import filenames

    p = Path(path)
    meta = MediaMeta()

    try:
        if kind == "photo":
            from . import images

            meta = images.read(p)
        elif kind == "video":
            from . import video

            meta = video.read(p)
    except Exception as exc:  # битый/неподдерживаемый файл
        meta.warnings.append(f"метаданные недоступны: {exc.__class__.__name__}")

    if meta.date is None:
        found = filenames.date_from_name(p.name)
        if found is not None:
            meta.date, meta.date_source = found
    return meta


def local_naive(dt: datetime) -> datetime:
    """Привести дату к локальному времени без tz-информации."""
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt
