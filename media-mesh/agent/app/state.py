"""État local de l'agent (SQLite) : identifiants, index des fichiers, cache ffprobe."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    rel_path    TEXT PRIMARY KEY,
    abs_path    TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL,
    mtime       INTEGER NOT NULL,
    quick_hash  TEXT NOT NULL,
    summary     TEXT NOT NULL
);
"""


class State:
    def __init__(self, state_dir: str):
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(Path(state_dir) / "agent.db", check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)

    def get(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)", (key, value))

    def cached_file(self, rel_path: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM files WHERE rel_path = ?", (rel_path,)).fetchone()

    def replace_index(self, rows: list[dict]) -> None:
        """Remplace l'index local par le résultat d'un scan complet."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM files")
                self._conn.executemany(
                    "INSERT INTO files(rel_path, abs_path, size_bytes, mtime, quick_hash, summary) VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (r["rel_path"], r["abs_path"], r["size_bytes"], r["mtime"], r["quick_hash"], json.dumps(r["summary"]))
                        for r in rows
                    ],
                )
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
