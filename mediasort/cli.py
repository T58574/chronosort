"""Командная строка MediaSorter.

TUI запускается без аргументов. Остальные команды нужны для скриптов
и для проверки того, что делает программа, без интерактивного экрана.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from .config import (
    DEFAULT_COMPRESS_SUBDIR,
    DEFAULT_SUBDIR,
    VIDEO_CODECS,
    Settings,
    state_root,
    state_roots,
)
from .db import Cache
from .executor import Executor
from .journal import Journal, list_runs
from .manifest import load_completed
from .planner import build_plan, export_csv
from .safety import ProcessLock
from .scan import walk
from .undo import can_undo, undo_run
from .util import human_size
from .verify import cleanup_part_files, fix_report, verify_run

COMMANDS = {
    "tui", "scan", "apply", "undo", "devices", "doctor", "get-ffmpeg", "verify",
}


# ----------------------------------------------------------------------
def _settings(args: argparse.Namespace) -> Settings:
    source = Path(args.path).expanduser().absolute()
    preset = "compress" if getattr(args, "compress", False) else getattr(args, "preset", "sort")
    if args.dest:
        dest = Path(args.dest).expanduser().absolute()
    elif preset == "compress":
        dest = source / DEFAULT_COMPRESS_SUBDIR
    else:
        dest = source / DEFAULT_SUBDIR
    settings = Settings(
        source=source,
        dest=dest,
        mode=args.mode,
        preset=preset,
        compress_video=getattr(args, "compress_video", False)
        or (preset == "compress" and not getattr(args, "no_video", False)),
        video_codec=getattr(args, "codec", "hevc"),
        video_workers=getattr(args, "parallel", 0),
        photo_convert=bool(getattr(args, "photo_format", None)),
        photo_format=getattr(args, "photo_format", None) or "avif",
        photo_quality=getattr(args, "photo_quality", 80),
        retry_steps=getattr(args, "retry_steps", 3),
    )
    crf = getattr(args, "crf", 0)
    if crf:
        settings.video_crf = crf
    return settings


def _print_plan(plan, limit: int) -> None:
    print()
    print("  #  действие                     размер      дата                источник        файл → куда")
    print("-" * 130)
    for item in plan.items[:limit]:
        name = item.name if len(item.name) <= 34 else item.name[:31] + "…"
        target = str(item.dst or "")
        if len(target) > 42:
            target = "…" + target[-41:]
        print(
            f"{item.seq:>3}  {item.action_text:<26} {human_size(item.size):>9}  "
            f"{item.date_text:<19} {item.date_source[:15]:<15} {name} → {target}"
        )
    if len(plan.items) > limit:
        print(f"… ещё {len(plan.items) - limit} строк (увеличь --limit)")
    print("-" * 130)
    print("  " + plan.summary_line())


# ----------------------------------------------------------------------
def cmd_tui(args: argparse.Namespace) -> int:
    from .tui import run_tui

    # Без явного пути TUI подхватывает настройки прошлого раза (папки,
    # кодек, сжатие). Явный путь по-прежнему имеет приоритет.
    start = args.path or None
    run_tui(start)
    return 0


def _completed(args: argparse.Namespace, settings: Settings):
    """Индекс уже сделанного: без него повторный запуск всё перекодирует."""
    if getattr(args, "redo", False) or not settings.reuse_completed:
        return None
    try:
        return load_completed(settings.source, settings.dest)
    except Exception:
        return None


def cmd_scan(args: argparse.Namespace) -> int:
    settings = _settings(args)
    errors = settings.validate()
    if errors:
        for error in errors:
            print(f"ошибка: {error}", file=sys.stderr)
        return 2

    with Cache(state_root() / "index.db") as cache:
        entries = list(
            walk(settings.source, exclude_dirs=(settings.dest,),
                 follow_links=settings.follow_links)
        )
        plan = build_plan(
            entries, settings, cache=cache, workers=args.workers,
            completed=_completed(args, settings),
        )

    _print_plan(plan, args.limit)
    if args.csv:
        path = export_csv(plan, args.csv)
        print(f"\nCSV: {path}")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    if not args.yes:
        print("Применение требует --yes: сначала посмотри план командой scan.")
        return 2
    settings = _settings(args)
    errors = settings.validate()
    if errors:
        for error in errors:
            print(f"ошибка: {error}", file=sys.stderr)
        return 2

    with Cache(state_root() / "index.db") as cache:
        entries = list(walk(settings.source, exclude_dirs=(settings.dest,)))
        plan = build_plan(
            entries, settings, cache=cache, workers=args.workers,
            completed=_completed(args, settings),
        )

    _print_plan(plan, args.limit)
    with ProcessLock(state_root() / "locks" / f"{plan.run_id}.lock"):
        with Journal(plan.run_id) as journal:
            report = Executor(plan, journal).run()
    print()
    print(report.summary_text())
    print(f"журнал: {report.run_dir}")
    return 0 if report.failed == 0 else 1


def cmd_undo(args: argparse.Namespace) -> int:
    runs = list_runs()
    if args.list or not runs:
        print("прогоны:")
        for info in runs:
            when = info.run_id
            print(f"  {when}  операций={info.operations}  статус={info.status}  {info.source}")
        return 0

    run = None
    if args.last:
        run = runs[0]
    elif args.run_id:
        run = next((r for r in runs if r.run_id == args.run_id), None)
    if run is None:
        print("прогон не найден; используй --list", file=sys.stderr)
        return 2

    allowed, reason = can_undo(run.path)
    if not allowed:
        print(f"откат невозможен: {reason}", file=sys.stderr)
        return 2
    result = undo_run(run.path)
    print(result.summary_text())
    if result.errors:
        for src, error in result.errors[:10]:
            print(f"  {src}: {error}", file=sys.stderr)
    return 0 if result.failed == 0 else 1


def _one_line(text: str, limit: int = 170) -> str:
    """Первая строка ошибки без многострочного хвоста ffmpeg."""
    first = str(text).replace("\r", "").split("\n", 1)[0].strip()
    return first if len(first) <= limit else first[: limit - 1] + "…"


def _print_verify(report, limit: int) -> None:
    counts = report.counts()
    when = (
        time.strftime("%d.%m %H:%M", time.localtime(report.started))
        if report.started else "—"
    )
    print()
    print(f"Прогон {report.run_id} · {when}")
    print(f"  из: {report.source}")
    print(f"  в:  {report.dest}")
    print()
    print("  " + report.summary_line())
    print("-" * 118)

    missing = report.missing()
    if missing:
        print(f"  НЕ ПЕРЕНЕСЕНО ({len(missing)}) — этих файлов нет в новой папке:")
        for item in missing[:limit]:
            reason = _one_line(item.error or item.detail or "нет записи в журнале")
            print(
                f"   {item.seq:>4}  {item.kind:<6} {human_size(item.size):>9}  "
                f"{item.name}"
            )
            print(f"         {reason}")
        if len(missing) > limit:
            print(f"   … ещё {len(missing) - limit} (увеличь --limit)")

    duplicates = report.uncovered_duplicates()
    if duplicates:
        print(
            f"\n  ДУБЛИКАТЫ БЕЗ КОПИИ ({len(duplicates)}) — оригинал не сохранился:"
        )
        for item in duplicates[:limit]:
            print(
                f"   {item.seq:>4}  {item.kind:<6} {human_size(item.size):>9}  "
                f"{item.src}"
            )
        if len(duplicates) > limit:
            print(f"   … ещё {len(duplicates) - limit}")

    if report.unplanned:
        print(
            f"\n  ВНЕ ПЛАНА ({len(report.unplanned)}) — "
            f"{human_size(report.unplanned_bytes())}:"
        )
        for path, kind, size in report.unplanned[:limit]:
            print(f"         {kind:<6} {human_size(size):>9}  {path}")
        if len(report.unplanned) > limit:
            print(f"   … ещё {len(report.unplanned) - limit}")

    if counts["bad"]:
        print(f"\n  ПОВРЕЖДЁННЫЕ (хеш не совпал): {counts['bad']}")
        for item in report.items:
            if item.status == "bad":
                print(f"   {item.seq:>4}  {item.dst} — {item.detail}")
    print("-" * 118)


def _export_verify_csv(report, path: str) -> Path:
    import csv as csv_module

    target = Path(path).expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv_module.writer(handle, delimiter=";")
        writer.writerow(
            ["#", "статус", "действие", "тип", "размер", "источник", "куда", "детали"]
        )
        for item in report.items:
            writer.writerow([
                item.seq, item.status, item.action, item.kind, item.size,
                str(item.src), str(item.dst or ""), item.error or item.detail,
            ])
        for src, kind, size in report.unplanned:
            writer.writerow(["", "вне_плана", "copy", kind, size, str(src), "", ""])
    return target


def cmd_verify(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs).expanduser().absolute() if args.runs else None
    if args.list:
        runs = list_runs(runs_root)
        print("прогоны:")
        for info in runs:
            when = time.strftime("%d.%m %H:%M", time.localtime(info.started))
            print(
                f"  {info.run_id}  {when}  {info.status:<14} "
                f"{info.source} → {info.dest}"
            )
        return 0

    source = Path(args.path).expanduser().absolute() if args.path else None
    dest = Path(args.dest).expanduser().absolute() if args.dest else None
    try:
        report = verify_run(
            args.run, source=source, dest=dest, runs_root=runs_root,
            deep=args.deep,
        )
    except LookupError as exc:
        print(f"сверка: {exc}", file=sys.stderr)
        return 2

    _print_verify(report, args.limit)

    if args.clean:
        removed = cleanup_part_files(report.dest)
        print(f"удалено временных .part-файлов: {len(removed)}")

    if args.fix and report.problem_count() > 0:
        print("\nвосстанавливаю недостающее копированием оригинала…")
        result = fix_report(
            report, runs_root=runs_root, copy_duplicates=args.all,
        )
        print("  " + result.summary_text())
        base = runs_root if runs_root is not None else state_root() / "runs"
        print(f"  журнал: {base / result.run_id}")
        for src, error in result.errors[:10]:
            print(f"  ошибка: {src}: {error}")
        report = verify_run(
            args.run, source=source, dest=dest, runs_root=runs_root, deep=False,
        )
        print("\nпосле восстановления:")
        print("  " + report.summary_line())
    elif args.fix:
        print("\nвосстанавливать нечего: всё на месте")

    if args.csv:
        path = _export_verify_csv(report, args.csv)
        print(f"\nCSV: {path}")

    if report.problem_count() == 0:
        print("\nитог: все файлы из плана есть в папке назначения.")
        return 0
    print("\nитог: есть файлы, которых нет в назначении — не удаляй старую папку.")
    return 1


def cmd_devices(args: argparse.Namespace) -> int:
    from .devices import list_portable_devices, list_volumes

    print("Тома:")
    for volume in list_volumes():
        print(
            f"  {volume.root}  {volume.label or '—':<16} {volume.kind:<14} "
            f"свободно {human_size(volume.free):>9}  DCIM={'да' if volume.has_dcim else '—'}"
        )
    devices = list_portable_devices()
    print("\nMTP-устройства:")
    if not devices:
        print("  не найдено")
    for device in devices:
        print(f"  {device.name}  ({device.kind})")
    return 0


def cmd_get_ffmpeg(args: argparse.Namespace) -> int:
    from . import ffmpeg as ffmpeg_tools

    def progress(done: int, total: int, message: str) -> None:
        if total:
            percent = int(done * 100 / total)
            print(f"\r{message}: {percent}%", end="", flush=True)
        else:
            print(f"\r{message}: {done}", end="", flush=True)

    path = ffmpeg_tools.ensure_ffmpeg(progress)
    print()
    print(f"ffmpeg: {path}")
    for name, ok in ffmpeg_tools.available_encoders().items():
        print(f"  {name}: {'да' if ok else 'нет'}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    import platform

    print(f"MediaSorter {__version__}")
    print(f"Python: {platform.python_version()} ({platform.architecture()[0]})")
    print(f"Система: {platform.platform()}")
    print(f"Состояние (запись): {state_root()}")
    extra = state_roots()[1:]
    if extra:
        print("  ещё каталоги (чтение): " + "; ".join(str(root) for root in extra))

    checks = [
        ("Pillow", "PIL"),
        ("pillow-heif", "pillow_heif"),
        ("pymediainfo", "pymediainfo"),
        ("textual", "textual"),
    ]
    for label, module in checks:
        try:
            imported = __import__(module)
            version = getattr(imported, "__version__", "?")
            print(f"  {label}: {version}")
        except ImportError:
            print(f"  {label}: нет")

    from . import ffmpeg as ffmpeg_tools

    ffmpeg_path = ffmpeg_tools.find_ffmpeg()
    print(f"  ffmpeg: {ffmpeg_path or 'нет — запусти: python -m mediasort get-ffmpeg'}")
    if ffmpeg_path:
        for name, ok in ffmpeg_tools.usable_encoders().items():
            mark = "да" if ok else "—"
            print(f"    {name}: {mark}")
    try:
        from pymediainfo import MediaInfo

        print(f"  MediaInfo library: {'да' if MediaInfo.can_parse() else 'нет'}")
    except Exception:
        print("  MediaInfo library: нет")

    free = shutil.disk_usage(Path.home()).free
    print(f"Свободно на системном диске: {human_size(free)}")
    return 0


# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mediasort",
        description="Безопасная сортировка фото и видео с TUI и журналом операций.",
    )
    parser.add_argument("--version", action="version", version=f"MediaSorter {__version__}")
    sub = parser.add_subparsers(dest="command")

    tui = sub.add_parser("tui", help="интерфейс (по умолчанию)")
    tui.add_argument(
        "path", nargs="?",
        help="папка для разбора (по умолчанию — прошлая или текущая)",
    )
    tui.set_defaults(func=cmd_tui)

    for name, func, help_text in (
        ("scan", cmd_scan, "построить план и показать таблицу"),
        ("apply", cmd_apply, "построить план и сразу применить"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("path", help="папка-источник")
        p.add_argument("--dest", help="куда складывать (по умолчанию <path>\\_Sorted)")
        p.add_argument("--mode", choices=["copy", "move"], default="copy",
                       help="копировать (по умолчанию) или переносить")
        p.add_argument("--preset", choices=["sort", "compress"], default="sort",
                       help="sort — раскладывать по датам, compress — только сжать")
        p.add_argument("--compress", action="store_true",
                       help="пресет «только сжать» в <path>\\_Compressed")
        p.add_argument("--no-video", action="store_true",
                       help="в пресете сжатия не трогать видео")
        p.add_argument("--limit", type=int, default=25, help="сколько строк показать")
        p.add_argument("--workers", type=int, default=8, help="потоков")
        p.add_argument("--compress-video", action="store_true",
                       help="перекодировать видео в более компактный кодек")
        p.add_argument("--codec", choices=list(VIDEO_CODECS), default="hevc",
                       help="видеокодек: hevc/h264/av1 (CPU) или *_amf/*_nvenc (GPU)")
        p.add_argument("--parallel", type=int, default=0,
                       help="сколько файлов кодировать сразу (0 = авто)")
        p.add_argument("--crf", type=int, default=0,
                       help="качество видео: меньше — лучше и больше")
        p.add_argument("--photo-format", choices=["heic", "avif", "webp", "jpeg"],
                       help="приводить фото к одному формату")
        p.add_argument("--photo-quality", type=int, default=80,
                       help="качество фото 1-100 (по умолчанию 80)")
        p.add_argument("--retry-steps", type=int, default=3,
                       help="сколько раз пробовать сильнее, если файл не уменьшился "
                            "(0 — сразу копировать оригинал)")
        p.add_argument("--redo", action="store_true",
                       help="игнорировать журналы прошлых прогонов и обработать всё заново")
        p.set_defaults(func=func)
        if name == "scan":
            p.add_argument("--csv", help="сохранить план в CSV")
        if name == "apply":
            p.add_argument("--yes", action="store_true", help="подтвердить применение")

    verify = sub.add_parser(
        "verify", help="сверить прогон с папкой назначения и восстановить пропуски"
    )
    verify.add_argument("path", nargs="?", help="папка-источник (по умолчанию — из прогона)")
    verify.add_argument("--dest", help="папка назначения")
    verify.add_argument("--run", help="id прогона (по умолчанию — последний)")
    verify.add_argument("--runs", help="каталог журналов прогонов")
    verify.add_argument("--list", action="store_true", help="показать прогоны")
    verify.add_argument("--deep", action="store_true",
                        help="пересчитать хеши готовых файлов (долго, но надёжно)")
    verify.add_argument("--fix", action="store_true",
                        help="скопировать недостающие файлы как есть")
    verify.add_argument("--all", action="store_true",
                        help="при восстановлении копировать и дубликаты без оригинала")
    verify.add_argument("--clean", action="store_true",
                        help="удалить из назначения дампы .part-* от оборванных прогонов")
    verify.add_argument("--limit", type=int, default=50, help="сколько строк показать")
    verify.add_argument("--csv", help="сохранить отчёт в CSV")
    verify.set_defaults(func=cmd_verify)

    undo = sub.add_parser("undo", help="откатить прогон")
    undo.add_argument("run_id", nargs="?", help="id прогона")
    undo.add_argument("--last", action="store_true", help="откатить последний")
    undo.add_argument("--list", action="store_true", help="показать прогоны")
    undo.set_defaults(func=cmd_undo)

    devices = sub.add_parser("devices", help="список дисков и устройств")
    devices.set_defaults(func=cmd_devices)

    get_ffmpeg = sub.add_parser("get-ffmpeg", help="скачать ffmpeg для сжатия видео")
    get_ffmpeg.set_defaults(func=cmd_get_ffmpeg)

    doctor = sub.add_parser("doctor", help="проверить окружение")
    doctor.set_defaults(func=cmd_doctor)

    return parser


def _configure_console() -> None:
    """Печатать кириллицу в UTF-8, а не в cp866/cp1251."""
    for stream in (sys.stdout, sys.stderr):
        try:
            encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
            if encoding and encoding != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_console()
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] in ("-h", "--help", "--version"):
        build_parser().parse_args(args_list)
        return 0
    if not args_list or args_list[0] not in COMMANDS:
        args_list = ["tui", *args_list]

    parser = build_parser()
    args = parser.parse_args(args_list)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    return int(args.func(args))
