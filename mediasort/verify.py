"""Сверка прогона с папкой назначения и восстановление недостающих файлов.

Зачем это нужно:

* «пропуск» в плане — это не всегда потеря. Дубликат, который пропущен при
  копировании, содержится в том же файле-оригинале, и тот уже лежит в новой
  папке. Но если оригинал не сохранился (ошибка сжатия, оборванный прогон),
  пропущенный дубликат — единственная копия данных;
* файлы, которые вообще не попали в план (архивы, звук, txt), тоже нужно
  видеть: иначе при удалении старой папки они пропадут молча.

Модуль отвечает на вопрос «что из источника уже есть в назначении, а что
нет» и умеет восстановить недостающее копированием оригинала как есть.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .hashing import full_hash
from .journal import Journal, list_runs, read_records
from .manifest import norm_path
from .ops import copy_file
from .util import human_size

ProgressFn = Callable[[int, int, str], None]


@dataclass
class CheckedItem:
    """Одна строка плана после сверки."""

    seq: int
    src: Path
    dst: Path | None
    action: str
    kind: str
    size: int
    status: str
    detail: str = ""
    error: str = ""
    deep_ok: bool = False

    @property
    def name(self) -> str:
        return self.src.name


@dataclass
class VerifyReport:
    run_id: str
    run_dir: Path
    source: Path
    dest: Path
    started: float
    items: list[CheckedItem] = field(default_factory=list)
    unplanned: list[tuple[Path, str, int]] = field(default_factory=list)
    deep: bool = False

    # ------------------------------------------------------------------
    def counts(self) -> dict[str, int]:
        counts = {
            "done": 0,
            "missing": 0,
            "duplicate": 0,
            "duplicate-uncovered": 0,
            "skipped": 0,
            "bad": 0,
        }
        for item in self.items:
            counts[item.status] = counts.get(item.status, 0) + 1
        return counts

    def missing(self) -> list[CheckedItem]:
        return [item for item in self.items if item.status == "missing"]

    def uncovered_duplicates(self) -> list[CheckedItem]:
        return [
            item for item in self.items
            if item.status == "duplicate-uncovered"
        ]

    def unplanned_bytes(self) -> int:
        return sum(size for _path, _kind, size in self.unplanned)

    def problem_count(self) -> int:
        counts = self.counts()
        return (
            counts["missing"]
            + counts["duplicate-uncovered"]
            + counts["bad"]
            + len(self.unplanned)
        )

    def summary_line(self) -> str:
        counts = self.counts()
        parts = [
            f"в плане {len(self.items)}",
            f"готово {counts['done']}",
            f"дубликаты покрыты {counts['duplicate']}",
        ]
        if counts["duplicate-uncovered"]:
            parts.append(f"дубликаты без копии {counts['duplicate-uncovered']}")
        if counts["missing"]:
            parts.append(f"не перенесено {counts['missing']}")
        if counts["bad"]:
            parts.append(f"битый хеш {counts['bad']}")
        if self.unplanned:
            parts.append(
                f"вне плана {len(self.unplanned)} ({human_size(self.unplanned_bytes())})"
            )
        return " · ".join(parts)


@dataclass
class FixResult:
    run_id: str
    copied: int = 0
    copied_bytes: int = 0
    skipped: int = 0
    failed: int = 0
    removed: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)

    def summary_text(self) -> str:
        text = (
            f"восстановлено {self.copied} ({human_size(self.copied_bytes)})"
            f" · уже было {self.skipped} · ошибок {self.failed}"
        )
        if self.removed:
            text += f" · удалено обрывков .part: {self.removed}"
        return text


# ----------------------------------------------------------------------
def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def select_run(
    run_id: str | None = None,
    *,
    source: str | Path | None = None,
    dest: str | Path | None = None,
    runs_root: str | Path | None = None,
) -> Path:
    """Найти каталог прогона: по id или последний подходящий."""
    runs = list_runs(Path(runs_root) if runs_root is not None else None)
    if not runs:
        raise LookupError("журналов прогонов не найдено — сначала запусти сортировку")
    for info in runs:
        if run_id is not None and info.run_id != run_id:
            continue
        if not (info.path / "plan.jsonl").exists():
            continue
        if source is not None and norm_path(info.source) != norm_path(source):
            continue
        if dest is not None and norm_path(info.dest) != norm_path(dest):
            continue
        return info.path
    if run_id is not None:
        raise LookupError(f"прогон {run_id} не найден или у него нет плана")
    raise LookupError("не найдено ни одного завершённого плана для этих папок")


def load_plan(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "plan.jsonl"
    items: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except ValueError:
                continue
    return items


def _dest_of(record: dict[str, Any] | None) -> Path | None:
    if not record:
        return None
    raw = record.get("dst")
    return Path(raw) if raw else None


def _parse_keeper(reason: str) -> str:
    """Имя оригинала из причины «дубль: IMG.jpg (оригинал не трогаем)»."""
    if not reason.startswith("дубль:"):
        return ""
    tail = reason.split(":", 1)[1].strip()
    return tail.split(" (", 1)[0].strip()


def verify_run(
    run_id: str | None = None,
    *,
    source: str | Path | None = None,
    dest: str | Path | None = None,
    runs_root: str | Path | None = None,
    deep: bool = False,
    scan_unplanned: bool = True,
    progress: ProgressFn | None = None,
) -> VerifyReport:
    """Сверить план прогона с тем, что реально лежит в папке назначения."""
    run_dir = select_run(
        run_id, source=source, dest=dest, runs_root=runs_root
    )
    meta = _read_json(run_dir / "meta.json")
    settings = meta.get("settings") or {}
    src_root = Path(settings.get("source") or "")
    dst_root = Path(settings.get("dest") or "")
    report = VerifyReport(
        run_id=str(meta.get("run_id") or run_dir.name),
        run_dir=run_dir,
        source=src_root,
        dest=dst_root,
        started=float(meta.get("started") or 0.0),
        deep=deep,
    )

    plan = load_plan(run_dir)
    records = read_records(run_dir)
    ok_by_seq: dict[int, dict[str, Any]] = {}
    fail_by_seq: dict[int, dict[str, Any]] = {}
    for record in records:
        seq = record.get("seq")
        if not isinstance(seq, int):
            continue
        if record.get("status") == "ok" and record.get("dst"):
            ok_by_seq[seq] = record
        elif record.get("status") == "failed":
            fail_by_seq[seq] = record

    by_name: dict[str, list[dict[str, Any]]] = {}
    for item in plan:
        by_name.setdefault(Path(item["src"]).name, []).append(item)

    checked: dict[int, CheckedItem] = {}
    duplicates: list[tuple[int, str]] = []

    for item in plan:
        seq = int(item["seq"])
        src = Path(item["src"])
        action = str(item.get("action") or "")
        kind = str(item.get("kind") or "")
        size = int(item.get("size") or 0)
        planned_dst = Path(item["dst"]) if item.get("dst") else None
        ok = ok_by_seq.get(seq)
        failed = fail_by_seq.get(seq)

        if action == "skip" and str(item.get("reason") or "").startswith("дубль:"):
            duplicates.append((seq, _parse_keeper(str(item.get("reason") or ""))))
            checked[seq] = CheckedItem(
                seq=seq, src=src, dst=planned_dst, action=action, kind=kind,
                size=size, status="duplicate",
            )
            continue

        if ok is not None:
            produced = _dest_of(ok) or planned_dst
            if produced is None:
                status, detail = "missing", "в журнале нет пути назначения"
            else:
                try:
                    stat = produced.stat()
                except OSError:
                    stat = None
                if stat is None or stat.st_size <= 0:
                    fallback = _fallback_present(planned_dst, src, size)
                    if fallback is not None:
                        produced = fallback
                        status, detail = "done", "оригинал уже в назначении"
                    else:
                        status, detail = "missing", "файл в назначении пропал"
                else:
                    status, detail = "done", ""
            checked[seq] = CheckedItem(
                seq=seq, src=src, dst=produced, action=action, kind=kind,
                size=size, status=status, detail=detail,
            )
            continue

        if failed is not None:
            fallback = _fallback_present(planned_dst, src, size)
            if fallback is not None:
                checked[seq] = CheckedItem(
                    seq=seq, src=src, dst=fallback, action=action, kind=kind,
                    size=size, status="done",
                    detail="оригинал уже в назначении",
                )
                continue
            checked[seq] = CheckedItem(
                seq=seq, src=src, dst=planned_dst, action=action, kind=kind,
                size=size, status="missing", error=str(failed.get("error") or ""),
                detail="ошибка при обработке",
            )
            continue

        if action == "skip":
            produced = planned_dst
            exists = False
            if produced is not None:
                try:
                    exists = produced.stat().st_size > 0
                except OSError:
                    exists = False
            checked[seq] = CheckedItem(
                seq=seq, src=src, dst=produced, action=action, kind=kind,
                size=size, status="skipped" if exists else "missing",
                detail="" if exists else "пропуск, но файла в назначении нет",
            )
            continue

        fallback = _fallback_present(planned_dst, src, size)
        if fallback is not None:
            checked[seq] = CheckedItem(
                seq=seq, src=src, dst=fallback, action=action, kind=kind,
                size=size, status="done", detail="оригинал уже в назначении",
            )
            continue
        checked[seq] = CheckedItem(
            seq=seq, src=src, dst=planned_dst, action=action, kind=kind,
            size=size, status="missing",
            detail="прогон оборвался до этого файла",
        )

    # Файл мог не сохраниться в этом прогоне, но быть восстановлен позже
    # (сверкой или повторным запуском) — тогда он считается готовым.
    if src_root and dst_root:
        try:
            from .manifest import load_completed, is_reusable

            completed = load_completed(
                src_root, dst_root, runs_root=runs_root
            )
        except Exception:
            completed = {}
        for entry in checked.values():
            if entry.status != "missing":
                continue
            done = completed.get(norm_path(entry.src))
            if done is not None and is_reusable(done, entry.size):
                entry.status = "done"
                entry.dst = Path(done.dst)
                entry.detail = f"восстановлено в прогоне {done.run_id}"

    # Дубликаты считаются покрытыми, только если их оригинал реально сохранён.
    for seq, keeper_name in duplicates:
        item = checked[seq]
        candidates = [
            candidate
            for candidate in by_name.get(keeper_name, [])
            if int(candidate["seq"]) != seq
        ] if keeper_name else []
        keeper_ok = any(
            checked[int(candidate["seq"])].status in ("done", "skipped")
            for candidate in candidates
        )
        item.status = "duplicate" if keeper_ok else "duplicate-uncovered"
        if not keeper_ok:
            item.detail = (
                f"оригинал «{keeper_name}» не сохранился — это единственная копия"
                if keeper_name else "оригинал не найден"
            )

    report.items = sorted(checked.values(), key=lambda entry: entry.seq)

    if deep:
        _deep_check(report, ok_by_seq, progress)

    if scan_unplanned and src_root.is_dir():
        report.unplanned = _scan_unplanned(src_root, dst_root, plan)

    return report


def _deep_check(
    report: VerifyReport,
    ok_by_seq: dict[int, dict[str, Any]],
    progress: ProgressFn | None,
) -> None:
    """Пересчитать хеши готовых файлов и сравнить с журналом."""
    targets = [
        item for item in report.items
        if item.status == "done" and item.dst is not None
        and ok_by_seq.get(item.seq, {}).get("hash")
    ]
    total = max(1, len(targets))
    for index, item in enumerate(targets, start=1):
        expected = str(ok_by_seq[item.seq].get("hash") or "")
        try:
            actual = full_hash(item.dst)  # type: ignore[arg-type]
        except OSError as exc:
            item.status = "bad"
            item.detail = f"не читается: {exc}"
        else:
            if expected and actual != expected:
                item.status = "bad"
                item.detail = "хеш не совпал с журналом"
            else:
                item.deep_ok = True
        if progress is not None and (index % 50 == 0 or index == total):
            progress(index, total, item.name)


def _scan_unplanned(
    source: Path,
    dest: Path,
    plan: list[dict[str, Any]],
) -> list[tuple[Path, str, int]]:
    """Найти в источнике файлы, которых нет в плане вообще."""
    from .scan import walk

    planned = {norm_path(item["src"]) for item in plan}
    for item in plan:
        for side in item.get("sidecars") or []:
            raw = side.get("src")
            if raw:
                planned.add(norm_path(raw))

    result: list[tuple[Path, str, int]] = []
    try:
        # Скрытые файлы тоже проверяем: галереи телефонов прячут «недавно
        # удалённые» как ".trashed-*", а это всё ещё данные пользователя.
        entries = walk(
            source,
            exclude_dirs=(dest,) if str(dest) not in ("", ".") else (),
            include_hidden=True,
        )
    except OSError:
        return result
    for entry in entries:
        if norm_path(entry.path) in planned:
            continue
        if entry.kind == "junk":
            continue
        if entry.name.startswith(".") and entry.size <= 0:
            continue
        # Уже скопирован сверкой в _Other — значит, о нём позаботились.
        if dest:
            try:
                relative = entry.path.relative_to(source)
            except ValueError:
                relative = Path(entry.path.name)
            other = dest / "_Other" / relative
            try:
                if other.stat().st_size == entry.size:
                    continue
            except OSError:
                pass
        result.append((entry.path, entry.kind, entry.size))
    return result


# ----------------------------------------------------------------------
def _fallback_destination(planned: Path | None, source: Path) -> Path:
    """Куда положить оригинал, если сжатая версия не получилась."""
    suffix = source.suffix
    if planned is None:
        return Path(source.name)
    if planned.suffix.casefold() == suffix.casefold():
        return planned
    return planned.with_suffix(suffix)


def _fallback_present(planned: Path | None, source: Path, size: int) -> Path | None:
    """Оригинал уже лежит в назначении под своим расширением?"""
    if planned is None or size <= 0:
        return None
    candidates = [planned]
    fallback = _fallback_destination(planned, source)
    if fallback != planned:
        candidates.append(fallback)
    for candidate in candidates:
        try:
            if candidate.stat().st_size == size:
                return candidate
        except OSError:
            continue
    return None


def _free_name(path: Path) -> Path:
    """Свободное имя: не перезаписываем существующие файлы."""
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    index = 1
    while True:
        candidate = path.with_name(f"{stem}_{index}{suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def _copy_one(
    journal: Journal,
    source: Path,
    destination: Path,
    *,
    seq: int,
    kind: str,
    reason: str,
) -> int:
    """Скопировать файл с проверкой и записать операцию в журнал."""
    destination = _free_name(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = copy_file(source, destination, verify=True)
    size = destination.stat().st_size
    journal.write({
        "op": "copy", "seq": seq, "src": str(source), "dst": str(destination),
        "size": size, "status": "ok", "hash": digest, "kind": kind,
        "reason": reason,
    })
    return size


@dataclass
class FixAction:
    """Одно восстановление: откуда скопировать и куда."""

    item: CheckedItem
    src: Path
    dst: Path
    reason: str


def plan_fix(
    report: VerifyReport, *, copy_duplicates: bool = False
) -> list[FixAction]:
    """Что именно копировать, чтобы закрыть все пропуски. Ничего не пишет."""
    actions: list[FixAction] = []
    used: set[str] = set()

    def free(path: Path) -> Path:
        key = norm_path(path)
        if key not in used and not path.exists():
            used.add(key)
            return path
        stem, suffix = path.stem, path.suffix
        index = 1
        while True:
            candidate = path.with_name(f"{stem}_{index}{suffix}")
            key = norm_path(candidate)
            if key not in used and not candidate.exists():
                used.add(key)
                return candidate
            index += 1

    for item in report.items:
        if item.status == "missing":
            destination = _fallback_destination(item.dst, item.src)
            actions.append(FixAction(
                item, item.src, free(destination),
                "сверка: восстановлен оригинал",
            ))
        elif item.status == "duplicate-uncovered" and copy_duplicates:
            destination = item.dst or _fallback_destination(None, item.src)
            actions.append(FixAction(
                item, item.src, free(destination),
                "сверка: дубликат без оригинала",
            ))

    for path, kind, size in report.unplanned:
        try:
            relative = path.relative_to(report.source)
        except ValueError:
            relative = Path(path.name)
        placeholder = CheckedItem(
            seq=0, src=path, dst=None, action="copy", kind=kind, size=size,
            status="missing",
        )
        actions.append(FixAction(
            placeholder, path, free(report.dest / "_Other" / relative),
            "сверка: файл не участвует в сортировке",
        ))
    return actions


def fix_report(
    report: VerifyReport,
    *,
    runs_root: str | Path | None = None,
    copy_duplicates: bool = False,
    progress: ProgressFn | None = None,
) -> FixResult:
    """Восстановить недостающее копированием оригиналов без перекодирования."""
    run_id = uuid.uuid4().hex[:12]
    root = Path(runs_root) if runs_root is not None else None
    journal = Journal(run_id, root=root)
    result = FixResult(run_id=run_id)
    #: Недописанные .part-* от оборванных прогонов — наш мусор, убираем.
    result.removed = len(cleanup_part_files(report.dest))

    to_copy = plan_fix(report, copy_duplicates=copy_duplicates)

    settings = Settings(
        source=report.source, dest=report.dest, mode="copy", preset="sort"
    )
    journal.open()
    try:
        journal.write_meta(settings, {
            "verify": True,
            "checked_run": report.run_id,
            "to_copy": len(to_copy),
        })
        journal.write({
            "op": "run_start", "total": len(to_copy), "mode": "copy",
            "reason": "сверка: восстановление недостающих файлов",
        })
        total = max(1, len(to_copy))
        for index, action in enumerate(to_copy, start=1):
            item, destination, reason = action.item, action.dst, action.reason
            try:
                if destination.exists() and destination.stat().st_size > 0:
                    result.skipped += 1
                    journal.write({
                        "op": "copy", "seq": item.seq, "src": str(item.src),
                        "dst": str(destination), "status": "skipped",
                        "reason": "уже существует",
                    })
                    continue
                size = _copy_one(
                    journal, item.src, destination, seq=item.seq,
                    kind=item.kind, reason=reason,
                )
                item.dst = destination
                item.status = "done"
                result.copied += 1
                result.copied_bytes += size
                if progress is not None:
                    progress(index, total, item.name)
            except Exception as exc:  # одна ошибка не мешает остальным
                result.failed += 1
                result.errors.append((str(item.src), f"{type(exc).__name__}: {exc}"))
                journal.write({
                    "op": "copy", "seq": item.seq, "src": str(item.src),
                    "dst": str(destination), "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                })
        status = "ok" if result.failed == 0 else "partial"
        summary = {
            "copied": result.copied,
            "bytes": result.copied_bytes,
            "skipped": result.skipped,
            "failed": result.failed,
            "errors": result.errors[:50],
            "verify": True,
        }
        journal.finish(status, summary)
        journal.write({"op": "run_finish", "status": status, **summary})
    finally:
        journal.close()
    return result


def cleanup_part_files(dest: Path) -> list[Path]:
    """Удалить временные ``.part-*`` файлы, оставшиеся от оборванных прогонов."""
    removed: list[Path] = []
    if not dest.is_dir():
        return removed
    for path in dest.rglob("*.part-*"):
        if not path.is_file():
            continue
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            continue
    return removed


def report_to_json(report: VerifyReport) -> dict[str, Any]:
    return {
        "run_id": report.run_id,
        "source": str(report.source),
        "dest": str(report.dest),
        "started": report.started,
        "deep": report.deep,
        "counts": report.counts(),
        "items": [
            {
                "seq": item.seq,
                "status": item.status,
                "action": item.action,
                "kind": item.kind,
                "size": item.size,
                "src": str(item.src),
                "dst": str(item.dst) if item.dst else None,
                "detail": item.detail,
                "error": item.error,
            }
            for item in report.items
        ],
        "unplanned": [
            {"src": str(path), "kind": kind, "size": size}
            for path, kind, size in report.unplanned
        ],
    }
