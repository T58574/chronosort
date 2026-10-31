"""Безопасные файловые операции.

Принципы:
* никогда не перезаписываем существующий файл;
* копия сначала пишется во временный ``.part`` и проверяется;
* источник удаляется только после успешной проверки копии;
* всё пишется через ``\\\\?\\``-пути, чтобы не упираться в лимит 260 символов.
"""

from __future__ import annotations

import errno
import os
import shutil
import uuid
from pathlib import Path

from .hashing import full_hash
from .util import long_path, same_volume


class DestinationExists(OSError):
    """Цель уже существует — перезапись запрещена."""


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _temp_path(dst: Path) -> Path:
    return dst.with_name(f".{dst.name}.part-{uuid.uuid4().hex[:8]}")


def _copy_stream(src: Path, dst: Path) -> None:
    """Копирование с сохранением времени и проверкой размера."""
    ensure_parent(dst)
    with open(long_path(src), "rb") as source, open(long_path(dst), "wb") as target:
        shutil.copyfileobj(source, target, length=1024 * 1024)
        target.flush()
        os.fsync(target.fileno())
    shutil.copystat(long_path(src), long_path(dst))
    if os.path.getsize(long_path(src)) != os.path.getsize(long_path(dst)):
        raise OSError(f"размер копии не совпал: {dst}")


def copy_file(src: str | Path, dst: str | Path, *, verify: bool = True) -> str:
    """Скопировать файл безопасно. Возвращает хэш копии.

    Копия пишется во временное имя, проверяется и только затем получает
    финальное имя. Существующий файл никогда не перезаписывается.
    """
    source, target = Path(src), Path(dst)
    if target.exists():
        raise DestinationExists(f"цель уже существует: {target}")
    if source.is_dir():
        raise IsADirectoryError(f"источник — каталог: {source}")

    temp = _temp_path(target)
    try:
        _copy_stream(source, temp)
        digest = full_hash(temp)
        if verify:
            source_digest = full_hash(source)
            if source_digest != digest:
                raise OSError(f"хэш копии не совпал: {target}")
        if target.exists():
            raise DestinationExists(f"цель появилась во время копирования: {target}")
        os.rename(long_path(temp), long_path(target))
        return digest
    except BaseException:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise


def move_file(src: str | Path, dst: str | Path, *, verify: bool = True) -> str:
    """Перенести файл. В пределах тома — rename, иначе копия + проверка + удаление."""
    source, target = Path(src), Path(dst)
    if target.exists():
        raise DestinationExists(f"цель уже существует: {target}")

    if same_volume(source, target):
        ensure_parent(target)
        os.rename(long_path(source), long_path(target))
        return full_hash(target) if verify else ""

    digest = copy_file(source, target, verify=verify)
    # Источник удаляем только после того, как копия проверена.
    os.remove(long_path(source))
    return digest


def delete_verified(path: str | Path, expected_hash: str) -> None:
    """Удалить файл, только если его содержимое совпадает с ожидаемым.

    Используется при откате режима копирования: удаляем именно ту копию,
    которую создали мы, а не что-то случайно оказавшееся на её месте.
    """
    target = Path(path)
    if not target.exists():
        return
    actual = full_hash(target)
    if expected_hash and actual != expected_hash:
        raise OSError(f"файл изменился, удаление отменено: {target}")
    os.remove(long_path(target))


def is_cross_device_error(exc: OSError) -> bool:
    return exc.errno == errno.EXDEV
