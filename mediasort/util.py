"""Мелкие утилиты: пути Windows, размеры, безопасные имена."""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import PurePath
from pathlib import Path

IS_WINDOWS = os.name == "nt"

#: Символы, недопустимые в именах файлов Windows.
INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
#: Зарезервированные имена устройств (нельзя использовать как имя файла).
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)
}
MAX_COMPONENT = 120


def long_path(path: str | Path) -> str:
    """Вернуть путь с префиксом ``\\\\?\\``, если он длиннее лимита Win32.

    Нужно для файлов глубже 260 символов. Для коротких путей возвращается
    исходная строка без изменений.
    """
    text = str(path)
    if not IS_WINDOWS or text.startswith("\\\\?\\"):
        return text
    if len(text) < 250:
        return text
    absolute = os.path.abspath(text)
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def human_size(num: float | int | None) -> str:
    """Человекочитаемый размер: 12,4 МБ."""
    if not num:
        return "0 Б"
    value = float(num)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            if unit == "Б":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}".replace(".", ",")
        value /= 1024
    return f"{value:.1f} ТБ"


def sanitize_component(name: str, max_len: int = MAX_COMPONENT) -> str:
    """Сделать строку безопасным компонентом пути Windows.

    - заменяет запрещённые символы,
    - убирает хвостовые точки и пробелы,
    - экранирует зарезервированные имена (CON, NUL, COM1...),
    - ограничивает длину.
    """
    text = unicodedata.normalize("NFC", str(name))
    text = INVALID_CHARS.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(". ")
    if not text:
        text = "_"
    stem, suffix = split_ext(text)
    if stem.upper() in RESERVED_NAMES:
        text = f"_{text}"
    if len(text) > max_len:
        stem, suffix = split_ext(text)
        keep = max(1, max_len - len(suffix))
        text = (stem[:keep].strip(". ") or "_") + suffix
    return text


def split_ext(name: str) -> tuple[str, str]:
    """Разделить имя на (стем, расширение с точкой)."""
    pure = PurePath(str(name))
    return pure.stem, pure.suffix


def same_volume(a: str | Path, b: str | Path) -> bool:
    """Лежат ли пути на одном томе (для выбора rename вместо copy)."""
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        drive_a = os.path.splitdrive(os.path.abspath(str(a)))[0].lower()
        drive_b = os.path.splitdrive(os.path.abspath(str(b)))[0].lower()
        return drive_a == drive_b


def free_space(path: str | Path) -> int:
    """Свободное место на томе, где находится путь (или его родитель)."""
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = os.statvfs(probe) if hasattr(os, "statvfs") else None
    if usage is not None:  # pragma: no cover - не Windows
        return usage.f_bavail * usage.f_frsize
    import shutil

    return shutil.disk_usage(probe).free


def is_hidden(entry: os.DirEntry) -> bool:
    """Скрытый ли файл/папка (по атрибутам Windows или точке в имени)."""
    if entry.name.startswith("."):
        return True
    if not IS_WINDOWS:
        return False
    try:
        attributes = entry.stat(follow_symlinks=False).st_file_attributes
    except (OSError, AttributeError):
        return False
    return bool(attributes & 0x2)  # FILE_ATTRIBUTE_HIDDEN
