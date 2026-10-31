"""Классификация файлов по расширению и имени."""

from __future__ import annotations

import re
from pathlib import Path

PHOTO_EXT = {
    ".jpg", ".jpeg", ".jpe", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff",
    ".bmp", ".gif", ".avif", ".jxl",
}
RAW_EXT = {
    ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".dng", ".raf",
    ".orf", ".rw2", ".pef", ".srw", ".3fr", ".erf", ".kdc", ".mef", ".mos",
    ".mrw", ".x3f", ".iiq",
}
VIDEO_EXT = {
    ".mp4", ".m4v", ".mov", ".avi", ".mkv", ".webm", ".wmv", ".mpg", ".mpeg",
    ".m2ts", ".mts", ".ts", ".3gp", ".3g2", ".flv", ".f4v", ".ogv", ".vob",
    ".asf", ".divx", ".mxf", ".insv",
}
SIDECAR_EXT = {".xmp", ".aae", ".thm", ".srt", ".vtt", ".json"}
JUNK_NAMES = {
    "thumbs.db", "ehthumbs.db", "desktop.ini", ".ds_store", ".localized",
    "icon\r",
}
JUNK_EXT = {".tmp", ".part", ".crdownload", ".download", ".partial", ".!ut"}

_SCREENSHOT_RE = re.compile(
    r"(screen[\s_-]?shot|скриншот|screenshot|snipaste|xnip|greenshot|"
    r"^shot[\s_-]|^image[\s_-]?\d*\.png$|^снимок)",
    re.IGNORECASE,
)


def kind_of(path: str | Path) -> str:
    """Вернуть одну из категорий: photo, video, sidecar, junk, other."""
    name = Path(path).name
    suffix = Path(path).suffix.lower()
    lowered = name.lower()

    if lowered in JUNK_NAMES or suffix in JUNK_EXT or name.startswith("~$"):
        return "junk"
    if suffix in PHOTO_EXT or suffix in RAW_EXT:
        return "photo"
    if suffix in VIDEO_EXT:
        return "video"
    if suffix in SIDECAR_EXT:
        return "sidecar"
    return "other"


def is_raw(path: str | Path) -> bool:
    return Path(path).suffix.lower() in RAW_EXT


def is_screenshot(path: str | Path) -> bool:
    """Похоже ли имя на скриншот."""
    return bool(_SCREENSHOT_RE.search(Path(path).stem))


def media_group(kind: str) -> str:
    """Группа для дерева папок."""
    return {"photo": "photo", "video": "video"}.get(kind, "other")
