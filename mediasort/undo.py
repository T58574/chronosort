"""Откат прогона по журналу."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import ops
from .journal import read_records
from .util import long_path

ProgressFn = Callable[[int, int, str], None]


@dataclass
class UndoResult:
    restored: int = 0   # возвращено на место (move/quarantine)
    removed: int = 0    # удалено копий (copy)
    failed: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)

    def summary_text(self) -> str:
        return (
            f"возвращено: {self.restored} · удалено копий: {self.removed} · "
            f"ошибок: {self.failed}"
        )


def undo_run(run_dir: str | Path, *, progress: ProgressFn | None = None) -> UndoResult:
    """Откатить прогон: копии удалить, переносы вернуть на исходное место."""
    directory = Path(run_dir)
    records = [
        record for record in read_records(directory)
        if record.get("status") == "ok"
        and record.get("op") in ("copy", "move", "quarantine", "transcode")
    ]
    records.reverse()

    result = UndoResult()
    total = max(1, len(records))
    undo_log = open(directory / "undo.jsonl", "a", encoding="utf-8")

    try:
        for index, record in enumerate(records, start=1):
            src = Path(record["src"])
            dst = Path(record["dst"])
            action = record["op"]
            digest = record.get("hash") or ""
            if progress is not None:
                progress(index, total, dst.name)
            try:
                if action in ("copy", "transcode"):
                    if not dst.exists():
                        undo_log.write(f"{dst}\tуже отсутствует\n")
                        continue
                    ops.delete_verified(dst, digest)
                    result.removed += 1
                    undo_log.write(f"{dst}\tудалён результат\n")
                else:
                    if not dst.exists():
                        raise FileNotFoundError(f"файл не найден: {dst}")
                    target = src
                    if src.exists():
                        target = _free_name(src)
                    ops.ensure_parent(target)
                    ops.move_file(dst, target, verify=False)
                    result.restored += 1
                    undo_log.write(f"{dst}\tвозвращён в {target}\n")
            except Exception as exc:
                result.failed += 1
                result.errors.append((str(dst), str(exc)))
                undo_log.write(f"{dst}\tОШИБКА: {exc}\n")
            undo_log.flush()
    finally:
        undo_log.close()

    marker = directory / "undo.json"
    marker.write_text(
        '{"finished": %s, "restored": %d, "removed": %d, "failed": %d}\n'
        % (time.time(), result.restored, result.removed, result.failed),
        encoding="utf-8",
    )
    return result


def _free_name(path: Path) -> Path:
    """Свободное имя рядом, если исходное занято."""
    stem, suffix = path.stem, path.suffix
    index = 1
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{stem}_restored_{index}{suffix}")
        index += 1
    return candidate


def can_undo(run_dir: str | Path) -> tuple[bool, str]:
    """Можно ли откатить прогон и что этому мешает."""
    directory = Path(run_dir)
    meta = directory / "meta.json"
    if not meta.exists():
        return False, "нет meta.json"
    result = directory / "result.json"
    if not result.exists():
        return False, "прогон не завершён — откат вручную по journal.jsonl"
    undo_marker = directory / "undo.json"
    if undo_marker.exists():
        return False, "уже откатывался"
    records = read_records(directory)
    if not any(
        r.get("status") == "ok"
        and r.get("op") in ("copy", "move", "quarantine", "transcode")
        for r in records
    ):
        return False, "нет операций для отката"
    return True, ""
