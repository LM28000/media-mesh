"""Rapprochement œuvre / élément / fichier et déduplication."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
import uuid

from .db import now

# Espace de noms fixe : l'agent calcule le même identifiant de source de son côté.
SOURCE_NAMESPACE = uuid.UUID("6f1c2a4e-8d3b-4f5a-9c7e-2b1d0e9f8a71")


def source_id(node_id: str, rel_path: str) -> str:
    return str(uuid.uuid5(SOURCE_NAMESPACE, f"{node_id}:{rel_path}"))


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = text.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def match_key(kind: str, title: str, year: int | None) -> str:
    return f"{kind}|{normalize(title)}|{year or ''}"


def search_text(*parts: str | None) -> str:
    return " ".join(normalize(p) for p in parts if p)


def resolve_title(conn: sqlite3.Connection, kind: str, title: str, year: int | None, tmdb_id: int | None) -> str:
    """Retrouve ou crée l'œuvre correspondant à un fichier."""
    key = match_key(kind, title, year)
    if tmdb_id is not None:
        row = conn.execute("SELECT id FROM titles WHERE kind = ? AND tmdb_id = ?", (kind, tmdb_id)).fetchone()
        if row:
            conn.execute("INSERT OR IGNORE INTO title_aliases(match_key, title_id) VALUES (?, ?)", (key, row["id"]))
            return row["id"]
    row = conn.execute("SELECT title_id FROM title_aliases WHERE match_key = ?", (key,)).fetchone()
    if row:
        if tmdb_id is not None:
            # L'œuvre trouvée par son nom n'a peut-être pas encore d'identifiant TMDB : on le lui donne.
            conn.execute(
                "UPDATE titles SET tmdb_id = ?, tmdb_checked_at = NULL WHERE id = ? AND tmdb_id IS NULL",
                (tmdb_id, row["title_id"]),
            )
        return row["title_id"]
    new_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO titles(id, kind, tmdb_id, title, year, search_text, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (new_id, kind, tmdb_id, title, year, search_text(title), now()),
    )
    conn.execute("INSERT INTO title_aliases(match_key, title_id) VALUES (?, ?)", (key, new_id))
    return new_id


def resolve_item(
    conn: sqlite3.Connection,
    title_id: str,
    season: int | None,
    episode: int | None,
    duration_sec: int | None,
) -> str:
    row = conn.execute(
        "SELECT id, duration_sec FROM items WHERE title_id = ? "
        "AND IFNULL(season_number, -1) = IFNULL(?, -1) AND IFNULL(episode_number, -1) = IFNULL(?, -1)",
        (title_id, season, episode),
    ).fetchone()
    if row:
        if row["duration_sec"] is None and duration_sec:
            conn.execute("UPDATE items SET duration_sec = ? WHERE id = ?", (duration_sec, row["id"]))
        return row["id"]
    new_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO items(id, title_id, season_number, episode_number, duration_sec) VALUES (?, ?, ?, ?, ?)",
        (new_id, title_id, season, episode, duration_sec),
    )
    if season is not None:
        # Nouvel épisode d'une série déjà identifiée : relancer l'enrichissement pour son titre.
        conn.execute("UPDATE titles SET tmdb_checked_at = NULL WHERE id = ? AND tmdb_id IS NOT NULL", (title_id,))
    return new_id


def merge_titles(conn: sqlite3.Connection, src_id: str, dst_id: str) -> None:
    """Fusionne l'œuvre src dans dst (même œuvre trouvée sous deux noms). À appeler dans une transaction."""
    if src_id == dst_id:
        return
    for item in conn.execute("SELECT * FROM items WHERE title_id = ?", (src_id,)).fetchall():
        target = conn.execute(
            "SELECT id FROM items WHERE title_id = ? "
            "AND IFNULL(season_number, -1) = IFNULL(?, -1) AND IFNULL(episode_number, -1) = IFNULL(?, -1)",
            (dst_id, item["season_number"], item["episode_number"]),
        ).fetchone()
        if target is None:
            conn.execute("UPDATE items SET title_id = ? WHERE id = ?", (dst_id, item["id"]))
            continue
        conn.execute("UPDATE sources SET item_id = ? WHERE item_id = ?", (target["id"], item["id"]))
        conn.execute(
            "INSERT OR IGNORE INTO watch_progress(user_id, item_id, position_sec, completed, updated_at) "
            "SELECT user_id, ?, position_sec, completed, updated_at FROM watch_progress WHERE item_id = ?",
            (target["id"], item["id"]),
        )
        conn.execute("DELETE FROM items WHERE id = ?", (item["id"],))
    conn.execute("UPDATE title_aliases SET title_id = ? WHERE title_id = ?", (dst_id, src_id))
    conn.execute("DELETE FROM titles WHERE id = ?", (src_id,))


def resolution_label(width: int | None, height: int | None) -> str | None:
    if not width and not height:
        return None
    w, h = width or 0, height or 0
    if w >= 3400 or h >= 2000:
        return "2160p"
    if w >= 1800 or h >= 1000:
        return "1080p"
    if w >= 1200 or h >= 700:
        return "720p"
    return f"{h}p" if h else None
