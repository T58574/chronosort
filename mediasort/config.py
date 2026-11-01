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
#: Пресет «только сжать»: сюда складывается результат.
DEFAULT_COMPRESS_SUBDIR = "_Compressed"

#: Допустимые видеокодеки (подробности — в ffmpeg.CODECS).
VIDEO_CODECS = (
    "hevc", "h264", "av1",
    "hevc_amf", "av1_amf", "h264_amf",
    "hevc_nvenc", "av1_nvenc", "h264_nvenc",
)


def _candidate_roots() -> list[Path]:
    """Стандартные места состояния в порядке приоритета."""
    candidates: list[Path] = []
    override = os.environ.get("MEDIASORT_STATE")
    if override:
        candidates.append(Path(override).expanduser())
    #: Портативный режим: состояние лежит рядом с программой (в git-папке),
    #: чтобы журналы, кэш и ffmpeg были в одном месте. Если писать туда
    #: нельзя (установка в Program Files), уходим в стандартные каталоги.
    candidates.append(Path(__file__).resolve().parent.parent / "state")
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            candidates.append(Path(base) / APP_NAME)
    else:
        base = os.environ.get("XDG_STATE_HOME")
        candidates.append(
            (Path(base) if base else Path.home() / ".local" / "state") / "mediasort"
        )
    candidates.append(Path(tempfile.gettempdir()) / APP_NAME)

    unique: list[Path] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return unique


def state_root() -> Path:
    """Рабочий каталог состояния: сюда пишем журналы, кэш, логи, блокировки.

    Пробуем места по очереди: переменная окружения, папка ``state`` рядом
    с программой, LOCALAPPDATA, временный каталог. Первое, куда реально
    можно писать, и становится рабочим. Так у portable-запуска всё
    (журналы, ffmpeg, настройки) лежит в одной папке проекта.
    """
    global _STATE_ROOT
    if _STATE_ROOT is not None:
        return _STATE_ROOT

    for candidate in _candidate_roots():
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


def state_roots() -> list[Path]:
    """Все каталоги состояния для чтения: рабочий + исходные.

    Каталог может быть доступен только на чтение (запуск в песочнице,
    чужой профиль). Программа всё равно обязана видеть там журналы
    прогонов и установленный ffmpeg — иначе «ломаются» кодеки и история.
    """
    roots: list[Path] = [state_root()]
    for candidate in _candidate_roots():
        try:
            if candidate.is_dir() and candidate not in roots:
                roots.append(candidate)
        except OSError:
            continue
    return roots


_STATE_ROOT: Path | None = None


@dataclass(slots=True)
class Settings:
    """Полные настройки одного прогона."""

    source: Path
    dest: Path | None = None
    mode: str = "copy"  # copy | move
    #: sort — раскладывать по датам, compress — только сжать с сохранением структуры.
    preset: str = "sort"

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
    #: Повторный запуск сверяется с журналами прошлых прогонов и не
    #: перекодирует то, что уже лежит в папке назначения.
    reuse_completed: bool = True
    #: Если сжатие файла не удалось (битый файл, нет видеопотока), скопировать
    #: оригинал как есть. Файл никогда не должен пропадать из результата.
    fallback_copy_on_error: bool = True
    #: Сколько секунд ждать продвижения кодирования, прежде чем признать
    #: зависание и погасить ffmpeg (0 — ждать бесконечно).
    transcode_stall_seconds: int = 180
    #: Если результат сжатия не меньше оригинала — пробовать более сильные
    #: параметры (выше CRF/QP у видео, ниже качество у фото).
    retry_stronger: bool = True
    #: Сколько дополнительных попыток подбора. 0 — не подбирать.
    retry_steps: int = 3
    min_size: int = 0
    include_hidden: bool = False
    follow_links: bool = False

    # --- сжатие ------------------------------------------------------
    #: Перекодировать видео (по умолчанию выключено).
    compress_video: bool = False
    video_codec: str = "hevc"  # hevc | h264 | av1
    video_crf: int = 26
    video_preset: str = "medium"
    video_max_height: int = 0
    video_min_size_mb: int = 0
    #: Сколько файлов кодировать одновременно (0 = авто: 3 для GPU, 1 для CPU).
    video_workers: int = 0
    #: Приводить фото к одному формату.
    photo_convert: bool = False
    photo_format: str = "avif"  # avif | heic | webp | jpeg
    photo_quality: int = 80
    photo_max_dimension: int = 0
    #: Не сохранять результат, если он оказался больше исходника.
    keep_if_bigger: bool = True

    exclude: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        self.source = Path(self.source).expanduser().absolute()
        if self.dest is None:
            self.dest = self.source / DEFAULT_SUBDIR
        self.dest = Path(self.dest).expanduser().absolute()
        if self.mode not in ("copy", "move"):
            raise ValueError(f"Неизвестный режим: {self.mode}")
        if self.preset not in ("sort", "compress"):
            raise ValueError(f"Неизвестный пресет: {self.preset}")
        if self.preset == "compress":
            # Сжатие никогда не переносит: оригиналы должны остаться.
            self.mode = "copy"
        if self.junk_policy not in ("ignore", "quarantine"):
            raise ValueError(f"Неизвестная политика для мусора: {self.junk_policy}")
        if self.video_codec not in VIDEO_CODECS:
            raise ValueError(f"Неизвестный видеокодек: {self.video_codec}")
        if self.photo_format not in ("heic", "avif", "webp", "jpeg"):
            raise ValueError(f"Неизвестный формат фото: {self.photo_format}")
        self.exclude = tuple(self.exclude)
        #: Без подбора вторая попытка не имеет смысла.
        self.retry_steps = max(0, min(6, int(self.retry_steps)))
        self.transcode_stall_seconds = max(0, int(self.transcode_stall_seconds))
        if not self.retry_stronger:
            self.retry_steps = 0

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
        if self.mode == "move" and (self.compress_video or self.photo_convert):
            errors.append(
                "Перенос вместе со сжатием запрещён: перекодированный файл "
                "не заменит оригинал. Используй копирование — оригиналы останутся."
            )
        if self.preset == "compress" and not (self.compress_video or self.photo_convert):
            errors.append(
                "Пресет «только сжать»: включи сжатие видео и/или приведение фото "
                "к формату — иначе сжимать нечего."
            )
        if self.compress_video:
            try:
                from . import ffmpeg as ffmpeg_tools

                if ffmpeg_tools.find_ffmpeg() is None:
                    errors.append(
                        "Для сжатия видео нужен ffmpeg: python -m mediasort get-ffmpeg"
                    )
                elif not ffmpeg_tools.encoder_works(self.video_codec):
                    errors.append(
                        f"Кодек «{self.video_codec}» недоступен на этой машине. "
                        "Выбери другой в «Кодек и качество»."
                    )
            except Exception:
                pass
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
