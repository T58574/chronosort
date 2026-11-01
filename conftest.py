"""Общие настройки тестов: корень проекта в sys.path и изоляция состояния.

Тесты не должны писать в настоящий каталог состояния (журналы, настройки,
кэш): иначе запуск тестов в песочнице подменяет пользовательские настройки
путями из временных папок pytest.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    from mediasort import config

    root = tmp_path / "_state"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "_STATE_ROOT", root)
