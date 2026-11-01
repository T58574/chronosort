"""Журнал операций: append-only JSONL, по которому работает откат."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings, state_root


@dataclass
class RunInfo:
    run_id: str
    path: Path
    started: float
    mode: str
    source: str
    dest: str
    status: str
    operations: int
    copied: int
    failed: int


class Journal:
    """Один прогон = один каталог в state/runs/<run_id>/."""

    def __init__(self, run_id: str, root: Path | None = None) -> None:
        self.run_id = run_id
        self.root = (root or state_root() / "runs") / run_id
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "journal.jsonl"
        self._handle = None
        self._count = 0
        self._lock = threading.Lock()

    def open(self) -> "Journal":
        self._handle = open(self.path, "a", encoding="utf-8")
        return self

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            finally:
                self._handle = None

    def __enter__(self) -> "Journal":
        return self.open()

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    def write(self, record: dict[str, Any]) -> None:
        """Дописать запись и сбросить на диск (переживает падение).

        Потокобезопасно: параллельная очередь кодирования пишет из
        нескольких потоков сразу.
        """
        record = {"ts": time.time(), **record}
        with self._lock:
            if self._handle is None:
                self.open()
            assert self._handle is not None
            self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._count += 1

    def write_meta(self, settings: Settings, stats: dict[str, Any]) -> None:
        payload = {
            "run_id": self.run_id,
            "started": time.time(),
            "mode": settings.mode,
            "settings": settings.to_dict(),
            "stats": stats,
        }
        (self.root / "meta.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def write_plan(self, plan) -> None:
        with open(self.root / "plan.jsonl", "w", encoding="utf-8") as handle:
            for item in plan.items:
                handle.write(json.dumps(item.to_dict(), ensure_ascii=False) + "\n")

    def finish(self, status: str, summary: dict[str, Any]) -> None:
        payload = {
            "finished": time.time(),
            "status": status,
            "summary": summary,
            "operations": self._count,
        }
        (self.root / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ------------------------------------------------------------------
    @property
    def operation_count(self) -> int:
        return self._count


def read_records(run_dir: str | Path) -> list[dict[str, Any]]:
    """Прочитать журнал прогона."""
    path = Path(run_dir) / "journal.jsonl"
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    return records


def _run_bases(root: Path | None) -> list[Path]:
    """Каталоги с прогонами: явный или все места состояния (для чтения)."""
    if root is not None:
        return [Path(root)]
    from .config import state_roots

    return [candidate / "runs" for candidate in state_roots()]


def list_runs(root: Path | None = None) -> list[RunInfo]:
    """Список прогонов, новые сверху.

    Без явного ``root`` журналы ищутся во всех местах состояния: рабочий
    каталог может быть резервным, а настоящая история лежит в исходном.
    """
    runs: list[RunInfo] = []
    seen: set[str] = set()
    for base in _run_bases(root):
        if not base.exists():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name in seen:
                continue
            meta_path = child / "meta.json"
            result_path = child / "result.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            result: dict[str, Any] = {}
            if result_path.exists():
                try:
                    result = json.loads(result_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    result = {}
            summary = result.get("summary") or {}
            seen.add(child.name)
            runs.append(
                RunInfo(
                    run_id=child.name,
                    path=child,
                    started=float(meta.get("started") or 0),
                    mode=str(meta.get("mode") or "?"),
                    source=str((meta.get("settings") or {}).get("source") or ""),
                    dest=str((meta.get("settings") or {}).get("dest") or ""),
                    status=str(result.get("status") or "не завершён"),
                    operations=int(result.get("operations") or 0),
                    copied=int(summary.get("copied") or 0),
                    failed=int(summary.get("failed") or 0),
                )
            )
    runs.sort(key=lambda r: r.started, reverse=True)
    return runs
