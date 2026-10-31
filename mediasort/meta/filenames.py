"""Дата, зашитая в имя файла: IMG_20230815_123456, PXL_..., photo_2023-08-15_12-34-56."""

from __future__ import annotations

import re
from datetime import datetime

_YEAR_MIN = 1990

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # 2023-08-15 12.34.56 / 2023-08-15_12-34-56 / 2023.08.15-12.34.56
    (
        re.compile(
            r"(?<!\d)(20\d{2})[-_.](\d{2})[-_.](\d{2})[ _T-](\d{2})[.:-](\d{2})[.:-](\d{2})(?!\d)"
        ),
        "имя:дата+время",
    ),
    # 20230815_123456 / IMG20230815123456
    (
        re.compile(
            r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[ _T-]?(\d{2})(\d{2})(\d{2})(?!\d)"
        ),
        "имя:дата+время",
    ),
    # 2023-08-15 / 2023_08_15 / 20230815 (только дата)
    (
        re.compile(r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)"),
        "имя:только дата",
    ),
]


def _build(year: str, month: str, day: str,
           hour: str | None = None, minute: str | None = None,
           second: str | None = None) -> datetime | None:
    try:
        dt = datetime(
            int(year), int(month), int(day),
            int(hour or 0), int(minute or 0), int(second or 0),
        )
    except ValueError:
        return None
    if dt.year < _YEAR_MIN or dt.year > datetime.now().year + 1:
        return None
    return dt


def date_from_name(name: str) -> tuple[datetime, str] | None:
    """Вернуть (дата, подпись источника) или None."""
    stem = name.rsplit(".", 1)[0]

    for pattern, label in _PATTERNS:
        match = pattern.search(stem)
        if not match:
            continue
        groups = match.groups()
        dt = _build(*groups)
        if dt is not None:
            return dt, label

    # Unix-время в имени файла: 1692095696.jpg / 1692095696123.jpg
    if stem.isdigit():
        digits = int(stem)
        try:
            if len(stem) in (10, 13):
                seconds = digits / 1000 if len(stem) == 13 else digits
                dt = datetime.fromtimestamp(seconds)
                if _YEAR_MIN <= dt.year <= datetime.now().year + 1:
                    return dt, "имя:unix-время"
        except (OverflowError, OSError, ValueError):
            pass
    return None
