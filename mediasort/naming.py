"""Шаблоны путей и имён: {year}/{year}-{month}/, {date}_{time}_{original}."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from .meta import MediaMeta
from .util import sanitize_component

_TOKEN_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class TemplateError(ValueError):
    """Ошибка в шаблоне имени/пути."""


def _slug(text: str, limit: int = 60) -> str:
    cleaned = sanitize_component(text, max_len=limit)
    return cleaned.replace(" ", "_")


def context_for(
    *,
    dt: datetime | None,
    meta: MediaMeta | None,
    stem: str,
    ext: str,
    kind: str,
    group: str = "",
    index: int = 0,
    hash8: str = "",
) -> dict[str, str]:
    """Словарь подстановок для шаблона."""
    dt = dt or datetime(1970, 1, 1)
    meta = meta or MediaMeta()
    extension = ext if ext.startswith(".") or not ext else f".{ext}"
    return {
        "year": f"{dt.year:04d}",
        "month": f"{dt.month:02d}",
        "day": f"{dt.day:02d}",
        "hour": f"{dt.hour:02d}",
        "minute": f"{dt.minute:02d}",
        "second": f"{dt.second:02d}",
        "date": dt.strftime("%Y-%m-%d"),
        "time": dt.strftime("%H-%M-%S"),
        "datetime": dt.strftime("%Y-%m-%d_%H-%M-%S"),
        "year_month": dt.strftime("%Y-%m"),
        "month_name": _MONTHS[dt.month - 1],
        "original": _slug(stem),
        "ext": extension,
        "ext_no_dot": extension.lstrip(".").lower(),
        "make": _slug(meta.make),
        "model": _slug(meta.model),
        "camera": _slug(meta.camera) or "unknown",
        "kind": kind,
        "group": group,
        "seq": f"{index + 1:04d}",
        "hash8": hash8[:8],
    }


_MONTHS = [
    "01-январь", "02-февраль", "03-март", "04-апрель", "05-май", "06-июнь",
    "07-июль", "08-август", "09-сентябрь", "10-октябрь", "11-ноябрь", "12-декабрь",
]


def render(template: str, ctx: dict[str, str]) -> str:
    """Подставить значения в шаблон. Неизвестный токен — ошибка."""

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token not in ctx:
            known = ", ".join(sorted(ctx))
            raise TemplateError(
                f"Неизвестный токен {{{token}}}. Доступны: {known}"
            )
        return ctx[token]

    return _TOKEN_RE.sub(replace, template)


def render_relative_path(
    tree_template: str,
    filename_template: str,
    ctx: dict[str, str],
) -> Path:
    """Собрать относительный путь: дерево папок + имя файла."""
    tree_text = render(tree_template, ctx).replace("\\", "/")
    parts = [sanitize_component(part) for part in tree_text.split("/") if part.strip()]
    name = sanitize_component(render(filename_template, ctx))
    if not name:
        raise TemplateError("Шаблон имени дал пустое имя файла")
    return Path(*parts, name) if parts else Path(name)
