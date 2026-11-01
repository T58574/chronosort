"""Планировщик: решает, что с каждым файлом делать и куда его положить.

План — это чистые данные: источник, цель, действие, причина. Никаких
изменений на диске на этом этапе не происходит.
"""

from __future__ import annotations

import csv
import os
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import naming
from .classify import is_screenshot
from .config import DEFAULT_COMPRESS_SUBDIR, Settings
from .db import Cache
from .hashing import full_hash, partial_hash
from .manifest import Completed, is_reusable, norm_path
from .meta import MediaMeta, read_meta
from .meta.sidecars import read_sidecar_date
from .scan import FileEntry
from .util import human_size

#: progress(фаза, сделано, всего, сообщение)
ProgressFn = Callable[[str, int, int, str], None]

SIDE_SUFFIXES = (".json", ".xmp", ".aae", ".thm")


@dataclass
class PlanItem:
    """Одна операция плана."""

    seq: int
    src: Path
    dst: Path | None
    action: str  # copy | move | quarantine | skip
    reason: str
    kind: str
    size: int
    date: datetime | None
    date_source: str
    included: bool = True
    warnings: list[str] = field(default_factory=list)
    meta: MediaMeta | None = None
    sidecars: list[tuple[Path, Path]] = field(default_factory=list)
    error: str = ""
    #: "" | "video" | "photo" — файл нужно перекодировать при сохранении.
    transform: str = ""
    transform_label: str = ""

    @property
    def name(self) -> str:
        return self.src.name

    @property
    def date_text(self) -> str:
        if self.date is None:
            return "—"
        if "только дата" in self.date_source:
            return self.date.strftime("%Y-%m-%d")
        return self.date.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def target_text(self) -> str:
        return str(self.dst) if self.dst else "—"

    @property
    def action_text(self) -> str:
        base = {
            "copy": "копировать",
            "move": "перенести",
            "quarantine": "в карантин",
            "skip": "пропуск",
        }.get(self.action, self.action)
        if self.transform and self.action in ("copy", "move"):
            return f"{base} + {self.transform_label}"
        return base

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "src": str(self.src),
            "dst": str(self.dst) if self.dst else None,
            "action": self.action,
            "reason": self.reason,
            "kind": self.kind,
            "size": self.size,
            "date": self.date.isoformat() if self.date else None,
            "date_source": self.date_source,
            "included": self.included,
            "warnings": list(self.warnings),
            "sidecars": [{"src": str(s), "dst": str(d)} for s, d in self.sidecars],
            "error": self.error,
            "transform": self.transform,
            "transform_label": self.transform_label,
        }


@dataclass
class Plan:
    run_id: str
    settings: Settings
    items: list[PlanItem]
    stats: dict[str, Any]
    created: float = field(default_factory=time.time)

    def included(self) -> list[PlanItem]:
        return [i for i in self.items if i.included and i.action != "skip"]

    def totals(self) -> dict[str, int]:
        counts = {"copy": 0, "move": 0, "quarantine": 0, "skip": 0}
        size = 0
        for item in self.items:
            if not item.included:
                continue
            counts[item.action] = counts.get(item.action, 0) + 1
            if item.action in ("copy", "move", "quarantine"):
                size += item.size
        counts["bytes"] = size
        return counts

    def summary_line(self) -> str:
        totals = self.totals()
        parts = [
            f"всего {len(self.items)}",
            f"копий {totals['copy']}",
            f"переносов {totals['move']}",
            f"дублей {totals['quarantine']}",
            f"пропусков {totals['skip']}",
        ]
        transcodes = sum(1 for item in self.items if item.transform and item.included)
        if transcodes:
            parts.append(f"сжатие {transcodes}")
        already = int(self.stats.get("already_done") or 0)
        if already:
            parts.append(f"уже было {already}")
        parts.append(human_size(totals["bytes"]))
        return " · ".join(parts)


# ----------------------------------------------------------------------
def _claim(path: Path, used: set[str]) -> Path:
    """Подобрать свободное имя: не занято в плане и не существует на диске."""

    def taken(candidate: Path) -> bool:
        return str(candidate).casefold() in used or candidate.exists()

    if not taken(path):
        used.add(str(path).casefold())
        return path
    stem, suffix = path.stem, path.suffix
    index = 1
    while True:
        candidate = path.with_name(f"{stem}_{index}{suffix}")
        if not taken(candidate):
            used.add(str(candidate).casefold())
            return candidate
        index += 1


def _same_file(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(
        os.path.abspath(str(b))
    )


def _load_metas(
    media: list[FileEntry],
    cache: Cache | None,
    progress: ProgressFn | None,
    workers: int,
) -> dict[Path, MediaMeta]:
    results: dict[Path, MediaMeta] = {}
    total = max(1, len(media))
    done = 0

    def work(entry: FileEntry) -> tuple[FileEntry, MediaMeta]:
        meta: MediaMeta | None = None
        if cache is not None:
            try:
                meta = cache.get_meta(entry.path, entry.size, entry.mtime_ns)
            except Exception:
                meta = None
        if meta is None:
            try:
                meta = read_meta(entry.path, entry.kind)
            except Exception as exc:  # на всякий случай: планировщик не падает
                meta = MediaMeta(warnings=[f"ошибка метаданных: {exc}"])
            try:
                sidecar = read_sidecar_date(entry.path)
            except Exception:
                sidecar = None
            if meta.date is None and sidecar is not None:
                meta.date, meta.date_source = sidecar
            if cache is not None:
                try:
                    cache.put_meta(entry.path, entry.size, entry.mtime_ns, entry.kind, meta)
                except Exception:
                    pass
        return entry, meta

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, entry) for entry in media]
        for future in as_completed(futures):
            try:
                entry, meta = future.result()
            except Exception:
                continue
            results[entry.path] = meta
            done += 1
            if progress is not None and (done % 20 == 0 or done == total):
                progress("meta", done, total, entry.path.name)
    return results


def _hash_pair(entry: FileEntry, cache: Cache | None, want_full: bool) -> tuple[str, str | None]:
    partial = full = None
    if cache is not None:
        try:
            cached = cache.get_hashes(entry.path, entry.size, entry.mtime_ns)
        except Exception:
            cached = None
        if cached:
            partial, full = cached
    if not partial:
        partial = partial_hash(entry.path, entry.size)
    if want_full and not full:
        full = full_hash(entry.path)
    if cache is not None:
        try:
            cache.put_hashes(entry.path, entry.size, entry.mtime_ns, partial, full)
        except Exception:
            pass
    return partial, full or ""


def _pick_keeper(group: list[FileEntry], metas: dict[Path, MediaMeta]) -> FileEntry:
    """Оставить самый «ценный» экземпляр: больше пикселей, больше размер, раньше дата."""

    def key(entry: FileEntry) -> tuple:
        meta = metas.get(entry.path)
        pixels = meta.pixels if meta else 0
        has_date = 1 if meta and meta.date else 0
        timestamp = meta.date.timestamp() if meta and meta.date else 0
        return (-pixels, -has_date, -entry.size, timestamp, str(entry.path))

    return sorted(group, key=key)[0]


def _find_duplicates(
    media: list[FileEntry],
    metas: dict[Path, MediaMeta],
    cache: Cache | None,
    progress: ProgressFn | None,
    workers: int,
) -> dict[Path, Path]:
    """Вернуть отображение «дубликат → оригинал, который оставляем»."""
    by_size: dict[int, list[FileEntry]] = defaultdict(list)
    for entry in media:
        by_size[entry.size].append(entry)
    candidates = [group for group in by_size.values() if len(group) > 1]
    if not candidates:
        return {}

    flat = [entry for group in candidates for entry in group]
    partials: dict[Path, str] = {}
    total = max(1, len(flat))
    done = 0

    def work_partial(entry: FileEntry) -> tuple[Path, str]:
        return entry.path, _hash_pair(entry, cache, want_full=False)[0]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for future in as_completed([pool.submit(work_partial, e) for e in flat]):
            try:
                path, digest = future.result()
            except Exception:
                continue
            partials[path] = digest
            done += 1
            if progress is not None and done % 50 == 0:
                progress("dup", done, total, f"быстрый хэш: {path.name}")

    by_signature: dict[tuple[int, str], list[FileEntry]] = defaultdict(list)
    for entry in flat:
        signature = (entry.size, partials.get(entry.path, ""))
        by_signature[signature].append(entry)

    suspects = [group for group in by_signature.values() if len(group) > 1]
    if not suspects:
        return {}

    suspect_flat = [entry for group in suspects for entry in group]
    full_hashes: dict[Path, str] = {}
    done = 0
    total = max(1, len(suspect_flat))

    def work_full(entry: FileEntry) -> tuple[Path, str]:
        return entry.path, _hash_pair(entry, cache, want_full=True)[1]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for future in as_completed([pool.submit(work_full, e) for e in suspect_flat]):
            try:
                path, digest = future.result()
            except Exception:
                continue
            full_hashes[path] = digest
            done += 1
            if progress is not None:
                progress("dup", done, total, f"полный хэш: {path.name}")

    duplicates: dict[Path, Path] = {}
    by_full: dict[str, list[FileEntry]] = defaultdict(list)
    for entry in suspect_flat:
        digest = full_hashes.get(entry.path)
        if digest:
            by_full[digest].append(entry)

    for group in by_full.values():
        if len(group) < 2:
            continue
        keeper = _pick_keeper(group, metas)
        for entry in group:
            if entry.path != keeper.path:
                duplicates[entry.path] = keeper.path
    return duplicates


# ----------------------------------------------------------------------
def _completed_for(
    entry: FileEntry, completed: dict[str, Completed] | None
) -> Completed | None:
    """Есть ли уже готовый результат этого файла в папке назначения."""
    if not completed:
        return None
    done = completed.get(norm_path(entry.path))
    if not is_reusable(done, entry.size):
        return None
    assert done is not None
    try:
        if Path(done.dst).stat().st_size <= 0:
            return None
    except OSError:
        return None
    return done


def build_plan(
    entries: list[FileEntry],
    settings: Settings,
    *,
    cache: Cache | None = None,
    progress: ProgressFn | None = None,
    workers: int = 8,
    completed: dict[str, Completed] | None = None,
) -> Plan:
    """Построить план сортировки. Ничего не меняет на диске.

    ``completed`` — индекс уже выполненных операций (см. :mod:`manifest`).
    Если он передан, файлы, которые уже лежат в папке назначения, получают
    действие «пропуск» и не перекодируются повторно.
    """
    media = [e for e in entries if e.kind in ("photo", "video")]
    sidecars = [e for e in entries if e.kind == "sidecar"]
    junk = [e for e in entries if e.kind == "junk"]
    other = [e for e in entries if e.kind == "other"]

    if progress is not None:
        progress("meta", 0, max(1, len(media)), "читаем метаданные…")
    metas = _load_metas(media, cache, progress, workers)

    # Дата: EXIF/видео/имя/сайдкар → mtime как последний шанс.
    for entry in media:
        meta = metas.setdefault(entry.path, MediaMeta())
        if meta.date is None and settings.fallback_mtime:
            meta.date = datetime.fromtimestamp(entry.mtime)
            meta.date_source = "файл:mtime"

    if settings.preset == "compress":
        if progress is not None:
            progress("plan", 0, max(1, len(media)), "считаем пути…")
        compress_dest = settings.dest or (settings.source / DEFAULT_COMPRESS_SUBDIR)
        return _build_compress_plan(
            media, metas, settings, compress_dest,
            other=len(other), junk=len(junk), completed=completed,
        )

    duplicates: dict[Path, Path] = {}
    if settings.dedupe:
        if progress is not None:
            progress("dup", 0, max(1, len(media)), "ищем дубликаты…")
        duplicates = _find_duplicates(media, metas, cache, progress, workers)

    if progress is not None:
        progress("plan", 0, max(1, len(media)), "считаем пути…")

    dest = settings.dest or (settings.source / "_Sorted")
    used: set[str] = set()
    items: list[PlanItem] = []
    seq = 0

    ordered = sorted(
        media,
        key=lambda e: (
            metas[e.path].date or datetime.min,
            str(e.path).casefold(),
        ),
    )

    for entry in ordered:
        seq += 1
        meta = metas[entry.path]
        group = entry.kind

        done = _completed_for(entry, completed)
        if done is not None:
            items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=Path(done.dst), action="skip",
                    reason=f"уже обработано в прогоне {done.run_id}",
                    kind=group, size=entry.size, date=meta.date,
                    date_source=meta.date_source, meta=meta,
                )
            )
            continue

        shot = group == "photo" and is_screenshot(entry.path)
        warnings: list[str] = []
        if meta.date is None:
            warnings.append("дата неизвестна")
        transform, transform_label = _decide_transform(entry, meta, settings)
        if (
            group == "video"
            and settings.compress_video
            and not transform
            and meta.duration <= 0
        ):
            warnings.append("видео не читается — сжатие пропущено")
        if (
            group == "video"
            and settings.compress_video
            and meta.extra.get("has_video") is False
        ):
            warnings.append("только звук — сжатие невозможно, копирую как есть")

        if entry.path in duplicates:
            keeper = duplicates[entry.path]
            when = meta.date.strftime("%Y-%m-%d") if meta.date else "без-даты"
            quarantine_path = dest / settings.quarantine_dir / when / entry.path.name
            if settings.mode == "copy":
                # Копирование обещает «оригиналы не трогаем» — дубль просто пропускаем.
                items.append(
                    PlanItem(
                        seq=seq, src=entry.path, dst=quarantine_path, action="skip",
                        reason=f"дубль: {keeper.name} (оригинал не трогаем)",
                        kind=group, size=entry.size, date=meta.date,
                        date_source=meta.date_source, meta=meta, warnings=warnings,
                    )
                )
                continue
            target = _claim(quarantine_path, used)
            items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=target, action="quarantine",
                    reason=f"дубль: {keeper.name}", kind=group, size=entry.size,
                    date=meta.date, date_source=meta.date_source, meta=meta,
                    warnings=warnings,
                )
            )
            continue

        if meta.date is None:
            relative = Path("Unsorted") / naming.sanitize_component(entry.path.name)
        else:
            ext = entry.path.suffix
            if transform == "video":
                ext = ".mp4"
            elif transform == "photo":
                from . import imageconvert

                ext = imageconvert.target_suffix(settings.photo_format)
            ctx = naming.context_for(
                dt=meta.date, meta=meta, stem=entry.path.stem,
                ext=ext, kind=group,
                group="Videos" if group == "video" else "Photos",
                index=seq,
            )
            tree = settings.tree_for(group, screenshot=shot)
            filename = settings.filename if settings.rename else "{original}{ext}"
            if (
                settings.rename
                and settings.avoid_double_date
                and _name_has_date(entry.path.stem, meta.date)
            ):
                filename = "{original}{ext}"
            relative = naming.render_relative_path(tree, filename, ctx)
        raw_target = dest / relative

        action = settings.mode
        reason = _reason_text(meta, shot)

        if _same_file(entry.path, raw_target):
            used.add(str(raw_target).casefold())
            items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=raw_target, action="skip",
                    reason="уже на месте", kind=group, size=entry.size,
                    date=meta.date, date_source=meta.date_source, meta=meta,
                    warnings=warnings,
                )
            )
            continue

        # Файл с таким именем уже лежит в назначении (прошлый прогон или
        # ручная копия). Не добавляем «_1»: иначе повторный запуск плодит
        # дубликаты вместо того, чтобы просто ничего не делать.
        fallback_target = raw_target
        if transform:
            # Если сжатие когда-то не удалось, рядом мог остаться оригинал с
            # исходным расширением (.jpg вместо .webp) — его тоже считаем готовым.
            fallback_target = raw_target.with_suffix(entry.path.suffix)
        existing: Path | None = None
        for candidate in (raw_target, fallback_target):
            try:
                if candidate.exists() and candidate.stat().st_size > 0:
                    existing = candidate
                    break
            except OSError:
                continue
        if existing is not None:
            used.add(str(existing).casefold())
            already = existing != raw_target
            items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=existing, action="skip",
                    reason=(
                        "оригинал уже есть в назначении" if already
                        else "файл уже есть в назначении"
                    ),
                    kind=group, size=entry.size, date=meta.date,
                    date_source=meta.date_source, meta=meta,
                    warnings=warnings + ["имя совпало — проверь, тот ли это файл"],
                )
            )
            continue

        target = _claim(raw_target, used)

        items.append(
            PlanItem(
                seq=seq, src=entry.path, dst=target, action=action, reason=reason,
                kind=group, size=entry.size, date=meta.date,
                date_source=meta.date_source, meta=meta, warnings=warnings,
                transform=transform, transform_label=transform_label,
            )
        )

    # Сайдкары едут вместе с медиа.
    sidecar_map = _pair_sidecars(media, sidecars)
    by_src = {item.src: item for item in items}
    for media_path, companions in sidecar_map.items():
        item = by_src.get(media_path)
        if item is None or item.dst is None:
            continue
        for companion in companions:
            target = _claim(_sidecar_target(item.dst, companion), used)
            item.sidecars.append((companion, target))

    # Мусор: по политике.
    junk_items: list[PlanItem] = []
    if settings.junk_policy == "quarantine":
        for entry in junk:
            seq += 1
            target = _claim(dest / "_Junk" / entry.path.name, used)
            junk_items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=target, action="quarantine",
                    reason="мусор", kind="junk", size=entry.size, date=None,
                    date_source="",
                )
            )
    items.extend(junk_items)

    stats = {
        "media": len(media),
        "photos": sum(1 for e in media if e.kind == "photo"),
        "videos": sum(1 for e in media if e.kind == "video"),
        "duplicates": len(duplicates),
        "no_date": sum(1 for i in items if i.date is None),
        "junk": len(junk),
        "other": len(other),
        "sidecars": sum(len(v) for v in sidecar_map.values()),
        "transcode": sum(1 for item in items if item.transform),
        "already_done": sum(
            1 for item in items if item.reason.startswith("уже обработано")
        ),
        "workers": workers,
    }
    return Plan(run_id=uuid.uuid4().hex[:12], settings=settings, items=items, stats=stats)


def _relative_to_source(path: Path, source: Path) -> Path:
    """Путь относительно источника: структура папок сохраняется."""
    try:
        return path.relative_to(source)
    except ValueError:
        return Path(path.name)


def _build_compress_plan(
    media: list[FileEntry],
    metas: dict[Path, MediaMeta],
    settings: Settings,
    dest: Path,
    *,
    other: int = 0,
    junk: int = 0,
    completed: dict[str, Completed] | None = None,
) -> Plan:
    """Пресет «только сжать»: без дат, переименований и карантина.

    Структура папок источника повторяется один в один, меняется только
    расширение у тех файлов, которые действительно перекодируются.
    """
    items: list[PlanItem] = []
    used: set[str] = set()

    for seq, entry in enumerate(sorted(media, key=lambda e: str(e.path).casefold()), start=1):
        meta = metas[entry.path]
        done = _completed_for(entry, completed)
        if done is not None:
            items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=Path(done.dst), action="skip",
                    reason=f"уже обработано в прогоне {done.run_id}",
                    kind=entry.kind, size=entry.size, date=meta.date,
                    date_source=meta.date_source, meta=meta,
                )
            )
            continue
        warnings: list[str] = []
        transform, label = _decide_transform(entry, meta, settings)
        relative = _relative_to_source(entry.path, settings.source)

        if not transform:
            reason = "уже в нужном формате"
            if entry.kind == "video" and settings.compress_video:
                if meta.duration <= 0:
                    reason = "видео не читается"
                    warnings.append("сжатие пропущено")
                elif "HEVC" in str(meta.extra.get("video_codec", "")).upper():
                    reason = "уже HEVC"
            items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=None, action="skip",
                    reason=reason, kind=entry.kind, size=entry.size,
                    date=meta.date, date_source=meta.date_source, meta=meta,
                    warnings=warnings,
                )
            )
            continue

        if transform == "video":
            suffix = ".mp4"
        else:
            from . import imageconvert

            suffix = imageconvert.target_suffix(settings.photo_format)

        try:
            raw_target = (dest / relative).with_suffix(suffix)
        except ValueError:
            raw_target = dest / relative.parent / (relative.name + suffix)

        if raw_target.exists():
            items.append(
                PlanItem(
                    seq=seq, src=entry.path, dst=raw_target, action="skip",
                    reason="уже сжато ранее", kind=entry.kind, size=entry.size,
                    date=meta.date, date_source=meta.date_source, meta=meta,
                )
            )
            continue

        target = _claim(raw_target, used)
        items.append(
            PlanItem(
                seq=seq, src=entry.path, dst=target, action="copy",
                reason=label, kind=entry.kind, size=entry.size,
                date=meta.date, date_source=meta.date_source, meta=meta,
                warnings=warnings, transform=transform, transform_label=label,
            )
        )

    stats = {
        "media": len(media),
        "photos": sum(1 for e in media if e.kind == "photo"),
        "videos": sum(1 for e in media if e.kind == "video"),
        "duplicates": 0,
        "no_date": sum(1 for item in items if item.date is None),
        "junk": junk,
        "other": other,
        "sidecars": 0,
        "transcode": sum(1 for item in items if item.transform),
        "already_done": sum(
            1 for item in items if item.reason.startswith("уже обработано")
        ),
        "workers": 0,
        "preset": "compress",
    }
    return Plan(
        run_id=uuid.uuid4().hex[:12], settings=settings, items=items, stats=stats
    )


def _reason_text(meta: MediaMeta, screenshot: bool) -> str:
    if screenshot:
        return f"скриншот · {meta.date_source or 'без метаданных'}"
    return meta.date_source or "без метаданных"


def _decide_transform(
    entry: FileEntry, meta: MediaMeta, settings: Settings
) -> tuple[str, str]:
    """Нужно ли перекодировать файл и как подписать это в плане."""
    if entry.kind == "video" and settings.compress_video:
        if meta.extra.get("has_video") is False:
            return "", ""  # только звук: видеопотока нет, кодировать нечего
        if entry.size < settings.video_min_size_mb * 1024 * 1024:
            return "", ""
        if meta.duration <= 0:
            return "", ""  # файл не читается — кодировать нечего
        codec = str(meta.extra.get("video_codec", "")).upper()
        if "HEVC" in codec or "H.265" in codec or "H265" in codec:
            return "", ""  # уже сжато этим кодеком
        from .ffmpeg import CODECS

        params = CODECS.get(settings.video_codec, CODECS["hevc"])
        return "video", f"{params['label']} CRF {settings.video_crf}"

    if entry.kind == "photo" and settings.photo_convert:
        from . import imageconvert

        suffix = imageconvert.target_suffix(settings.photo_format)
        if entry.path.suffix.lower() == suffix:
            return "", ""
        return "photo", f"{imageconvert.label(settings.photo_format)} q{settings.photo_quality}"

    return "", ""


def _name_has_date(stem: str, date: datetime | None) -> bool:
    """Есть ли уже в имени файла эта же дата (чтобы не дублировать её)."""
    if date is None:
        return False
    value = stem.casefold()
    dash = f"{date.year:04d}-{date.month:02d}-{date.day:02d}"
    dot = f"{date.year:04d}.{date.month:02d}.{date.day:02d}"
    compact = f"{date.year:04d}{date.month:02d}{date.day:02d}"
    return dash in value or dot in value or compact in value


def _pair_sidecars(media: list[FileEntry], sidecars: list[FileEntry]) -> dict[Path, list[Path]]:
    """Привязать сайдкары к медиафайлам по имени."""
    by_name = {e.path.name.casefold(): e.path for e in media}
    by_stem = {e.path.stem.casefold(): e.path for e in media}
    mapping: dict[Path, list[Path]] = defaultdict(list)

    for side in sidecars:
        name = side.path.name
        lowered = name.casefold()
        target: Path | None = None

        if lowered.endswith(".json") and Path(name[:-5]).suffix:
            target = by_name.get(name[:-5].casefold())
        if target is None:
            target = by_stem.get(side.path.stem.casefold())
        if target is None and lowered.endswith(".json"):
            stripped = Path(name[:-5])
            target = by_name.get(stripped.name.casefold())
        if target is not None:
            mapping[target].append(side.path)
    return mapping


def _sidecar_target(media_dst: Path, sidecar: Path) -> Path:
    """Куда положить сайдкар, чтобы он остался рядом с новым именем."""
    name = sidecar.name
    if name.casefold().endswith(".json") and Path(name[:-5]).suffix:
        return media_dst.with_name(media_dst.name + ".json")
    if sidecar.suffix.casefold() in (".xmp", ".aae", ".thm"):
        return media_dst.with_name(media_dst.stem + sidecar.suffix)
    return media_dst.with_name(media_dst.name + sidecar.suffix)


def export_csv(plan: Plan, path: str | Path) -> Path:
    """Сохранить план в CSV для просмотра вне TUI."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(
            ["#", "действие", "тип", "исходный файл", "куда", "размер",
             "дата", "источник даты", "причина", "включено"]
        )
        for item in plan.items:
            writer.writerow([
                item.seq, item.action_text, item.kind, str(item.src),
                item.target_text, item.size, item.date_text,
                item.date_source, item.reason, "да" if item.included else "нет",
            ])
    return target
