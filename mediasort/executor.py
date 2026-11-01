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


def _short_error(exc: BaseException, limit: int = 120) -> str:
    """Короткое описание ошибки для журнала и интерфейса."""
    text = f"{exc.__class__.__name__}: {exc}".replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"

#: Насколько усиливать сжатие на каждой дополнительной попытке.
#: Видео: CRF/QP выше на 4. Фото: качество ниже на 10.
VIDEO_CRF_STEP = 4
PHOTO_QUALITY_STEP = 10
VIDEO_CRF_MAX = 51
PHOTO_QUALITY_MIN = 25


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
    #: Скопировано без сжатия: ни одна попытка не дала выигрыша.
    uncompressed: int = 0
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
        if self.uncompressed:
            text += f" · без сжатия: {self.uncompressed}"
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
        self._percents: dict[tuple[int, int], float] = {}
        #: Занятые имена: цели плана и копии оригиналов (для уникальных имён).
        self._claimed: set[str] = set()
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
        #: Цели плана считаем занятыми, чтобы копия оригинала не легла на чужое имя.
        self._claimed = {str(i.dst).casefold() for i in items if i.dst}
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
            "uncompressed": self.report.uncompressed,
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
        try:
            if self.progress is not None:
                self.progress(index, self._total, item, item.action_text)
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
            try:
                if item.transform == "video":
                    self._transcode_video(item)
                elif item.transform == "photo":
                    self._transcode_photo(item)
                else:
                    raise ValueError(f"неизвестное преобразование: {item.transform}")
            except Exception as exc:
                # Сжатие не удалось (битый файл, нет видеопотока, зависший
                # ffmpeg). Файл нельзя терять: копируем оригинал как есть.
                if self._stop.is_set() or not self.plan.settings.fallback_copy_on_error:
                    raise
                self._note_fallback(item, exc)
                self._copy_original(
                    item, [],
                    reason=f"сжатие не удалось ({_short_error(exc)}) — скопирован оригинал",
                    error=str(exc),
                )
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
    def _sub_progress(
        self, item: PlanItem, percent: float, attempt: int = 1, total: int = 1
    ) -> None:
        """Прогресс внутри одного длинного файла (кодирование видео)."""
        if self.progress is None:
            return
        key = (item.seq, attempt)
        last = self._percents.get(key, -1.0)
        if percent - last < 5:
            return
        self._percents[key] = percent
        with self._lock:
            index = self._done + 1
        suffix = f" · попытка {attempt}/{total}" if total > 1 else ""
        self.progress(index, self._total, item, f"кодирование {percent:.0f}%{suffix}")

    # --- подбор силы сжатия ------------------------------------------
    def _ladder(
        self, base: int, step: int, *, stronger: bool, floor: int, ceil: int
    ) -> list[int]:
        """Параметры попыток: базовая настройка и до N более сильных.

        ``stronger`` — усиление вверх (CRF/QP видео) или вниз (качество фото).
        """
        base = max(floor, min(ceil, int(base)))
        values = [base]
        for index in range(1, self.plan.settings.retry_steps + 1):
            value = base + step * index if stronger else base - step * index
            value = max(floor, min(ceil, value))
            if value != values[-1]:
                values.append(value)
        return values

    def _video_attempts(self) -> list[int]:
        return self._ladder(
            self.plan.settings.video_crf, VIDEO_CRF_STEP,
            stronger=True, floor=0, ceil=VIDEO_CRF_MAX,
        )

    def _photo_attempts(self) -> list[int]:
        return self._ladder(
            self.plan.settings.photo_quality, PHOTO_QUALITY_STEP,
            stronger=False, floor=PHOTO_QUALITY_MIN, ceil=100,
        )

    def _is_gain(self, item: PlanItem, new_size: int) -> bool:
        """Стоит ли брать этот результат: меньше оригинала (или проверка выключена)."""
        if not self.plan.settings.keep_if_bigger:
            return True
        return new_size < item.size

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def _note_loss(
        self, item: PlanItem, param: str, value: int, new_size: int,
        attempt: int, total: int,
    ) -> None:
        """Записать в журнал попытку, которая не дала выигрыша."""
        self.journal.write({
            "op": "transcode", "seq": item.seq, "src": str(item.src),
            "status": "retry", "param": param, "value": value,
            "attempt": attempt, "attempts": total,
            "size_before": item.size, "size": new_size,
            "reason": "сжатие не дало выигрыша — пробую сильнее",
        })
        if self.progress is not None:
            with self._lock:
                index = self._done + 1
            label = "CRF" if item.transform == "video" else "качество"
            self.progress(
                index, self._total, item,
                f"подбор {attempt}/{total}: {label} {value} не выиграл",
            )

    def _place_transform(
        self, item: PlanItem, temp: Path, new_size: int, codec: str,
        extra: dict | None = None,
    ) -> None:
        """Поставить готовый файл на место, записать в журнал, учесть экономию."""
        assert item.dst is not None
        extra = extra or {}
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

    # --- копия оригинала, если сжатие не выиграло ---------------------
    def _free_destination(self, item: PlanItem) -> Path:
        """Свободное имя с расширением источника.

        JPEG не должен лежать под именем `.avif`, а webm — под именем `.mp4`:
        иначе файл просто не откроется. Имя не должно совпасть и с целями
        других файлов плана, которые ещё не записаны.
        """
        assert item.dst is not None
        planned = item.dst
        suffix = item.src.suffix
        candidate = (
            planned
            if planned.suffix.casefold() == suffix.casefold()
            else planned.with_suffix(suffix)
        )

        def taken(path: Path) -> bool:
            if path.exists():
                return True
            key = str(path).casefold()
            return key != str(planned).casefold() and key in self._claimed

        with self._lock:
            chosen = candidate
            if taken(chosen):
                number = 1
                while True:
                    alternative = candidate.with_name(
                        f"{candidate.stem}_{number}{candidate.suffix}"
                    )
                    if not taken(alternative):
                        chosen = alternative
                        break
                    number += 1
            self._claimed.add(str(chosen).casefold())
        return chosen

    def _copy_original(
        self, item: PlanItem, losses: list[dict], *,
        reason: str = "", error: str = "",
    ) -> None:
        """Ни одна попытка не дала выигрыша — копируем оригинал как есть."""
        assert item.dst is not None
        destination = self._free_destination(item)
        digest = ops.copy_file(
            item.src, destination, verify=self.plan.settings.verify_hash
        )
        item.dst = destination
        with self._lock:
            self.report.ok += 1
            self.report.uncompressed += 1
            self.report.bytes_copied += item.size
        record = {
            "op": "copy", "seq": item.seq, "src": str(item.src),
            "dst": str(destination), "size": item.size, "status": "ok",
            "hash": digest, "kind": item.kind,
            "reason": reason or "сжатие не дало выигрыша — скопирован оригинал",
            "attempts": losses,
        }
        if error:
            record["error"] = error
        self.journal.write(record)
        if self.progress is not None:
            with self._lock:
                index = self._done + 1
            self.progress(index, self._total, item, "копирую оригинал без сжатия")

    def _note_fallback(self, item: PlanItem, exc: BaseException) -> None:
        """Записать в журнал, что сжатие сорвалось и будет копия оригинала."""
        self.journal.write({
            "op": "transcode", "seq": item.seq, "src": str(item.src),
            "status": "error",
            "reason": "сжатие не удалось — копирую оригинал",
            "error": _short_error(exc, 600),
        })
        if self.progress is not None:
            with self._lock:
                index = self._done + 1
            self.progress(
                index, self._total, item, "сжатие не удалось — копирую оригинал"
            )

    # --- перекодирование ---------------------------------------------
    def _transcode_video(self, item: PlanItem) -> None:
        from . import ffmpeg as ff

        assert item.dst is not None
        settings = self.plan.settings
        ops.ensure_parent(item.dst)
        duration = item.meta.duration if item.meta else 0.0
        attempts = self._video_attempts()
        losses: list[dict] = []

        for number, crf in enumerate(attempts, start=1):
            temp = item.dst.with_name(
                f".{item.dst.stem}.part-{uuid.uuid4().hex[:8]}.mp4"
            )
            try:
                result = ff.encode_video(
                    item.src,
                    temp,
                    codec=settings.video_codec,
                    crf=crf,
                    preset=settings.video_preset,
                    max_height=settings.video_max_height,
                    duration=duration,
                    progress=lambda percent, n=number, total=len(attempts): (
                        self._sub_progress(item, percent, n, total)
                    ),
                    cancel=lambda: self._stop.is_set(),
                    stall_seconds=settings.transcode_stall_seconds,
                )
            except BaseException:
                self._discard(temp)
                raise

            new_size = int(result["size"])
            if self._is_gain(item, new_size):
                self._place_transform(
                    item, temp, new_size, result["codec"],
                    extra={
                        "audio_dropped": bool(result.get("audio_dropped")),
                        "crf": crf,
                        "attempts": number,
                    },
                )
                return
            self._discard(temp)
            losses.append({"crf": crf, "size": new_size})
            self._note_loss(item, "crf", crf, new_size, number, len(attempts))

        self._copy_original(item, losses)

    def _transcode_photo(self, item: PlanItem) -> None:
        from . import imageconvert

        assert item.dst is not None
        settings = self.plan.settings
        ops.ensure_parent(item.dst)
        attempts = self._photo_attempts()
        losses: list[dict] = []

        for number, quality in enumerate(attempts, start=1):
            temp = item.dst.with_name(
                f".{item.dst.stem}.part-{uuid.uuid4().hex[:8]}{item.dst.suffix}"
            )
            try:
                result = imageconvert.convert(
                    item.src,
                    temp,
                    fmt=settings.photo_format,
                    quality=quality,
                    max_dimension=settings.photo_max_dimension,
                )
            except BaseException:
                self._discard(temp)
                raise

            new_size = int(result["size"])
            if self._is_gain(item, new_size):
                self._place_transform(
                    item, temp, new_size, settings.photo_format,
                    extra={"quality": quality, "attempts": number},
                )
                return
            self._discard(temp)
            losses.append({"quality": quality, "size": new_size})
            self._note_loss(item, "quality", quality, new_size, number, len(attempts))

        self._copy_original(item, losses)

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
