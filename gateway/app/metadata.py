"""Enrichissement TMDB en arrière-plan (actif seulement si TMDB_API_KEY est défini).

Recherche l'œuvre, remplit identifiant, titre localisé, résumé, affiche et titres d'épisodes.
Si l'identifiant TMDB trouvé appartient déjà à une autre œuvre, les deux sont fusionnées :
c'est ce qui déduplique « Big Buck Bunny (2008) » et « Big.Buck.Bunny.1080p ».
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3

import httpx

from .config import get_settings
from .db import connect, now, transaction
from .library import merge_titles, search_text

log = logging.getLogger("mesh.metadata")
RECHECK_UNMATCHED_SEC = 7 * 86400


def _client() -> httpx.AsyncClient:
    s = get_settings()
    key = s.tmdb_api_key or ""
    # Jeton v4 (JWT, commence par « eyJ ») en en-tête, clé v3 en paramètre.
    headers, params = ({"Authorization": f"Bearer {key}"}, {}) if key.startswith("eyJ") else ({}, {"api_key": key})
    return httpx.AsyncClient(
        base_url="https://api.themoviedb.org/3",
        headers=headers,
        params={**params, "language": s.tmdb_language},
        timeout=10,
    )


def _pending(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT id, kind, tmdb_id, title, year FROM titles
        WHERE tmdb_checked_at IS NULL OR (tmdb_id IS NULL AND tmdb_checked_at < ?)
        ORDER BY created_at LIMIT ?
        """,
        (now() - RECHECK_UNMATCHED_SEC, limit),
    ).fetchall()


async def _search(client: httpx.AsyncClient, kind: str, title: str, year: int | None) -> dict | None:
    path, year_param = ("/search/movie", "year") if kind == "movie" else ("/search/tv", "first_air_date_year")
    attempts = [{"query": title, year_param: year}, {"query": title}] if year else [{"query": title}]
    for params in attempts:
        r = await client.get(path, params=params)
        r.raise_for_status()
        results = r.json().get("results") or []
        if results:
            return results[0]
    return None


async def _details(client: httpx.AsyncClient, kind: str, tmdb_id: int) -> dict | None:
    r = await client.get(f"/{'movie' if kind == 'movie' else 'tv'}/{tmdb_id}")
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def _apply(title_id: str, kind: str, data: dict | None) -> str:
    """Enregistre le résultat TMDB. Renvoie l'id de l'œuvre finale (après fusion éventuelle)."""
    conn = connect()
    try:
        with transaction(conn):
            if data is None:
                conn.execute("UPDATE titles SET tmdb_checked_at = ? WHERE id = ?", (now(), title_id))
                return title_id
            tmdb_id = int(data["id"])
            other = conn.execute(
                "SELECT id FROM titles WHERE kind = ? AND tmdb_id = ? AND id != ?", (kind, tmdb_id, title_id)
            ).fetchone()
            target = title_id
            if other:
                merge_titles(conn, title_id, other["id"])
                target = other["id"]
                log.info("œuvres fusionnées %s -> %s (tmdb %d)", title_id, target, tmdb_id)
            name = data.get("title") or data.get("name")
            original = data.get("original_title") or data.get("original_name")
            date = data.get("release_date") or data.get("first_air_date") or ""
            conn.execute(
                """
                UPDATE titles SET tmdb_id = ?, title = COALESCE(?, title), original_title = ?,
                    year = COALESCE(?, year), overview = ?, poster_path = ?, backdrop_path = ?, search_text = ?,
                    tmdb_checked_at = ?
                WHERE id = ?
                """,
                (
                    tmdb_id,
                    name,
                    original,
                    int(date[:4]) if date[:4].isdigit() else None,
                    data.get("overview") or None,
                    data.get("poster_path"),
                    data.get("backdrop_path"),
                    search_text(name, original),
                    now(),
                    target,
                ),
            )
            return target
    finally:
        conn.close()


GENERIC_EPISODE_RE = re.compile(r"^(é|e)pisode\s*\d+$", re.IGNORECASE)


async def _season_episode_names(
    client: httpx.AsyncClient, tmdb_id: int, season: int, language: str | None
) -> dict[int, str | None]:
    params = {"language": language} if language else None
    r = await client.get(f"/tv/{tmdb_id}/season/{season}", params=params)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    out: dict[int, str | None] = {}
    for e in r.json().get("episodes", []):
        name = (e.get("name") or "").strip()
        out[e["episode_number"]] = None if not name or GENERIC_EPISODE_RE.match(name) else name
    return out


async def _fill_episode_titles(client: httpx.AsyncClient, title_id: str) -> None:
    def _read() -> tuple[int | None, list[int]]:
        conn = connect()
        try:
            t = conn.execute("SELECT tmdb_id FROM titles WHERE id = ?", (title_id,)).fetchone()
            seasons = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT season_number FROM items WHERE title_id = ? AND episode_title IS NULL "
                    "AND season_number IS NOT NULL",
                    (title_id,),
                )
            ]
            return (t["tmdb_id"] if t else None), seasons
        finally:
            conn.close()

    tmdb_id, seasons = await asyncio.to_thread(_read)
    if tmdb_id is None:
        return
    for season in seasons:
        names = await _season_episode_names(client, tmdb_id, season, None)
        if any(name is None for name in names.values()):
            # Titres absents dans la langue demandée (TMDB renvoie « Épisode 3 ») : repli sur l'anglais.
            fallback = await _season_episode_names(client, tmdb_id, season, "en-US")
            names = {n: names.get(n) or fallback.get(n) for n in names.keys() | fallback.keys()}
        episodes = [(name, number) for number, name in names.items() if name]

        def _write(eps: list = episodes, season_number: int = season) -> None:
            conn = connect()
            try:
                with transaction(conn):
                    conn.executemany(
                        "UPDATE items SET episode_title = ? WHERE title_id = ? AND season_number = ? "
                        "AND episode_number = ? AND episode_title IS NULL",
                        [(name, title_id, season_number, number) for name, number in eps],
                    )
            finally:
                conn.close()

        await asyncio.to_thread(_write)


async def enrich_once(client: httpx.AsyncClient, limit: int = 10) -> int:
    def _read() -> list[sqlite3.Row]:
        conn = connect()
        try:
            return _pending(conn, limit)
        finally:
            conn.close()

    rows = await asyncio.to_thread(_read)
    for row in rows:
        try:
            if row["tmdb_id"]:
                data = await _details(client, row["kind"], row["tmdb_id"])
            else:
                data = await _search(client, row["kind"], row["title"], row["year"])
            target = await asyncio.to_thread(_apply, row["id"], row["kind"], data)
            if data and row["kind"] == "series":
                await _fill_episode_titles(client, target)
        except httpx.HTTPError as exc:
            log.warning("TMDB indisponible pour %r : %s", row["title"], exc)
            return 0  # on réessaiera au prochain tour
    return len(rows)


async def enrichment_loop() -> None:
    if not get_settings().tmdb_api_key:
        log.warning("TMDB_API_KEY absent : pas d'enrichissement, déduplication par nom et année uniquement")
        return
    async with _client() as client:
        while True:
            try:
                done = await enrich_once(client)
            except Exception:
                log.exception("échec de l'enrichissement TMDB")
                done = 0
            await asyncio.sleep(2 if done else 30)
