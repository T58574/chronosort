"""Хэширование содержимого: быстрый частичный хэш и полный blake2b."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable

from .util import long_path

CHUNK = 1024 * 1024
SAMPLE = 1024 * 1024


def _digest() -> "hashlib._Hash":
    return hashlib.blake2b(digest_size=16)


def partial_hash(path: str | Path, size: int | None = None) -> str:
    """Хэш первых и последних мегабайт + размера. Дёшево отсеивает разные файлы."""
    p = Path(path)
    if size is None:
        size = p.stat().st_size
    hasher = _digest()
    hasher.update(str(size).encode())
    with open(long_path(p), "rb") as handle:
        hasher.update(handle.read(SAMPLE))
        if size > SAMPLE * 2:
            handle.seek(-SAMPLE, 2)
            hasher.update(handle.read(SAMPLE))
    return hasher.hexdigest()


def full_hash(
    path: str | Path,
    *,
    chunk: int = CHUNK,
    progress: Callable[[int, int], None] | None = None,
) -> str:
    """Полный хэш файла потоком (не грузит файл в память)."""
    p = Path(path)
    total = p.stat().st_size
    hasher = _digest()
    done = 0
    with open(long_path(p), "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            hasher.update(block)
            done += len(block)
            if progress is not None:
                progress(done, total)
    return hasher.hexdigest()


def files_identical(a: str | Path, b: str | Path) -> bool:
    """Сравнить два файла по размеру и полному хэшу."""
    pa, pb = Path(a), Path(b)
    try:
        if pa.stat().st_size != pb.stat().st_size:
            return False
    except OSError:
        return False
    return full_hash(pa) == full_hash(pb)
