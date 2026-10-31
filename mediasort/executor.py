"""Исполнение плана: копирование/перенос/карантин с журналом операций."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import ops
from .journal import Journal
from .planner import Plan, PlanItem
from .util import human_size

ProgressFn = Callable[[int, int, PlanItem, str], None]


@dataclass
class ItemResult:
    item: PlanItem
    status: str  # ok | failed | skipped
    error: str = ""
    digest: str = ""


@dataclass
class Report:
    run_id: str
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    bytes_copied: int = 0
    duration: float = 0.0
    errors: list[tuple[str, str]] = field(default_factory=list)
    run_dir: Path | None = None

    def summary_text(self) -> str:
        return (
            f"готово: {self.ok} · ошибок: {self.failed} · пропущено: {self.skipped} · "
            f"{human_size(self.bytes_copied)} за {self.duration:.1f} с"
        )


class Executor:
    """Применяет план. Любая ошибка по файлу не останавливает остальные."""

    def __init__(
        self,
        plan: Plan,
        journal: Journal,
        *,
        progress: ProgressFn | None = None,
    ) -> None:
        self.plan = plan
        self.journal = journal
        self.progress = progress
        self.report = Report(run_id=plan.run_id, run_dir=journal.root)

    def run(self) -> Report:
        started = time.time()
        settings = self.plan.settings
        items = [i for i in self.plan.items if i.included]
        total = max(1, len(items))
        self.journal.write_meta(settings, self.plan.stats)
        self.journal.write_plan(self.plan)
        self.journal.write({"op": "run_start", "total": len(items), "mode": settings.mode})

        for index, item in enumerate(items, start=1):
            if self.progress is not None:
                self.progress(index, total, item, item.action_text)
            try:
                self._apply(item)
            except Exception as exc:  # ошибка одного файла не рушит прогон
                message = f"{exc.__class__.__name__}: {exc}"
                self.report.failed += 1
                self.report.errors.append((str(item.src), message))
                item.error = message
                self.journal.write({
                    "op": item.action, "seq": item.seq, "src": str(item.src),
                    "dst": str(item.dst) if item.dst else None, "status": "failed",
                    "error": message,
                })

        self.report.duration = time.time() - started
        summary = {
            "copied": self.report.ok,
            "failed": self.report.failed,
            "skipped": self.report.skipped,
            "bytes": self.report.bytes_copied,
            "errors": self.report.errors[:50],
        }
        status = "ok" if self.report.failed == 0 else "partial"
        self.journal.finish(status, summary)
        self.journal.write({"op": "run_finish", "status": status, **summary})
        return self.report

    # ------------------------------------------------------------------
    def _apply(self, item: PlanItem) -> None:
        if item.action == "skip":
            self.report.skipped += 1
            self.journal.write({
                "op": "skip", "seq": item.seq, "src": str(item.src),
                "reason": item.reason, "status": "ok",
            })
            return
        if item.dst is None:
            raise ValueError("не задана цель")
        if not item.src.exists():
            raise FileNotFoundError(f"источник исчез: {item.src}")

        verify = self.plan.settings.verify_hash
        if item.action == "copy":
            digest = ops.copy_file(item.src, item.dst, verify=verify)
        elif item.action in ("move", "quarantine"):
            digest = ops.move_file(item.src, item.dst, verify=verify)
        else:
            raise ValueError(f"неизвестное действие: {item.action}")

        self.report.ok += 1
        self.report.bytes_copied += item.size
        self.journal.write({
            "op": item.action, "seq": item.seq, "src": str(item.src),
            "dst": str(item.dst), "size": item.size, "status": "ok", "hash": digest,
            "kind": item.kind,
        })

        # Сайдкары: сначала медиа, потом компаньоны (они мелкие, ошибка не критична).
        for side_src, side_dst in item.sidecars:
            try:
                if item.action == "copy":
                    side_digest = ops.copy_file(side_src, side_dst, verify=verify)
                else:
                    side_digest = ops.move_file(side_src, side_dst, verify=verify)
                self.journal.write({
                    "op": item.action, "seq": item.seq, "src": str(side_src),
                    "dst": str(side_dst), "status": "ok", "hash": side_digest,
                    "kind": "sidecar",
                })
            except Exception as exc:
                self.report.errors.append((str(side_src), str(exc)))
                self.journal.write({
                    "op": item.action, "seq": item.seq, "src": str(side_src),
                    "dst": str(side_dst), "status": "failed", "error": str(exc),
                })
