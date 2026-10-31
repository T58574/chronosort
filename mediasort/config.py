"""Настройки запуска и структура папок по умолчанию."""

from __future__ import annotations

import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import APP_NAME

#: Схемы раскладки. Пользователь выбрал «по дате + типу».
PHOTO_TREE = "Photos/{year}/{year}-{month}"
VIDEO_TREE = "Videos/{year}/{year}-{month}"
SCREENSHOT_TREE = "Screenshots/{year}/{year}-{month}"
UNKNOWN_TREE = "Unsorted/{year}/{year}-{month}"
#: Шаблон имени файла: дата_время_исходное_имя.jpg
FILENAME_TEMPLATE = "{date}_{time}_{original}{ext}"
DEFAULT_SUBDIR = "_Sorted"


def state_root() -> Path:
    """Каталог состояния: журналы, индекс, логи, блокировки.

    Пробуем стандартные места по очереди: переменная окружения,
    LOCALAPPDATA, папка проекта, временный каталог. Первое, куда
    реально можно писать, и становится рабочим.
    """
    global _STATE_ROOT
    if _STATE_ROOT is not None:
        return _STATE_ROOT

    candidates: list[Path] = []
    override = os.environ.get("MEDIASORT_STATE")
    if override:
        candidates.append(Path(override).expanduser())
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            candidates.append(Path(base) / APP_NAME)
    else:
        base = os.environ.get("XDG_STATE_HOME")
        candidates.append(
            (Path(base) if base else Path.home() / ".local" / "state") / "mediasort"
        )
    candidates.append(Path(__file__).resolve().parent.parent / "state")
    candidates.append(Path(tempfile.gettempdir()) / APP_NAME)

    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            _STATE_ROOT = candidate
            return candidate
        except OSError:
            continue

    fallback = Path(tempfile.gettempdir()) / APP_NAME
    _STATE_ROOT = fallback
    return fallback


_STATE_ROOT: Path | None = None


@dataclass(slots=True)
class Settings:
    """Полные настройки одного прогона."""

    source: Path
    dest: Path | None = None
    mode: str = "copy"  # copy | move

    photo_tree: str = PHOTO_TREE
    video_tree: str = VIDEO_TREE
    screenshot_tree: str = SCREENSHOT_TREE
    unknown_tree: str = UNKNOWN_TREE
    filename: str = FILENAME_TEMPLATE
    rename: bool = True
    #: Не добавлять дату второй раз, если имя уже начинается с неё.
    avoid_double_date: bool = True

    dedupe: bool = True
    quarantine_dir: str = "_Duplicates"
    junk_policy: str = "ignore"  # ignore | quarantine
    fallback_mtime: bool = True
    verify_hash: bool = True
    min_size: int = 0
    include_hidden: bool = False
    follow_links: bool = False

    exclude: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        self.source = Path(self.source).expanduser().absolute()
        if self.dest is None:
            self.dest = self.source / DEFAULT_SUBDIR
        self.dest = Path(self.dest).expanduser().absolute()
        if self.mode not in ("copy", "move"):
            raise ValueError(f"Неизвестный режим: {self.mode}")
        if self.junk_policy not in ("ignore", "quarantine"):
            raise ValueError(f"Неизвестная политика для мусора: {self.junk_policy}")
        self.exclude = tuple(self.exclude)

    # ------------------------------------------------------------------
    def validate(self) -> list[str]:
        """Список проблем; пустой список — можно работать."""
        from .safety import check_paths

        errors = check_paths(self.source, self.dest, mode=self.mode)
        if self.dest == self.source:
            errors.append(
                "Папка назначения совпадает с источником: файлы будут "
                "перемешаны с оригиналами. Выбери подпапку, например _Sorted."
            )
        if self.mode == "move":
            try:
                from .devices import drive_type

                kind = drive_type(self.source)
            except Exception:
                kind = ""
            if kind in ("съёмный", "сетевой"):
                errors.append(
                    f"Источник на {kind} носителе — перенос запрещён, "
                    "используй копирование."
                )
        return errors

    def tree_for(self, group: str, screenshot: bool = False) -> str:
        if screenshot:
            return self.screenshot_tree
        if group == "video":
            return self.video_tree
        if group == "photo":
            return self.photo_tree
        return self.unknown_tree

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["source"] = str(self.source)
        data["dest"] = str(self.dest) if self.dest else None
        data["exclude"] = list(self.exclude)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        payload = dict(data)
        payload["exclude"] = tuple(payload.get("exclude") or ())
        return cls(**payload)

    def summary(self) -> str:
        mode = "копирование" if self.mode == "copy" else "перенос"
        return f"{mode}: {self.source} → {self.dest}"
