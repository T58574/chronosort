"""Кэш метаданных и хэшей в SQLite: повторные сканы не перечитывают файлы."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path

from .meta import MediaMeta

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta_cache (
    path     TEXT PRIMARY KEY,
    size     INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    kind     TEXT,
    payload  TEXT NOT NULL,
    created  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS hash_cache (
    path     TEXT PRIMARY KEY,
    size     INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    partial  TEXT,
    full     TEXT,
    created  REAL NOT NULL
);
"""


class Cache:
    """Потокобезопасный кэш на одном соединении."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        except (OSError, sqlite3.Error):
            # Нет прав на каталог — работаем в памяти, просто без кэша на диск.
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- метаданные -----------------------------------------------------
    def get_meta(self, path: Path, size: int, mtime_ns: int) -> MediaMeta | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM meta_cache WHERE path=? AND size=? AND mtime_ns=?",
                (str(path), size, mtime_ns),
            ).fetchone()
        if not row:
            return None
        try:
            return MediaMeta.from_dict(json.loads(row[0]))
        except (ValueError, TypeError):
            return None

    def put_meta(self, path: Path, size: int, mtime_ns: int, kind: str, meta: MediaMeta) -> None:
        import time

        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta_cache(path,size,mtime_ns,kind,payload,created)"
                " VALUES(?,?,?,?,?,?)",
                (str(path), size, mtime_ns, kind, json.dumps(meta.to_dict()), time.time()),
            )
            self._conn.commit()

    # -- хэши -----------------------------------------------------------
    def get_hashes(self, path: Path, size: int, mtime_ns: int) -> tuple[str | None, str | None] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT partial, full FROM hash_cache WHERE path=? AND size=? AND mtime_ns=?",
                (str(path), size, mtime_ns),
            ).fetchone()
        return (row[0], row[1]) if row else None

    def put_hashes(
        self, path: Path, size: int, mtime_ns: int,
        partial: str | None, full: str | None,
    ) -> None:
        import time

        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO hash_cache(path,size,mtime_ns,partial,full,created)"
                " VALUES(?,?,?,?,?,?)",
                (str(path), size, mtime_ns, partial, full, time.time()),
            )
            self._conn.commit()

    def stats(self) -> dict[str, int]:
        with self._lock:
            meta = self._conn.execute("SELECT COUNT(*) FROM meta_cache").fetchone()[0]
            hashes = self._conn.execute("SELECT COUNT(*) FROM hash_cache").fetchone()[0]
        return {"meta": int(meta), "hashes": int(hashes)}

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "Cache":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def mtime_ns(path: str | Path) -> int:
    return os.stat(path).st_mtime_ns
