"""Исполнение плана: копирование/перенос/карантин с журналом операций."""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import ops
from .hashing import full_hash
from .journal import Journal
from .planner import Plan, PlanItem
from .util import human_size, long_path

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
    saved_bytes: int = 0
    duration: float = 0.0
    errors: list[tuple[str, str]] = field(default_factory=list)
    run_dir: Path | None = None

    def summary_text(self) -> str:
        text = (
            f"готово: {self.ok} · ошибок: {self.failed} · пропущено: {self.skipped} · "
            f"{human_size(self.bytes_copied)} за {self.duration:.1f} с"
        )
        if self.saved_bytes:
            text += f" · сэкономлено {human_size(self.saved_bytes)}"
        return text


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
        self._current: tuple[int, int] = (0, 0)
        self._last_percent = -1.0

    def run(self) -> Report:
        started = time.time()
        settings = self.plan.settings
        items = [i for i in self.plan.items if i.included]
        total = max(1, len(items))
        self.journal.write_meta(settings, self.plan.stats)
        self.journal.write_plan(self.plan)
        self.journal.write({"op": "run_start", "total": len(items), "mode": settings.mode})

        for index, item in enumerate(items, start=1):
            self._current = (index, total)
            self._last_percent = -1.0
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

        if item.transform:
            if item.action == "move":
                raise ValueError(
                    "перенос со сжатием запрещён: оригинал нельзя терять"
                )
            if item.transform == "video":
                self._transcode_video(item)
            elif item.transform == "photo":
                self._transcode_photo(item)
            else:
                raise ValueError(f"неизвестное преобразование: {item.transform}")
        else:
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
                "dst": str(item.dst), "size": item.size, "status": "ok",
                "hash": digest, "kind": item.kind,
            })

        self._copy_sidecars(item)

    # ------------------------------------------------------------------
    def _sub_progress(self, item: PlanItem, percent: float) -> None:
        """Прогресс внутри одного длинного файла (кодирование видео)."""
        if self.progress is None:
            return
        if percent - self._last_percent < 5:
            return
        self._last_percent = percent
        index, total = self._current
        self.progress(index, total, item, f"кодирование {percent:.0f}%")

    def _finish_transform(
        self, item: PlanItem, temp: Path, new_size: int, codec: str
    ) -> None:
        """Поставить готовый файл на место, записать в журнал, учесть экономию."""
        assert item.dst is not None
        if self.plan.settings.keep_if_bigger and new_size >= item.size:
            try:
                temp.unlink()
            except OSError:
                pass
            self.report.skipped += 1
            self.journal.write({
                "op": "transcode", "seq": item.seq, "src": str(item.src),
                "dst": str(item.dst), "status": "skipped",
                "reason": "сжатие не дало выигрыша", "size_before": item.size,
                "size": new_size, "codec": codec,
            })
            return

        if item.dst.exists():
            raise FileExistsError(f"цель уже существует: {item.dst}")
        ops.ensure_parent(item.dst)
        os.rename(long_path(temp), long_path(item.dst))

        digest = full_hash(item.dst)
        self.report.ok += 1
        self.report.bytes_copied += new_size
        self.report.saved_bytes += max(0, item.size - new_size)
        self.journal.write({
            "op": "transcode", "seq": item.seq, "src": str(item.src),
            "dst": str(item.dst), "status": "ok", "hash": digest,
            "size": new_size, "size_before": item.size,
            "codec": codec, "kind": item.kind,
        })

    def _transcode_video(self, item: PlanItem) -> None:
        from . import ffmpeg as ff

        assert item.dst is not None
        settings = self.plan.settings
        ops.ensure_parent(item.dst)
        duration = item.meta.duration if item.meta else 0.0
        temp = item.dst.with_name(f".{item.dst.stem}.part-{uuid.uuid4().hex[:8]}.mp4")
        try:
            result = ff.encode_video(
                item.src,
                temp,
                codec=settings.video_codec,
                crf=settings.video_crf,
                preset=settings.video_preset,
                max_height=settings.video_max_height,
                duration=duration,
                progress=lambda percent: self._sub_progress(item, percent),
            )
            self._finish_transform(item, temp, int(result["size"]), result["codec"])
        except BaseException:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass
            raise

    def _transcode_photo(self, item: PlanItem) -> None:
        from . import imageconvert

        assert item.dst is not None
        settings = self.plan.settings
        ops.ensure_parent(item.dst)
        temp = item.dst.with_name(
            f".{item.dst.stem}.part-{uuid.uuid4().hex[:8]}{item.dst.suffix}"
        )
        try:
            result = imageconvert.convert(
                item.src,
                temp,
                fmt=settings.photo_format,
                quality=settings.photo_quality,
                max_dimension=settings.photo_max_dimension,
            )
            self._finish_transform(
                item, temp, int(result["size"]), settings.photo_format
            )
        except BaseException:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass
            raise

    def _copy_sidecars(self, item: PlanItem) -> None:
        verify = self.plan.settings.verify_hash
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
