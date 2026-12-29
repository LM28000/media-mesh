"""État local de l'agent (SQLite) : identifiants, index des fichiers, cache ffprobe et SHA-256."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

FILES_COLUMNS = {"rel_path", "source_id", "abs_path", "size_bytes", "mtime", "quick_hash", "sha256", "summary"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    rel_path    TEXT PRIMARY KEY,
    source_id   TEXT NOT NULL UNIQUE,
    abs_path    TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL,
    mtime       INTEGER NOT NULL,
    quick_hash  TEXT NOT NULL,
    sha256      TEXT,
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
        existing = {r["name"] for r in self._conn.execute("PRAGMA table_info(files)")}
        if existing and existing != FILES_COLUMNS:
            # L'index n'est qu'un cache : on le reconstruit au prochain scan plutôt que de le migrer.
            self._conn.execute("DROP TABLE files")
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

    def by_source_id(self, source_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM files WHERE source_id = ?", (source_id,)).fetchone()

    def set_sha256(self, source_id: str, size_bytes: int, mtime: int, sha256: str) -> bool:
        """Enregistre l'empreinte si le fichier n'a pas changé entre-temps."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE files SET sha256 = ? WHERE source_id = ? AND size_bytes = ? AND mtime = ?",
                (sha256, source_id, size_bytes, mtime),
            )
        return cur.rowcount == 1

    def replace_index(self, rows: list[dict]) -> None:
        """Remplace l'index local par le résultat d'un scan complet."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM files")
                self._conn.executemany(
                    "INSERT INTO files(rel_path, source_id, abs_path, size_bytes, mtime, quick_hash, sha256, summary) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            r["rel_path"],
                            r["source_id"],
                            r["abs_path"],
                            r["size_bytes"],
                            r["mtime"],
                            r["quick_hash"],
                            r.get("sha256"),
                            json.dumps(r["summary"]),
                        )
                        for r in rows
                    ],
                )
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
