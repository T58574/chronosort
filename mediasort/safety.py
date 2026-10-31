"""Предохранители: защищённые пути, свободное место, блокировка запуска."""

from __future__ import annotations

import os
import time
from pathlib import Path

from .util import free_space


class UnsafePathError(Exception):
    """Путь опасно сортировать или писать в него."""


class LockError(Exception):
    """Уже запущен другой экземпляр."""


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _protected_dirs() -> list[Path]:
    """Каталоги, в которых программе делать нечего."""
    dirs: list[Path] = []
    if os.name == "nt":
        system_drive = os.environ.get("SystemDrive", "C:") + "\\"
        windir = os.environ.get("SystemRoot") or os.path.join(system_drive, "Windows")
        dirs += [
            Path(windir),
            Path(os.environ.get("ProgramFiles", system_drive + "Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", system_drive + "Program Files (x86)")),
            Path(os.environ.get("ProgramData", system_drive + "ProgramData")),
            Path(os.environ.get("LOCALAPPDATA", "")),
            Path(os.environ.get("APPDATA", "")),
            Path(os.environ.get("USERPROFILE", "")) / "AppData",
            Path(os.path.join(system_drive, "$Recycle.Bin")),
            Path(os.path.join(system_drive, "System Volume Information")),
        ]
    else:  # pragma: no cover
        dirs += [Path("/proc"), Path("/sys"), Path("/dev"), Path("/boot")]
    return [d for d in dirs if str(d) and str(d) not in ("", ".")]


def is_within(child: str | Path, parent: str | Path) -> bool:
    """Находится ли ``child`` внутри ``parent`` (включая сам parent)."""
    child_n = _norm(child)
    parent_n = _norm(parent)
    if child_n == parent_n:
        return True
    return child_n.startswith(parent_n.rstrip("\\/") + os.sep)


def _drive_root(path: str | Path) -> bool:
    abs_path = os.path.abspath(str(path))
    parent = os.path.dirname(abs_path.rstrip("\\/"))
    return parent == abs_path or os.path.dirname(abs_path) == abs_path


def check_paths(source: Path, dest: Path | None, *, mode: str = "copy") -> list[str]:
    """Проверить источник и назначение. Возвращает список ошибок."""
    errors: list[str] = []

    if not source.exists():
        errors.append(f"Источник не найден: {source}")
        return errors
    if not source.is_dir():
        errors.append(f"Источник не является папкой: {source}")
        return errors
    if _drive_root(source):
        errors.append(
            "Нельзя указывать корень диска как источник — выбери конкретную папку."
        )

    for protected in _protected_dirs():
        if str(protected) == "" or str(protected) == ".":
            continue
        if is_within(source, protected):
            errors.append(f"Источник лежит в защищённой системной папке: {protected}")
            break

    if dest is not None:
        for protected in _protected_dirs():
            if str(protected) == "" or str(protected) == ".":
                continue
            if is_within(dest, protected):
                errors.append(f"Папка назначения внутри защищённой папки: {protected}")
                break

    return errors


def assert_enough_space(dest: Path, needed_bytes: int, *, margin: float = 1.05) -> None:
    """Проверить, что на диске назначения хватит места."""
    try:
        available = free_space(dest)
    except OSError:
        return
    required = int(needed_bytes * margin)
    if required > available:
        raise UnsafePathError(
            "Не хватает места: нужно "
            f"{required / 1024**3:.1f} ГБ, свободно {available / 1024**3:.1f} ГБ"
        )


class ProcessLock:
    """Файловая блокировка, чтобы два экземпляра не работали одновременно."""

    STALE_AFTER = 12 * 3600

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._owned = False

    def __enter__(self) -> "ProcessLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if self._is_stale():
                try:
                    self.path.unlink()
                except OSError:
                    pass
                return self.__enter__()
            raise LockError(
                "Уже выполняется другой экземпляр MediaSorter "
                f"(блокировка: {self.path}). Закрой его или удали файл блокировки."
            ) from None
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        self._owned = True
        return self

    def _is_stale(self) -> bool:
        try:
            return time.time() - self.path.stat().st_mtime > self.STALE_AFTER
        except OSError:
            return True

    def __exit__(self, *exc_info: object) -> None:
        if self._owned:
            try:
                self.path.unlink()
            except OSError:
                pass
            self._owned = False
