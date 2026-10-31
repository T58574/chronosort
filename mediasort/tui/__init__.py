"""TUI-запуск."""

from __future__ import annotations

from pathlib import Path


def run_tui(start_path: str | Path | None = None) -> None:
    from .app import MediaSorterApp

    MediaSorterApp(start_path=start_path).run()
