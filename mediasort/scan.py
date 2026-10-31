"""Обход дерева папок."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .classify import kind_of
from .util import is_hidden

#: Служебные каталоги, в которые лезть бессмысленно и опасно.
SKIP_DIR_NAMES = {
    "$recycle.bin",
    "system volume information",
    "node_modules",
    ".git",
    ".svn",
    ".hg",
    "__pycache__",
    "$windows.~bt",
    "$windows.~ws",
    "windows.old",
    "config.msi",
}


@dataclass(slots=True)
class FileEntry:
    path: Path
    size: int
    mtime: float
    ctime: float
    kind: str
    mtime_ns: int = 0

    @property
    def name(self) -> str:
        return self.path.name


def walk(
    root: str | Path,
    *,
    exclude_dirs: tuple[Path, ...] = (),
    follow_links: bool = False,
    include_hidden: bool = False,
    on_dir: Callable[[int], None] | None = None,
    on_file: Callable[[int], None] | None = None,
) -> Iterator[FileEntry]:
    """Рекурсивно обойти каталог и вернуть записи о файлах.

    Пропускает системные/скрытые каталоги, символические ссылки (если
    ``follow_links`` выключен) и указанные исключения.
    """
    root_path = Path(root)
    excluded = tuple(os.path.normcase(str(p)) for p in exclude_dirs)
    stack: list[Path] = [root_path]
    dir_count = 0
    file_count = 0

    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except (PermissionError, FileNotFoundError, OSError):
            continue

        dir_count += 1
        if on_dir is not None:
            on_dir(dir_count)

        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=follow_links):
                    name = entry.name.lower()
                    if name in SKIP_DIR_NAMES:
                        continue
                    if not include_hidden and is_hidden(entry):
                        continue
                    full = os.path.normcase(os.path.abspath(entry.path))
                    if any(full == ex or full.startswith(ex + os.sep) for ex in excluded):
                        continue
                    if entry.is_symlink() and not follow_links:
                        continue
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=follow_links):
                    if not include_hidden and is_hidden(entry):
                        continue
                    stat = entry.stat(follow_symlinks=follow_links)
                    file_count += 1
                    if on_file is not None:
                        on_file(file_count)
                    yield FileEntry(
                        path=Path(entry.path),
                        size=stat.st_size,
                        mtime=stat.st_mtime,
                        ctime=stat.st_ctime,
                        kind=kind_of(entry.path),
                        mtime_ns=stat.st_mtime_ns,
                    )
            except OSError:
                continue
