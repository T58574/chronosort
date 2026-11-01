"""Индекс уже выполненных операций из журналов прошлых прогонов.

Зачем: повторный запуск по той же папке раньше не понимал, что часть файлов
уже перекодирована, и делал работу заново (а из-за запрета перезаписи ещё и
складывал результаты под именами ``_1``, ``_2``). Теперь планировщик сначала
смотрит сюда: если файл-источник уже успешно обработан в папку назначения и
результат на месте, файл просто пропускается.

Индекс строится из журналов (``journal.jsonl``) — отдельной базы нет, поэтому
он всегда согласован с историей прогонов и работает даже для старых запусков.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .config import state_roots
from .journal import read_records

#: Операции, после которых файл считается обработанным.
DONE_OPS = {"copy", "move", "transcode", "quarantine"}


def norm_path(path: str | Path) -> str:
    """Единый вид пути для сравнения: абсолютный, без учёта регистра."""
    return os.path.normcase(os.path.abspath(str(path)))


@dataclass(frozen=True, slots=True)
class Completed:
    """Успешно завершённая операция над одним исходным файлом."""

    src: str
    dst: str
    src_size: int
    out_size: int
    digest: str
    run_id: str
    ts: float


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _settings_of(run_dir: Path) -> dict:
    meta = _read_json(run_dir / "meta.json")
    settings = meta.get("settings")
    return settings if isinstance(settings, dict) else {}


def _match(settings: dict, source: str | Path | None, dest: str | Path | None) -> bool:
    if source is not None:
        raw = settings.get("source")
        if not raw or norm_path(raw) != norm_path(source):
            return False
    if dest is not None:
        raw = settings.get("dest")
        if not raw or norm_path(raw) != norm_path(dest):
            return False
    return True


def load_completed(
    source: str | Path | None = None,
    dest: str | Path | None = None,
    *,
    runs_root: str | Path | None = None,
    check_files: bool = True,
) -> dict[str, Completed]:
    """Собрать «источник → готовый результат» из всех подходящих прогонов.

    Учитываются только записи со статусом ``ok``. Если ``check_files``
    включён (по умолчанию), результат проверяется на диске: файл должен
    существовать и иметь записанный размер — иначе запись считается
    устаревшей и файл будет обработан заново.

    Ключ словаря — :func:`norm_path` исходного файла.
    """
    if runs_root is not None:
        bases = [Path(runs_root)]
    else:
        bases = [candidate / "runs" for candidate in state_roots()]

    found: dict[str, Completed] = {}
    seen: set[str] = set()
    for base in bases:
        if not base.exists():
            continue
        for run_dir in sorted(base.iterdir()):
            if not run_dir.is_dir() or run_dir.name in seen:
                continue
            seen.add(run_dir.name)
            settings = _settings_of(run_dir)
            if not settings or not _match(settings, source, dest):
                continue
            run_id = str(_read_json(run_dir / "meta.json").get("run_id") or run_dir.name)
            for record in read_records(run_dir):
                if record.get("status") != "ok":
                    continue
                if record.get("op") not in DONE_OPS:
                    continue
                src = record.get("src")
                dst = record.get("dst")
                if not src or not dst:
                    continue
                ts = float(record.get("ts") or 0.0)
                key = norm_path(src)
                previous = found.get(key)
                if previous is not None and previous.ts > ts:
                    continue
                src_size = int(
                    record.get("size_before") or record.get("src_size")
                    or record.get("size") or 0
                )
                found[key] = Completed(
                    src=str(src),
                    dst=str(dst),
                    src_size=src_size,
                    out_size=int(record.get("size") or 0),
                    digest=str(record.get("hash") or ""),
                    run_id=run_id,
                    ts=ts,
                )

    if check_files:
        for key, done in list(found.items()):
            try:
                stat = Path(done.dst).stat()
            except OSError:
                del found[key]
                continue
            if stat.st_size <= 0:
                del found[key]
                continue
            if done.out_size and stat.st_size != done.out_size:
                # Файл в назначении изменился после прогона — доверять нельзя.
                del found[key]
    return found


def is_reusable(done: Completed | None, src_size: int) -> bool:
    """Можно ли пропустить файл: запись есть и исходник не изменился."""
    if done is None:
        return False
    if done.src_size and src_size and done.src_size != src_size:
        return False
    return True
