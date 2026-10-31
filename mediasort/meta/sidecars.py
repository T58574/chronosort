"""Сайдкары: Google Takeout JSON, XMP, AAE."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

_DATE_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})")
_DATE_XMP = re.compile(r'(?:DateTimeOriginal|DateCreated|CreateDate)="([^"]+)"')


def sidecar_candidates(media: Path) -> list[Path]:
    """Возможные файлы-компаньоны рядом с медиа."""
    return [
        media.with_name(media.name + ".json"),          # Google Takeout
        media.with_suffix(".json"),
        media.with_suffix(".xmp"),
        media.with_name(media.stem + ".XMP"),
        media.with_suffix(".aae"),
    ]


def _parse_iso(text: str) -> datetime | None:
    match = _DATE_ISO.search(text)
    if not match:
        return None
    try:
        return datetime(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def read_sidecar_date(media: str | Path) -> tuple[datetime, str] | None:
    """Дата из JSON/XMP-сайдкара, если он есть."""
    media_path = Path(media)
    for candidate in sidecar_candidates(media_path):
        if not candidate.exists():
            continue
        if candidate.suffix.lower() == ".json":
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8", errors="ignore"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            for key in ("photoTakenTime", "creationTime"):
                block = payload.get(key)
                if isinstance(block, dict) and block.get("timestamp"):
                    try:
                        dt = datetime.fromtimestamp(int(block["timestamp"]))
                        return dt, f"сайдкар:{key}"
                    except (TypeError, ValueError, OSError):
                        continue
        elif candidate.suffix.lower() in (".xmp", ".aae"):
            try:
                text = candidate.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            match = _DATE_XMP.search(text)
            if match:
                dt = _parse_iso(match.group(1))
                if dt:
                    return dt, "сайдкар:XMP"
            dt = _parse_iso(text)
            if dt:
                return dt, "сайдкар:XMP"
    return None
