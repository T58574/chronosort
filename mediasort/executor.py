"""Исполнение плана: копирование/перенос/карантин с журналом операций."""

from __future__ import annotations

import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import ffmpeg as ffmpeg_tools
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
        workers: int | None = None,
    ) -> None:
        self.plan = plan
        self.journal = journal
        self.progress = progress
        self.workers = self._resolve_workers(workers)
        self.report = Report(run_id=plan.run_id, run_dir=journal.root)
        self._lock = threading.Lock()
        self._done = 0
        self._total = 1
        self._percents: dict[int, float] = {}
        self._stop = threading.Event()

    def stop(self) -> None:
        """Остановить прогон: пометить отмену и погасить все ffmpeg."""
        self._stop.set()
        try:
            ffmpeg_tools.terminate_all()
        except Exception:
            pass

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def _resolve_workers(self, requested: int | None) -> int:
        """Параллельность: явная настройка → авто (GPU 3, CPU 1)."""
        if requested is not None:
            return max(1, int(requested))
        settings = self.plan.settings
        if settings.video_workers:
            return max(1, settings.video_workers)
        has_transforms = any(
            item.transform for item in self.plan.items if item.included
        )
        if not has_transforms:
            return 1
        return ffmpeg_tools.default_workers(settings.video_codec)

    def run(self) -> Report:
        started = time.time()
        settings = self.plan.settings
        items = [i for i in self.plan.items if i.included]
        self._total = max(1, len(items))
        self.journal.write_meta(settings, self.plan.stats)
        self.journal.write_plan(self.plan)
        self.journal.write({
            "op": "run_start", "total": len(items), "mode": settings.mode,
            "workers": self.workers,
        })

        if self.workers <= 1:
            for item in items:
                self._process(item)
        else:
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                futures = [pool.submit(self._process, item) for item in items]
                for future in as_completed(futures):
                    future.result()

        self.report.duration = time.time() - started
        summary = {
            "copied": self.report.ok,
            "failed": self.report.failed,
            "skipped": self.report.skipped,
            "bytes": self.report.bytes_copied,
            "saved": self.report.saved_bytes,
            "errors": self.report.errors[:50],
            "workers": self.workers,
        }
        status = "ok" if self.report.failed == 0 else "partial"
        if self._stop.is_set():
            status = "cancelled"
        self.journal.finish(status, summary)
        self.journal.write({"op": "run_finish", "status": status, **summary})
        return self.report

    # ------------------------------------------------------------------
    def _process(self, item: PlanItem) -> None:
        if self._stop.is_set():
            with self._lock:
                self.report.skipped += 1
            self.journal.write({
                "op": item.action, "seq": item.seq, "src": str(item.src),
                "status": "cancelled", "reason": "остановлено пользователем",
            })
            with self._lock:
                self._done += 1
            return

        with self._lock:
            index = self._done + 1
        self._percents.pop(item.seq, None)
        if self.progress is not None:
            self.progress(index, self._total, item, item.action_text)
        try:
            self._apply(item)
        except Exception as exc:  # ошибка одного файла не рушит прогон
            self._record_failure(item, exc)
        finally:
            with self._lock:
                self._done += 1

    def _record_failure(self, item: PlanItem, exc: Exception) -> None:
        message = f"{exc.__class__.__name__}: {exc}"
        if self._stop.is_set():
            # Процесс убили по команде остановки — это не ошибка.
            with self._lock:
                self.report.skipped += 1
            self.journal.write({
                "op": item.action, "seq": item.seq, "src": str(item.src),
                "status": "cancelled", "error": message,
            })
            return
        with self._lock:
            self.report.failed += 1
            self.report.errors.append((str(item.src), message))
        item.error = message
        self.journal.write({
            "op": item.action, "seq": item.seq, "src": str(item.src),
            "dst": str(item.dst) if item.dst else None, "status": "failed",
            "error": message,
        })

    # ------------------------------------------------------------------
    def _apply(self, item: PlanItem) -> None:
        if item.action == "skip":
            with self._lock:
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

            with self._lock:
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
        last = self._percents.get(item.seq, -1.0)
        if percent - last < 5:
            return
        self._percents[item.seq] = percent
        with self._lock:
            index = self._done + 1
        self.progress(index, self._total, item, f"кодирование {percent:.0f}%")

    def _finish_transform(
        self, item: PlanItem, temp: Path, new_size: int, codec: str,
        extra: dict | None = None,
    ) -> None:
        """Поставить готовый файл на место, записать в журнал, учесть экономию."""
        assert item.dst is not None
        extra = extra or {}
        if self.plan.settings.keep_if_bigger and new_size >= item.size:
            try:
                temp.unlink()
            except OSError:
                pass
            with self._lock:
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
        with self._lock:
            self.report.ok += 1
            self.report.bytes_copied += new_size
            self.report.saved_bytes += max(0, item.size - new_size)
        self.journal.write({
            "op": "transcode", "seq": item.seq, "src": str(item.src),
            "dst": str(item.dst), "status": "ok", "hash": digest,
            "size": new_size, "size_before": item.size,
            "codec": codec, "kind": item.kind, **extra,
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
            self._finish_transform(
                item, temp, int(result["size"]), result["codec"],
                extra={"audio_dropped": bool(result.get("audio_dropped"))},
            )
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
                with self._lock:
                    self.report.errors.append((str(side_src), str(exc)))
                self.journal.write({
                    "op": item.action, "seq": item.seq, "src": str(side_src),
                    "dst": str(side_dst), "status": "failed", "error": str(exc),
                })
