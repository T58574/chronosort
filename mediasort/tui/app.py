"""Textual-приложение MediaSorter."""

from __future__ import annotations

import time
from pathlib import Path

from textual.app import App
from textual.binding import Binding

from .. import ffmpeg as ffmpeg_tools
from ..config import DEFAULT_SUBDIR, Settings, state_root
from ..db import Cache


class MediaSorterApp(App):
    """Главное приложение: держит настройки, кэш и текущий план."""

    TITLE = "MediaSorter"
    SUB_TITLE = "безопасная сортировка фото и видео"

    #: Ctrl+C дважды — выход; Ctrl+Q — сразу.
    BINDINGS = [
        Binding("ctrl+c", "interrupt", "Прервать / выход", show=False, priority=True),
        Binding("ctrl+q", "quit", "Выход", priority=True),
    ]

    #: Сколько секунд считается «двойное» нажатие.
    INTERRUPT_WINDOW = 2.0

    CSS = """
    Screen { background: $surface; }
    #title { padding: 1 2 0 2; text-style: bold; color: $accent; }
    #setup, #devices, #scan, #review, #apply, #history { padding: 0 1; }
    Input { margin: 0 0 1 0; }
    #setup Select { margin: 0 0 1 0; }
    #buttons { height: auto; padding: 1 0; }
    #buttons Button { margin-right: 1; }
    #mode-row, #compress-row, #photo-row { height: auto; }
    #compress-info { height: auto; }
    #compress-info Static { width: 1fr; content-align: left middle; }
    #compress-info Button { margin-left: 1; }
    #tools Input { width: 1fr; }
    #summary { padding: 0 1; background: $boost; }
    #table, #dev-table, #runs { height: 1fr; }
    #details { height: 7; padding: 0 1; border-top: solid $primary; }
    #note { color: $text; padding: 1 2; }
    #bar { margin: 1 0; }
    #status { padding: 0 1; }
    #report { padding: 1 0 0 1; }
    #dev-log, #history-log { height: 8; border-top: solid $primary; }
    ModalScreen { align: center middle; }
    #dialog {
        width: 92; height: auto; padding: 2 3;
        background: $panel; border: thick $accent;
    }
    #dialog-title { text-style: bold; padding-bottom: 1; }
    #dialog-body { padding-bottom: 1; }
    #dialog-buttons { height: auto; padding-top: 1; }
    #dialog-buttons Button { margin-right: 1; }
    """

    def __init__(self, start_path: str | Path | None = None) -> None:
        super().__init__()
        base = Path(start_path).expanduser().absolute() if start_path else Path.cwd()
        if not base.exists():
            base = Path.cwd()
        self.settings = Settings(source=base, dest=base / DEFAULT_SUBDIR)
        self.plan = None
        self.cache = Cache(state_root() / "index.db")
        #: Текущий исполнитель — чтобы остановить его при выходе.
        self.active_executor = None
        self._last_interrupt = 0.0

    def on_mount(self) -> None:
        from .screens import SetupScreen

        self.push_screen(SetupScreen())

    def on_unmount(self) -> None:
        self.shutdown_workers()
        try:
            self.cache.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    def shutdown_workers(self) -> None:
        """Остановить кодирование и погасить все дочерние ffmpeg."""
        executor = self.active_executor
        if executor is not None:
            try:
                executor.stop()
            except Exception:
                pass
            self.active_executor = None
        try:
            ffmpeg_tools.terminate_all()
        except Exception:
            pass

    def action_quit(self) -> None:
        self.shutdown_workers()
        self.exit()

    def action_interrupt(self) -> None:
        """Ctrl+C: первый раз — предупреждение, второй — выход."""
        now = time.monotonic()
        if now - self._last_interrupt <= self.INTERRUPT_WINDOW:
            self.action_quit()
            return
        self._last_interrupt = now
        running = self.active_executor is not None
        hint = (
            "Идёт кодирование. Нажми Ctrl+C ещё раз, чтобы остановить и выйти."
            if running
            else "Нажми Ctrl+C ещё раз, чтобы выйти."
        )
        try:
            self.notify(hint, title="Выход", timeout=self.INTERRUPT_WINDOW)
        except Exception:
            pass

    # ------------------------------------------------------------------
    def begin_scan(self, settings: Settings) -> None:
        from .screens import ScanScreen

        self.settings = settings
        self.push_screen(ScanScreen(settings))
