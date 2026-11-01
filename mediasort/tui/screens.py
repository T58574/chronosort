"""Экраны TUI MediaSorter."""

from __future__ import annotations

import os
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ProgressBar,
    RichLog,
    Select,
    Static,
    Switch,
)

from ..classify import is_screenshot
from ..config import DEFAULT_COMPRESS_SUBDIR, DEFAULT_SUBDIR, Settings, state_root
from ..devices import dcim_folders, import_device, list_portable_devices, list_volumes
from ..executor import Executor
from ..journal import Journal, list_runs
from ..planner import Plan, PlanItem, build_plan, export_csv
from ..manifest import load_completed
from ..safety import LockError, ProcessLock
from ..scan import walk
from ..undo import can_undo, undo_run
from ..util import human_size
from ..verify import fix_report, verify_run

if TYPE_CHECKING:  # pragma: no cover
    from .app import MediaSorterApp

MAX_ROWS = 1500


def _app(screen: Screen) -> "MediaSorterApp":
    return screen.app  # type: ignore[return-value]


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _short(text: str, limit: int = 78) -> str:
    text = str(text)
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):]


# ======================================================================
#  Настройка
# ======================================================================
class SetupScreen(Screen):
    """Стартовый экран: путь, режим, запуск."""

    BINDINGS = [
        Binding("ctrl+q", "quit", "Выход"),
        Binding("f2", "devices", "Устройства"),
        Binding("f5", "scan", "Сканировать"),
        Binding("f7", "verify", "Сверка"),
    ]

    def compose(self) -> ComposeResult:
        app = _app(self)
        yield Header(show_clock=True)
        with Vertical(id="setup"):
            yield Static("MediaSorter — безопасная сортировка фото и видео", id="title")
            yield Label("Что делать:")
            yield Select(
                [
                    ("Разложить по датам и типам", "sort"),
                    ("Только сжать в отдельную папку", "compress"),
                ],
                value=app.settings.preset,
                allow_blank=False,
                id="preset",
            )
            yield Label("1. Папка, которую нужно разобрать:")
            yield Input(value=str(app.settings.source), id="source",
                        placeholder=r"например D:\Фото и видео")
            yield Label("2. Куда складывать результат:")
            yield Input(value=str(app.settings.dest), id="dest",
                        placeholder=r"например D:\Фото и видео\_Sorted")
            with Horizontal(id="mode-row"):
                yield Switch(value=app.settings.mode == "move", id="mode")
                yield Label("Переносить файлы (выключено = копировать, оригиналы остаются)")
            with Horizontal(id="compress-row"):
                yield Switch(value=app.settings.compress_video, id="compress-video")
                yield Label("Сжимать видео (перекодировать в компактный кодек)")
            with Horizontal(id="photo-row"):
                yield Switch(value=app.settings.photo_convert, id="convert-photo")
                yield Label("Приводить фото к одному формату")
            with Horizontal(id="compress-info"):
                yield Static(self._compression_summary(), id="compress-summary")
                yield Button("Кодек и качество", id="codec")
                yield Button("Скачать ffmpeg", id="ffmpeg")
            with Horizontal(id="buttons"):
                yield Button("Сканировать", variant="primary", id="scan")
                yield Button("Сверка", id="verify")
                yield Button("Устройства", id="devices")
                yield Button("История", id="history")
                yield Button("Выход", id="quit")
            yield Static("", id="hint")
            yield Static(
                "Ничего не меняется, пока ты не подтвердишь план. "
                "При переносе дубликаты уезжают в _Duplicates, при копировании "
                "остаются на месте. F7 — сверка: покажет файлы, которых нет в "
                "новой папке, и восстановит их. Каждый прогон попадает в журнал "
                "и откатывается целиком.",
                id="note",
            )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#source", Input).focus()

    # ------------------------------------------------------------------
    def _settings(self) -> Settings:
        preset = str(self.query_one("#preset", Select).value)
        source = Path(self.query_one("#source", Input).value.strip().strip('"'))
        dest_text = self.query_one("#dest", Input).value.strip().strip('"')
        if dest_text:
            dest = Path(dest_text)
        elif preset == "compress":
            dest = source / DEFAULT_COMPRESS_SUBDIR
        else:
            dest = source / DEFAULT_SUBDIR
        move_allowed = preset == "sort" and self.query_one("#mode", Switch).value
        settings = replace(
            _app(self).settings,
            source=source,
            dest=dest,
            mode="move" if move_allowed else "copy",
            preset=preset,
            compress_video=self.query_one("#compress-video", Switch).value,
            photo_convert=self.query_one("#convert-photo", Switch).value,
        )
        return settings

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "preset":
            return
        preset = str(event.value)
        mode_switch = self.query_one("#mode", Switch)
        video_switch = self.query_one("#compress-video", Switch)
        photo_switch = self.query_one("#convert-photo", Switch)

        if preset == "compress":
            mode_switch.value = False
            mode_switch.disabled = True
            if not video_switch.value and not photo_switch.value:
                video_switch.value = True
        else:
            mode_switch.disabled = False

        self._sync_dest(preset)

    def _sync_dest(self, preset: str) -> None:
        """Подставить _Sorted/_Compressed, если пользователь не менял путь."""
        source_text = self.query_one("#source", Input).value.strip().strip('"')
        if not source_text:
            return
        dest_input = self.query_one("#dest", Input)
        current = dest_input.value.strip().strip('"')
        if not current or Path(current).name in (DEFAULT_SUBDIR, DEFAULT_COMPRESS_SUBDIR):
            target = DEFAULT_COMPRESS_SUBDIR if preset == "compress" else DEFAULT_SUBDIR
            dest_input.value = str(Path(source_text) / target)

    def _compression_summary(self) -> str:
        settings = _app(self).settings
        from ..ffmpeg import CODECS, default_workers
        from ..imageconvert import FORMATS

        codec = CODECS.get(settings.video_codec, {}).get("label", settings.video_codec)
        fmt = FORMATS.get(settings.photo_format, {}).get("label", settings.photo_format)
        workers = settings.video_workers or default_workers(settings.video_codec)
        retry = (
            f"подбор {settings.retry_steps}"
            if settings.retry_steps
            else "без подбора"
        )
        return (
            f"{codec} · q{settings.video_crf} · потоков: {workers} · "
            f"фото: {fmt} q{settings.photo_quality} · {retry}"
        )

    def _set_hint(self, text: str) -> None:
        self.query_one("#hint", Static).update(text)

    def _show_error(self, text: str) -> None:
        self.query_one("#hint", Static).update(f"[red]{text}[/red]")

    def _on_compression(self, values: dict | None) -> None:
        if not values:
            return
        app = _app(self)
        for key, value in values.items():
            setattr(app.settings, key, value)
        self.query_one("#compress-summary", Static).update(self._compression_summary())

    def action_codec(self) -> None:
        self.app.push_screen(CompressionScreen(_app(self).settings), self._on_compression)

    def action_get_ffmpeg(self) -> None:
        from .. import ffmpeg as ffmpeg_tools

        if ffmpeg_tools.is_ready():
            self._set_hint("[green]ffmpeg уже установлен[/green]")
            return
        self._set_hint("скачиваю ffmpeg, это ~115 МБ…")
        self.run_worker(self._download_ffmpeg, thread=True, exclusive=True)

    def _download_ffmpeg(self) -> None:
        from .. import ffmpeg as ffmpeg_tools

        try:
            def progress(done: int, total: int, message: str) -> None:
                if total and done % (4 * 1024 * 1024) < (1 << 20):
                    self.app.call_from_thread(
                        self._set_hint, f"скачиваю ffmpeg: {done * 100 // total}%"
                    )

            path = ffmpeg_tools.ensure_ffmpeg(progress)
            missing = [
                name for name, ok in ffmpeg_tools.available_encoders().items() if not ok
            ]
            text = f"[green]ffmpeg готов: {path}[/green]"
            if missing:
                text += f" · нет энкодеров: {', '.join(missing)}"
            self.app.call_from_thread(self._set_hint, text)
        except Exception as exc:
            self.app.call_from_thread(
                self._set_hint, f"[red]не удалось скачать ffmpeg: {exc}[/red]"
            )

    # ------------------------------------------------------------------
    def action_scan(self) -> None:
        try:
            settings = self._settings()
        except Exception as exc:
            self._show_error(f"Не получилось разобрать настройки: {exc}")
            return
        errors = settings.validate()
        if errors:
            self._show_error(" • ".join(errors))
            return
        if settings.compress_video:
            from .. import ffmpeg as ffmpeg_tools

            if not ffmpeg_tools.is_ready():
                self._show_error(
                    "Для сжатия нужен ffmpeg — нажми «Скачать ffmpeg»."
                )
                return
        _app(self).begin_scan(settings)

    def action_verify(self) -> None:
        """Сверить последний прогон с текущей папкой назначения."""
        try:
            settings = self._settings()
        except Exception as exc:
            self._show_error(f"Не получилось разобрать настройки: {exc}")
            return
        self.app.push_screen(VerifyScreen(settings.source, settings.dest))

    def action_devices(self) -> None:
        self.app.push_screen(DevicesScreen(), self._on_device)

    def _on_device(self, path: str | None) -> None:
        if not path:
            return
        self.query_one("#source", Input).value = path
        self.query_one("#dest", Input).value = str(Path(path) / DEFAULT_SUBDIR)
        self.query_one("#hint", Static).update(f"[green]Источник: {path}[/green]")
        self.query_one("#source", Input).focus()

    def action_quit(self) -> None:
        _app(self).action_quit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "scan":
            self.action_scan()
        elif button_id == "verify":
            self.action_verify()
        elif button_id == "devices":
            self.action_devices()
        elif button_id == "history":
            self.app.push_screen(HistoryScreen())
        elif button_id == "codec":
            self.action_codec()
        elif button_id == "ffmpeg":
            self.action_get_ffmpeg()
        elif button_id == "quit":
            _app(self).action_quit()


# ======================================================================
class CompressionScreen(ModalScreen[dict]):
    """Кодек и качество: параметры сжатия."""

    BINDINGS = [Binding("escape", "cancel", "Отмена")]

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.current = settings

    def compose(self) -> ComposeResult:
        from ..ffmpeg import CODECS, usable_encoders
        from ..imageconvert import FORMATS

        encoders = usable_encoders()
        codec_names = [name for name in CODECS if encoders.get(name, False)] or ["hevc"]
        selected = self.current.video_codec
        if selected not in codec_names:
            # Если есть рабочий GPU-энкодер, по умолчанию предлагаем его.
            selected = "hevc_amf" if "hevc_amf" in codec_names else codec_names[0]
        crf_value = self.current.video_crf
        if selected != self.current.video_codec:
            crf_value = CODECS[selected]["default"]
        with Vertical(id="dialog"):
            yield Static("Сжатие: кодек и качество", id="dialog-title")
            yield Label("Видеокодек (GPU кодирует в разы быстрее)")
            yield Select(
                [(CODECS[name]["label"], name) for name in codec_names],
                value=selected,
                allow_blank=False,
                id="codec",
            )
            yield Label("CRF/QP видео: меньше — лучше качество и больше файл")
            yield Input(value=str(crf_value), id="crf", type="integer")
            yield Label("Формат фотографий")
            yield Select(
                [(params["label"], name) for name, params in FORMATS.items()],
                value=self.current.photo_format,
                allow_blank=False,
                id="format",
            )
            yield Label("Качество фото (1–100)")
            yield Input(value=str(self.current.photo_quality), id="quality", type="integer")
            yield Label("Попыток подобрать сильнее, если файл не уменьшился (0 — сразу копия оригинала)")
            yield Input(value=str(self.current.retry_steps), id="retry", type="integer")
            yield Label("Параллельно файлов (0 = авто)")
            yield Input(value=str(self.current.video_workers), id="workers", type="integer")
            with Horizontal(id="dialog-buttons"):
                yield Button("Отмена", id="cancel", variant="error")
                yield Button("Сохранить", id="ok", variant="success")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "codec":
            return
        from ..ffmpeg import CODECS

        params = CODECS.get(str(event.value))
        if params:
            self.query_one("#crf", Input).value = str(params["default"])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "ok":
            self.dismiss(None)
            return
        try:
            crf = int(self.query_one("#crf", Input).value)
            quality = int(self.query_one("#quality", Input).value)
            retry = int(self.query_one("#retry", Input).value)
            workers = int(self.query_one("#workers", Input).value)
        except (TypeError, ValueError):
            return
        self.dismiss({
            "video_codec": self.query_one("#codec", Select).value,
            "video_crf": crf,
            "video_workers": max(0, workers),
            "photo_format": self.query_one("#format", Select).value,
            "photo_quality": quality,
            "retry_steps": max(0, min(6, retry)),
        })

    def action_cancel(self) -> None:
        self.dismiss(None)


# ======================================================================
#  Устройства
# ======================================================================
class DevicesScreen(Screen):
    """Внешние диски, SD-карты и MTP-устройства (iPhone/Android)."""

    BINDINGS = [
        Binding("escape", "back", "Назад"),
        Binding("r", "refresh", "Обновить"),
    ]

    def __init__(self, callback: Callable[[str | None], None] | None = None) -> None:
        super().__init__()
        self._callback = callback
        self._volumes: dict[str, object] = {}

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical(id="devices"):
            yield Static("Устройства и диски", id="title")
            yield DataTable(id="dev-table", zebra_stripes=True, cursor_type="row")
            with Horizontal(id="buttons"):
                yield Button("Взять как источник", variant="primary", id="use")
                yield Button("Импортировать в папку", id="import")
                yield Button("Обновить", id="refresh")
                yield Button("Проводник", id="explorer")
                yield Button("Назад", id="back")
            yield RichLog(id="dev-log", markup=False)
            yield Static(
                "iPhone подключается по MTP (без буквы диска): проводник Windows "
                "видит его как «Apple iPhone». Кнопка «Проводник» откроет «Этот компьютер» — "
                "скопируй DCIM в папку и укажи её как источник, либо используй импорт с диска.",
                id="note",
            )
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#dev-table", DataTable)
        table.add_column("Устройство", key="name", width=34)
        table.add_column("Тип", key="kind", width=14)
        table.add_column("Свободно", key="free", width=12)
        table.add_column("Всего", key="total", width=12)
        table.add_column("DCIM", key="dcim", width=6)
        self.action_refresh()

    # ------------------------------------------------------------------
    def action_refresh(self) -> None:
        table = self.query_one("#dev-table", DataTable)
        table.clear()
        self._volumes = {}

        for volume in list_volumes():
            key = f"vol:{volume.root}"
            self._volumes[key] = volume
            table.add_row(
                f"{volume.root} {volume.label}".strip(),
                volume.kind,
                human_size(volume.free),
                human_size(volume.total),
                "да" if volume.has_dcim else "—",
                key=key,
            )

        for device in list_portable_devices():
            key = f"mtp:{device.device_id}"
            self._volumes[key] = device
            table.add_row(device.name, "MTP · " + device.kind, "—", "—", "?", key=key)

        log = self.query_one("#dev-log", RichLog)
        log.write(f"[{_now()}] найдено томов: {len(list_volumes())}")

    def _selected_key(self) -> str | None:
        table = self.query_one("#dev-table", DataTable)
        if table.row_count == 0:
            return None
        try:
            row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        except Exception:
            return None
        return row_key.value if row_key is not None else None

    def _log(self, message: str) -> None:
        self.query_one("#dev-log", RichLog).write(f"[{_now()}] {message}")

    # ------------------------------------------------------------------
    def action_use(self) -> None:
        key = self._selected_key()
        if not key:
            self._log("сначала выбери устройство")
            return
        volume = self._volumes.get(key)
        if volume is None or not hasattr(volume, "root"):
            self._log("MTP-устройство не видно как папка — используй «Проводник»")
            return
        candidates = dcim_folders(volume.root)
        path = str(candidates[0]) if candidates else str(volume.root)
        if self._callback is not None:
            self._callback(path)
        self.app.pop_screen()

    def action_import(self) -> None:
        key = self._selected_key()
        if not key:
            self._log("сначала выбери том")
            return
        volume = self._volumes.get(key)
        if volume is None or not hasattr(volume, "root"):
            self._log("MTP-устройство нельзя импортировать напрямую")
            return
        self.run_worker(lambda: self._do_import(volume.root), thread=True, exclusive=True)

    def _do_import(self, root: Path) -> None:
        destination = Path(_app(self).settings.dest or Path.cwd()).parent / "_Incoming"

        def progress(done: int, total: int, name: str) -> None:
            if done % 25 == 0 or done == total:
                self.app.call_from_thread(
                    self._log, f"импорт {done}/{total}: {_short(name, 50)}"
                )

        try:
            result = import_device(root, destination, progress=progress)
        except Exception as exc:
            self.app.call_from_thread(self._log, f"ошибка импорта: {exc}")
            return
        self.app.call_from_thread(
            self._log,
            f"готово: скопировано {result['copied']} из {result['found']}, "
            f"ошибок {result['failed']} → {result['staging']}",
        )
        staging = str(result["staging"])
        if self._callback is not None:
            self.app.call_from_thread(lambda: self._callback(staging))

    def action_explorer(self) -> None:
        try:
            os.startfile("shell:MyComputerFolder")  # type: ignore[attr-defined]
        except Exception as exc:
            self._log(f"не удалось открыть проводник: {exc}")

    def action_back(self) -> None:
        if self._callback is not None:
            self._callback(None)
        self.app.pop_screen()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {
            "use": self.action_use,
            "import": self.action_import,
            "refresh": self.action_refresh,
            "explorer": self.action_explorer,
            "back": self.action_back,
        }
        handler = mapping.get(event.button.id or "")
        if handler is not None:
            handler()


# ======================================================================
#  Сканирование
# ======================================================================
class ScanScreen(Screen):
    """Обход папки и построение плана."""

    BINDINGS = [
        Binding("ctrl+q", "quit", "Выход"),
        Binding("escape", "back", "Назад"),
    ]

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings
        self._last_log = 0.0
        self._files_seen = 0

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical(id="scan"):
            yield Static(f"Сканирую: {self.settings.source}", id="title")
            yield ProgressBar(total=100, show_eta=False, id="bar")
            yield Static("готовлюсь…", id="status")
            yield RichLog(id="scan-log", markup=False, max_lines=400)
        yield Footer()

    def on_mount(self) -> None:
        self.run_worker(self._work, thread=True, exclusive=True)

    # ------------------------------------------------------------------
    def _progress(self, phase: str, done: int, total: int, message: str) -> None:
        labels = {
            "scan": "сканирование",
            "meta": "метаданные",
            "dup": "поиск дублей",
            "plan": "построение плана",
        }
        percent = 0 if not total else int(done * 100 / total)
        self.query_one("#bar", ProgressBar).update(total=100, progress=percent)
        self.query_one("#status", Static).update(
            f"{labels.get(phase, phase)}: {done}/{total} — {_short(message, 60)}"
        )
        now = time.time()
        if now - self._last_log > 0.4:
            self._last_log = now
            self.query_one("#scan-log", RichLog).write(
                f"[{_now()}] {labels.get(phase, phase)} {done}/{total} {_short(message, 50)}"
            )

    def _work(self) -> None:
        try:
            settings = self.settings
            counter = {"files": 0}

            def on_file(count: int) -> None:
                counter["files"] = count
                if count % 500 == 0:
                    self.app.call_from_thread(
                        self._progress, "scan", count, count, "файлов найдено"
                    )

            entries = list(
                walk(
                    settings.source,
                    exclude_dirs=(settings.dest,) if settings.dest else (),
                    follow_links=settings.follow_links,
                    include_hidden=settings.include_hidden,
                    on_file=on_file,
                )
            )
            self.app.call_from_thread(
                self._progress, "scan", len(entries), len(entries), "обход завершён"
            )
            completed = None
            if settings.reuse_completed:
                try:
                    completed = load_completed(settings.source, settings.dest)
                except Exception:
                    completed = None
            plan = build_plan(
                entries,
                settings,
                cache=_app(self).cache,
                completed=completed,
                progress=lambda phase, done, total, message: self.app.call_from_thread(
                    self._progress, phase, done, total, message
                ),
            )
            self.app.call_from_thread(self._done, plan)
        except Exception as exc:  # показываем ошибку, не роняя приложение
            self.app.call_from_thread(self._failed, f"{exc.__class__.__name__}: {exc}")

    def _done(self, plan: Plan) -> None:
        self.query_one("#status", Static).update("[green]план готов[/green]")
        _app(self).plan = plan
        self.app.switch_screen(ReviewScreen(plan))

    def _failed(self, message: str) -> None:
        self.query_one("#status", Static).update(
            f"[red]{message}[/red] — Esc, чтобы вернуться и поправить путь"
        )
        self.query_one("#scan-log", RichLog).write(f"ОШИБКА: {message}")
        self.app.notify(message, title="Ошибка сканирования", severity="error")

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_quit(self) -> None:
        _app(self).action_quit()


# ======================================================================
#  Ревью плана
# ======================================================================
class ReviewScreen(Screen):
    """Таблица плана: что куда, с сортировкой и фильтром."""

    BINDINGS = [
        Binding("s", "sort_size", "размер"),
        Binding("d", "sort_date", "дата"),
        Binding("n", "sort_name", "имя"),
        Binding("t", "sort_type", "тип"),
        Binding("r", "reverse", "реверс"),
        Binding("space", "toggle", "вкл/выкл"),
        Binding("a", "apply", "применить"),
        Binding("e", "export", "CSV"),
        Binding("h", "history", "история"),
        Binding("f7", "verify", "сверка"),
        Binding("escape", "back", "назад"),
    ]

    def __init__(self, plan: Plan) -> None:
        super().__init__()
        self.plan = plan
        self.sort_key = "date"
        self.reverse = False
        self.filter_text = ""
        self._visible: list[PlanItem] = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical(id="review"):
            yield Static(self.plan.summary_line(), id="summary")
            with Horizontal(id="tools"):
                yield Input(placeholder="фильтр: имя, папка, дата…", id="filter")
                yield Button("Применить (a)", variant="primary", id="apply")
                yield Button("Сверка (F7)", id="verify")
                yield Button("CSV (e)", id="export")
                yield Button("История (h)", id="history")
                yield Button("Назад", id="back")
            yield DataTable(id="table", zebra_stripes=True, cursor_type="row")
            yield Static("", id="details")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#table", DataTable)
        table.add_column("✓", key="inc", width=3)
        table.add_column("Тип", key="kind", width=8)
        table.add_column("Файл", key="name", width=30)
        table.add_column("Размер", key="size", width=9)
        table.add_column("Дата", key="date", width=17)
        table.add_column("Действие", key="action", width=26)
        table.add_column("Куда", key="dst", width=42)
        self._rebuild()
        table.focus()

    # ------------------------------------------------------------------
    def _match(self, item: PlanItem) -> bool:
        if not self.filter_text:
            return True
        needle = self.filter_text.casefold()
        haystack = " ".join(
            [item.name, str(item.src), str(item.dst or ""), item.date_text,
             item.date_source, item.reason, item.kind]
        ).casefold()
        return needle in haystack

    def _rows(self) -> list[PlanItem]:
        keys = {
            "size": lambda i: i.size,
            "date": lambda i: (i.date or datetime.min),
            "name": lambda i: i.name.casefold(),
            "type": lambda i: (i.kind, i.name.casefold()),
        }
        items = [item for item in self.plan.items if self._match(item)]
        items.sort(key=keys.get(self.sort_key, keys["date"]), reverse=self.reverse)
        return items

    def _rebuild(self) -> None:
        table = self.query_one("#table", DataTable)
        table.clear()
        rows = self._rows()
        self._visible = rows[:MAX_ROWS]
        for item in self._visible:
            marker = "✓" if item.included else "·"
            kind_label = {"video": "видео", "photo": "фото"}.get(item.kind, item.kind)
            table.add_row(
                marker,
                kind_label,
                _short(item.name, 38),
                human_size(item.size),
                item.date_text,
                item.action_text,
                _short(item.target_text, 60),
                key=str(item.seq),
            )
        shown = len(self._visible)
        suffix = ""
        if len(rows) > shown:
            suffix = f" · показано {shown} из {len(rows)}"
        order = {"size": "размер", "date": "дата", "name": "имя", "type": "тип"}.get(
            self.sort_key, self.sort_key
        )
        arrow = "↓" if self.reverse else "↑"
        self.query_one("#summary", Static).update(
            f"{self.plan.summary_line()} · сортировка: {order} {arrow}{suffix}"
        )

    def _selected_item(self) -> PlanItem | None:
        table = self.query_one("#table", DataTable)
        index = table.cursor_row
        if 0 <= index < len(self._visible):
            return self._visible[index]
        return None

    # ------------------------------------------------------------------
    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        item = self._selected_item()
        if item is None:
            return
        meta = item.meta
        lines = [f"[b]{item.name}[/b]  ({human_size(item.size)})"]
        lines.append(f"откуда: {item.src}")
        lines.append(f"куда:   {item.target_text}")
        lines.append(f"дата:   {item.date_text}  ({item.date_source or 'нет'})")
        if meta is not None:
            details = []
            if meta.camera:
                details.append(f"камера: {meta.camera}")
            if meta.width and meta.height:
                details.append(f"{meta.width}×{meta.height}")
            if meta.duration:
                details.append(f"{meta.duration:.1f} с")
            if meta.gps:
                details.append(f"GPS: {meta.gps[0]:.4f}, {meta.gps[1]:.4f}")
            if details:
                lines.append("  ".join(details))
        if item.transform:
            lines.append(f"[cyan]обработка: {item.transform_label}[/cyan]")
        if item.sidecars:
            lines.append(f"сайдкары: {len(item.sidecars)}")
        if item.warnings:
            lines.append("[yellow]" + "; ".join(item.warnings) + "[/yellow]")
        self.query_one("#details", Static).update("\n".join(lines))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter":
            self.filter_text = event.value.strip()
            self._rebuild()

    # ------------------------------------------------------------------
    def action_sort_size(self) -> None:
        self.sort_key = "size"
        self.reverse = True
        self._rebuild()

    def action_sort_date(self) -> None:
        self.sort_key = "date"
        self.reverse = False
        self._rebuild()

    def action_sort_name(self) -> None:
        self.sort_key = "name"
        self.reverse = False
        self._rebuild()

    def action_sort_type(self) -> None:
        self.sort_key = "type"
        self.reverse = False
        self._rebuild()

    def action_reverse(self) -> None:
        self.reverse = not self.reverse
        self._rebuild()

    def action_toggle(self) -> None:
        item = self._selected_item()
        if item is None:
            return
        item.included = not item.included
        try:
            self.query_one("#table", DataTable).update_cell(
                str(item.seq), "inc", "✓" if item.included else "·"
            )
        except Exception:
            self._rebuild()
        self.query_one("#summary", Static).update(self.plan.summary_line())

    def action_export(self) -> None:
        target = state_root() / "exports" / f"plan_{self.plan.run_id}.csv"
        try:
            export_csv(self.plan, target)
            self.app.notify(f"план сохранён: {target}", title="CSV")
        except Exception as exc:
            self.app.notify(f"не удалось сохранить: {exc}", severity="error")

    def action_apply(self) -> None:
        if not self.plan.included():
            self.app.notify("нет операций для применения", severity="warning")
            return
        self.app.push_screen(ConfirmApply(self.plan), self._confirmed)

    def _confirmed(self, confirmed: bool | None) -> None:
        if confirmed:
            self.app.push_screen(ApplyScreen(self.plan))

    def action_history(self) -> None:
        self.app.push_screen(HistoryScreen())

    def action_verify(self) -> None:
        self.app.push_screen(
            VerifyScreen(
                self.plan.settings.source,
                self.plan.settings.dest or self.plan.settings.source,
            )
        )

    def action_back(self) -> None:
        self.app.pop_screen()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {
            "apply": self.action_apply,
            "export": self.action_export,
            "history": self.action_history,
            "verify": self.action_verify,
            "back": self.action_back,
        }
        handler = mapping.get(event.button.id or "")
        if handler is not None:
            handler()


class ConfirmApply(ModalScreen[bool]):
    """Подтверждение применения плана."""

    BINDINGS = [Binding("escape", "cancel", "Отмена")]

    def __init__(self, plan: Plan) -> None:
        super().__init__()
        self.plan = plan

    def compose(self) -> ComposeResult:
        totals = self.plan.totals()
        mode = "Копирование" if self.plan.settings.mode == "copy" else "ПЕРЕНОС"
        body = (
            f"{mode}\n\n"
            f"Файлов: {len(self.plan.included())}\n"
            f"Объём: {human_size(totals['bytes'])}\n"
            f"Дублей в карантин: {totals['quarantine']}\n\n"
            f"Из: {self.plan.settings.source}\n"
            f"В:  {self.plan.settings.dest}\n\n"
        )
        if self.plan.settings.mode == "move":
            body += "Внимание: оригиналы будут перемещены (откат доступен в истории)."
        else:
            body += "Оригиналы останутся на месте."
        with Vertical(id="dialog"):
            yield Static("Применить план?", id="dialog-title")
            yield Static(body, id="dialog-body")
            with Horizontal(id="dialog-buttons"):
                yield Button("Отмена", id="cancel", variant="error")
                yield Button("Применить", id="ok", variant="success")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "ok")

    def action_cancel(self) -> None:
        self.dismiss(False)


# ======================================================================
#  Применение
# ======================================================================
class ApplyScreen(Screen):
    """Выполнение плана с прогрессом и логом."""

    BINDINGS = [Binding("ctrl+q", "quit", "Выход")]

    def __init__(self, plan: Plan) -> None:
        super().__init__()
        self.plan = plan
        self._log_path = state_root() / "logs" / f"{plan.run_id}.log"
        self._report = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical(id="apply"):
            yield Static(f"Применяю план {self.plan.run_id}", id="title")
            yield ProgressBar(total=100, show_eta=False, id="bar")
            yield Static("старт…", id="status")
            yield RichLog(id="apply-log", markup=False, max_lines=600)
            yield Static("", id="report")
            yield Static(
                "Ctrl+C дважды — остановить кодирование и выйти. "
                "Ctrl+Q — выйти сразу.",
                id="note",
            )
            with Horizontal(id="buttons"):
                yield Button("Проверить файлы", id="verify", disabled=True)
                yield Button("История / откат", id="history", disabled=True)
                yield Button("Новая сортировка", id="again", disabled=True)
                yield Button("Выход", id="quit", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self.run_worker(self._work, thread=True, exclusive=True)

    # ------------------------------------------------------------------
    def _write_file_log(self, line: str) -> None:
        try:
            with open(self._log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    def _progress(self, index: int, total: int, item: PlanItem, text: str = "") -> None:
        percent = 0 if not total else int(index * 100 / total)
        self.query_one("#bar", ProgressBar).update(total=100, progress=percent)
        self.query_one("#status", Static).update(
            f"{index}/{total} — {text or item.action_text}: {_short(item.name, 40)}"
        )
        if index % 10 == 0 or index == total:
            self.query_one("#apply-log", RichLog).write(
                f"[{index}/{total}] {item.action_text}: "
                f"{_short(str(item.src), 50)} → {_short(str(item.dst or ''), 50)}"
            )

    def _work(self) -> None:
        app = _app(self)
        try:
            with ProcessLock(state_root() / "locks" / f"{self.plan.run_id}.lock"):
                with Journal(self.plan.run_id) as journal:
                    executor = Executor(
                        self.plan,
                        journal,
                        progress=lambda index, total, item, text: self.app.call_from_thread(
                            self._progress, index, total, item, text
                        ),
                    )
                    app.active_executor = executor
                    report = executor.run()
            self.app.call_from_thread(self._done, report)
        except LockError as exc:
            self.app.call_from_thread(self._failed, str(exc))
        except Exception as exc:
            self.app.call_from_thread(self._failed, f"{exc.__class__.__name__}: {exc}")
        finally:
            if app.active_executor is not None:
                app.active_executor = None

    def _done(self, report) -> None:
        self._report = report
        self.query_one("#bar", ProgressBar).update(total=100, progress=100)
        self.query_one("#status", Static).update("[green]готово[/green]")
        text = [
            f"[b]{report.summary_text()}[/b]",
            f"журнал: {report.run_dir}",
        ]
        if report.uncompressed:
            text.append(
                "«без сжатия» — ни одна попытка не дала выигрыша, "
                "скопирован оригинал"
            )
        if report.errors:
            text.append(f"[red]ошибки ({len(report.errors)}):[/red]")
            for src, error in report.errors[:8]:
                text.append(f"  • {_short(src, 60)}: {_short(error, 80)}")
        self.query_one("#report", Static).update("\n".join(text))
        self._write_file_log("=== " + report.summary_text() + " ===")
        for child in self.query("#buttons Button"):
            child.disabled = False
        self.query_one("#history", Button).focus()

    def _failed(self, message: str) -> None:
        self.query_one("#status", Static).update(f"[red]{message}[/red]")
        self.query_one("#apply-log", RichLog).write(f"ОШИБКА: {message}")
        for child in self.query("#buttons Button"):
            child.disabled = False

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "verify":
            self.app.push_screen(
                VerifyScreen(self.plan.settings.source, self.plan.settings.dest)
            )
        elif button_id == "history":
            self.app.push_screen(HistoryScreen())
        elif button_id == "again":
            self.app.pop_screen()
            self.app.pop_screen()
        elif button_id == "quit":
            _app(self).action_quit()

    def action_quit(self) -> None:
        _app(self).action_quit()


# ======================================================================
#  История и откат
# ======================================================================
class HistoryScreen(Screen):
    """Список прогонов и откат выбранного."""

    BINDINGS = [
        Binding("escape", "back", "Назад"),
        Binding("r", "refresh", "Обновить"),
        Binding("u", "undo", "Откатить"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._runs = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical(id="history"):
            yield Static("История прогонов", id="title")
            yield DataTable(id="runs", zebra_stripes=True, cursor_type="row")
            with Horizontal(id="buttons"):
                yield Button("Откатить выбранный", variant="error", id="undo")
                yield Button("Показать журнал", id="showlog")
                yield Button("Обновить", id="refresh")
                yield Button("Назад", id="back")
            yield RichLog(id="history-log", markup=False, max_lines=300)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#runs", DataTable)
        table.add_column("Прогон", key="id", width=14)
        table.add_column("Когда", key="when", width=20)
        table.add_column("Режим", key="mode", width=10)
        table.add_column("Файлов", key="count", width=8)
        table.add_column("Статус", key="status", width=14)
        table.add_column("Источник", key="source", width=50)
        self.action_refresh()

    def action_refresh(self) -> None:
        table = self.query_one("#runs", DataTable)
        table.clear()
        self._runs = list_runs()
        for info in self._runs:
            when = (
                datetime.fromtimestamp(info.started).strftime("%Y-%m-%d %H:%M")
                if info.started else "—"
            )
            table.add_row(
                info.run_id,
                when,
                "перенос" if info.mode == "move" else "копия",
                str(info.operations),
                info.status,
                _short(info.source, 60),
                key=info.run_id,
            )
        self.query_one("#history-log", RichLog).write(
            f"[{_now()}] прогонов: {len(self._runs)}"
        )

    def _selected_run(self):
        table = self.query_one("#runs", DataTable)
        if table.row_count == 0:
            return None
        try:
            key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        except Exception:
            return None
        run_id = key.value if key is not None else None
        return next((r for r in self._runs if r.run_id == run_id), None)

    def action_show_log(self) -> None:
        run = self._selected_run()
        if run is None:
            return
        log = self.query_one("#history-log", RichLog)
        result = run.path / "result.json"
        if result.exists():
            log.write(_short(result.read_text(encoding="utf-8", errors="ignore"), 3000))
        else:
            log.write("нет result.json — прогон не завершён")

    def action_undo(self) -> None:
        run = self._selected_run()
        if run is None:
            return
        allowed, reason = can_undo(run.path)
        if not allowed:
            self.query_one("#history-log", RichLog).write(f"откат невозможен: {reason}")
            return
        self.app.push_screen(ConfirmUndo(run), self._undo_confirmed)

    def _undo_confirmed(self, confirmed: bool | None) -> None:
        if not confirmed:
            return
        run = self._selected_run()
        if run is None:
            return
        self.query_one("#history-log", RichLog).write(f"откатываю {run.run_id}…")
        self.run_worker(lambda: self._do_undo(run), thread=True, exclusive=True)

    def _log(self, message: str) -> None:
        self.query_one("#history-log", RichLog).write(message)

    def _do_undo(self, run) -> None:
        def progress(done: int, total: int, name: str) -> None:
            if done % 20 == 0 or done == total:
                self.app.call_from_thread(
                    self._log, f"откат {done}/{total}: {_short(name, 50)}"
                )

        try:
            result = undo_run(run.path, progress=progress)
        except Exception as exc:
            self.app.call_from_thread(self._log, f"ошибка отката: {exc}")
            return
        self.app.call_from_thread(self._log, result.summary_text())
        self.app.call_from_thread(self.action_refresh)

    def action_back(self) -> None:
        self.app.pop_screen()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {
            "undo": self.action_undo,
            "showlog": self.action_show_log,
            "refresh": self.action_refresh,
            "back": self.action_back,
        }
        handler = mapping.get(event.button.id or "")
        if handler is not None:
            handler()


class ConfirmUndo(ModalScreen[bool]):
    """Подтверждение отката."""

    BINDINGS = [Binding("escape", "cancel", "Отмена")]

    def __init__(self, run) -> None:
        super().__init__()
        self.run = run

    def compose(self) -> ComposeResult:
        body = (
            f"Прогон: {self.run.run_id}\n"
            f"Операций: {self.run.operations}\n"
            f"Источник: {self.run.source}\n\n"
            "Копии будут удалены, переносы — возвращены на исходное место."
        )
        with Vertical(id="dialog"):
            yield Static("Откатить прогон?", id="dialog-title")
            yield Static(body, id="dialog-body")
            with Horizontal(id="dialog-buttons"):
                yield Button("Отмена", id="cancel", variant="error")
                yield Button("Откатить", id="ok", variant="success")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "ok")

    def action_cancel(self) -> None:
        self.dismiss(False)


# ======================================================================
#  Сверка результата
# ======================================================================
_STATUS_LABELS = {
    "missing": "НЕТ В ПАПКЕ",
    "duplicate-uncovered": "ДУБЛИКАТ БЕЗ КОПИИ",
    "bad": "БИТЫЙ ХЕШ",
}


class VerifyScreen(Screen):
    """Всё ли из старой папки есть в новой; восстановление недостающего."""

    BINDINGS = [
        Binding("escape", "back", "Назад"),
        Binding("f", "fix", "Восстановить"),
        Binding("r", "refresh", "Обновить"),
    ]

    def __init__(self, source: Path, dest: Path) -> None:
        super().__init__()
        self.source = source
        self.dest = dest
        self._report = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical(id="verify"):
            yield Static("Сверка: что из источника уже есть в новой папке", id="title")
            yield Static("ищу последний прогон для этих папок…", id="verify-summary")
            yield DataTable(id="verify-table", zebra_stripes=True, cursor_type="row")
            with Horizontal(id="buttons"):
                yield Button(
                    "Восстановить недостающее", variant="success", id="fix",
                    disabled=True,
                )
                yield Button("Обновить", id="refresh")
                yield Button("Назад", id="back")
            yield RichLog(id="verify-log", markup=False, max_lines=300)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#verify-table", DataTable)
        table.add_column("Статус", key="status", width=18)
        table.add_column("Тип", key="kind", width=8)
        table.add_column("Размер", key="size", width=10)
        table.add_column("Файл", key="name", width=55)
        table.add_column("Куда", key="dst", width=45)
        self.action_refresh()

    def action_refresh(self) -> None:
        self.query_one("#verify-summary", Static).update("проверяю…")
        self.run_worker(self._check, thread=True, exclusive=True)

    def _check(self) -> None:
        try:
            try:
                report = verify_run(source=self.source, dest=self.dest)
            except LookupError:
                # Папку назначения могли ещё не вписать — берём последний
                # прогон для этого источника: у него свой dest.
                report = verify_run(source=self.source)
        except LookupError as exc:
            self.app.call_from_thread(self._failed, str(exc))
            return
        except Exception as exc:
            self.app.call_from_thread(
                self._failed, f"{exc.__class__.__name__}: {exc}"
            )
            return
        self.app.call_from_thread(self._loaded, report)

    def _loaded(self, report) -> None:
        self._report = report
        text = report.summary_line()
        if report.problem_count() == 0:
            text = f"[green]{text} — всё на месте[/green]"
        else:
            text = (
                f"[yellow]{text}[/yellow] — не удаляй старую папку, "
                "пока не восстановишь"
            )
        self.query_one("#verify-summary", Static).update(text)

        table = self.query_one("#verify-table", DataTable)
        table.clear()
        rows = 0
        for item in report.items:
            label = _STATUS_LABELS.get(item.status)
            if label is None:
                continue
            table.add_row(
                label,
                item.kind,
                human_size(item.size),
                _short(item.name, 60),
                _short(item.dst or "", 50),
            )
            rows += 1
        for path, kind, size in report.unplanned:
            table.add_row(
                "ВНЕ ПЛАНА", kind, human_size(size), _short(path.name, 60), "_Other"
            )
            rows += 1
        if rows == 0:
            table.add_row("всё на месте", "", "", "", "")

        self.query_one("#fix", Button).disabled = report.problem_count() == 0
        self.query_one("#verify-log", RichLog).write(
            f"[{_now()}] прогон {report.run_id}: {report.summary_line()}"
        )

    def _failed(self, message: str) -> None:
        self.query_one("#verify-summary", Static).update(f"[red]{message}[/red]")
        self.query_one("#fix", Button).disabled = True

    def action_fix(self) -> None:
        if self._report is None:
            return
        if self._report.problem_count() == 0:
            self.app.notify("Нечего восстанавливать", severity="information")
            return
        self.query_one("#fix", Button).disabled = True
        self.query_one("#verify-log", RichLog).write("восстанавливаю недостающее…")
        self.run_worker(self._fix, thread=True, exclusive=True)

    def _fix(self) -> None:
        try:
            result = fix_report(self._report)
        except Exception as exc:
            self.app.call_from_thread(
                self._fix_failed, f"{exc.__class__.__name__}: {exc}"
            )
            return
        self.app.call_from_thread(self._fixed, result)

    def _fixed(self, result) -> None:
        log = self.query_one("#verify-log", RichLog)
        log.write(f"[{_now()}] {result.summary_text()}")
        for src, error in result.errors[:5]:
            log.write(f"ошибка: {src}: {_short(error, 120)}")
        self.app.notify(result.summary_text(), title="Восстановление")
        self.action_refresh()

    def _fix_failed(self, message: str) -> None:
        self.query_one("#verify-log", RichLog).write(f"ОШИБКА: {message}")
        self.app.notify(message, severity="error")
        self.query_one("#fix", Button).disabled = False

    def action_back(self) -> None:
        self.app.pop_screen()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {
            "fix": self.action_fix,
            "refresh": self.action_refresh,
            "back": self.action_back,
        }
        handler = mapping.get(event.button.id or "")
        if handler is not None:
            handler()
