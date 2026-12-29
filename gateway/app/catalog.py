"""API publique du catalogue (lecture seule)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .db import get_conn
from .images import image_url
from .library import normalize, resolution_label
from .users import current_user

router = APIRouter(prefix="/api/v1", tags=["catalogue"], dependencies=[Depends(current_user)])


# Une source est « disponible » si son fichier est présent et son nœud en ligne et activé.
AVAILABLE = "s.present = 1 AND n.status = 'online' AND n.enabled = 1"


def _poster(path: str | None) -> str | None:
    return image_url("w342", path)


def _backdrop(path: str | None) -> str | None:
    return image_url("w1280", path)


def etag_json(request: Request, data) -> Response:
    """Réponse JSON avec ETag : un client qui a déjà cette version reçoit 304 sans corps (catalogue hors ligne des apps)."""
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    tag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"etag": tag, "cache-control": "private, no-cache"}
    if tag in [t.strip() for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@router.get("/titles")
def list_titles(
    request: Request,
    q: str | None = Query(default=None, max_length=200),
    kind: Literal["movie", "series"] | None = None,
    available: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=1000),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    where, params = ["s.present = 1"], []
    if kind:
        where.append("t.kind = ?")
        params.append(kind)
    if q and normalize(q):
        for word in normalize(q).split():
            where.append("t.search_text LIKE ?")
            params.append(f"%{word}%")
    having = "HAVING available_sources > 0" if available else ""
    base = f"""
        SELECT t.id, t.kind, t.title, t.original_title, t.year, t.tmdb_id, t.poster_path, t.backdrop_path,
               COUNT(DISTINCT s.id) AS total_sources,
               COUNT(DISTINCT CASE WHEN {AVAILABLE} THEN s.id END) AS available_sources,
               COUNT(DISTINCT i.id) AS total_items,
               COUNT(DISTINCT CASE WHEN {AVAILABLE} THEN i.id END) AS available_items
        FROM titles t
        JOIN items i ON i.title_id = t.id
        JOIN sources s ON s.item_id = i.id
        JOIN nodes n ON n.id = s.node_id
        WHERE {' AND '.join(where)}
        GROUP BY t.id
        {having}
    """
    total = conn.execute(f"SELECT COUNT(*) FROM ({base})", params).fetchone()[0]
    rows = conn.execute(
        f"{base} ORDER BY t.title COLLATE NOCASE, t.year LIMIT ? OFFSET ?",
        [*params, page_size, (page - 1) * page_size],
    ).fetchall()
    return etag_json(request, {
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": [
            {
                "id": r["id"],
                "kind": r["kind"],
                "title": r["title"],
                "original_title": r["original_title"],
                "year": r["year"],
                "tmdb_id": r["tmdb_id"],
                "poster_url": _poster(r["poster_path"]),
                "backdrop_url": _backdrop(r["backdrop_path"]),
                "available": r["available_sources"] > 0,
                "total_sources": r["total_sources"],
                "available_sources": r["available_sources"],
                **(
                    {"episodes": r["total_items"], "available_episodes": r["available_items"]}
                    if r["kind"] == "series"
                    else {}
                ),
            }
            for r in rows
        ],
    })


def _sources_by_item(conn: sqlite3.Connection, item_ids: list[str]) -> dict[str, list[dict]]:
    if not item_ids:
        return {}
    marks = ",".join("?" * len(item_ids))
    rows = conn.execute(
        f"""
        SELECT s.*, n.name AS node_name, n.status AS node_status, n.enabled AS node_enabled
        FROM sources s JOIN nodes n ON n.id = s.node_id
        WHERE s.present = 1 AND s.item_id IN ({marks})
        ORDER BY n.status = 'online' DESC, s.width DESC
        """,
        item_ids,
    ).fetchall()
    tracks: dict[str, list[sqlite3.Row]] = {}
    if rows:
        smarks = ",".join("?" * len(rows))
        for t in conn.execute(
            f"SELECT * FROM source_tracks WHERE source_id IN ({smarks}) ORDER BY kind, idx", [r["id"] for r in rows]
        ):
            tracks.setdefault(t["source_id"], []).append(t)
    out: dict[str, list[dict]] = {}
    for r in rows:
        ts = tracks.get(r["id"], [])
        out.setdefault(r["item_id"], []).append(
            {
                "id": r["id"],
                "node_id": r["node_id"],
                "node_name": r["node_name"],
                "available": r["node_status"] == "online" and bool(r["node_enabled"]),
                "container": r["container"],
                "video_codec": r["video_codec"],
                "resolution": resolution_label(r["width"], r["height"]),
                "hdr": r["hdr"],
                "bitrate_kbps": r["bitrate_kbps"],
                "size_bytes": r["size_bytes"],
                "audio": [
                    {"idx": t["idx"], "codec": t["codec"], "language": t["language"], "channels": t["channels"], "default": bool(t["is_default"])}
                    for t in ts
                    if t["kind"] == "audio"
                ],
                "subtitles": [
                    {"idx": t["idx"], "codec": t["codec"], "language": t["language"], "forced": bool(t["is_forced"]), "external": bool(t["external_rel_path"])}
                    for t in ts
                    if t["kind"] == "subtitle"
                ],
            }
        )
    return out


@router.get("/titles/{title_id}")
def get_title(title_id: str, request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    return etag_json(request, title_detail(conn, title_id))


def title_detail(conn: sqlite3.Connection, title_id: str) -> dict:
    t = conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()
    if t is None:
        raise HTTPException(404, "œuvre introuvable")
    items = conn.execute(
        "SELECT * FROM items WHERE title_id = ? ORDER BY season_number, episode_number", (title_id,)
    ).fetchall()
    sources = _sources_by_item(conn, [i["id"] for i in items])
    result = {
        "id": t["id"],
        "kind": t["kind"],
        "title": t["title"],
        "original_title": t["original_title"],
        "year": t["year"],
        "overview": t["overview"],
        "tmdb_id": t["tmdb_id"],
        "poster_url": _poster(t["poster_path"]),
        "backdrop_url": _backdrop(t["backdrop_path"]),
    }
    if t["kind"] == "movie":
        item = next((i for i in items if sources.get(i["id"])), items[0] if items else None)
        result["item_id"] = item["id"] if item else None
        result["duration_sec"] = item["duration_sec"] if item else None
        result["sources"] = sources.get(item["id"], []) if item else []
        result["available"] = any(s["available"] for s in result["sources"])
        return result
    seasons: dict[int, list[dict]] = {}
    for i in items:
        srcs = sources.get(i["id"], [])
        if not srcs:
            continue
        seasons.setdefault(i["season_number"], []).append(
            {
                "id": i["id"],
                "episode": i["episode_number"],
                "title": i["episode_title"],
                "duration_sec": i["duration_sec"],
                "available": any(s["available"] for s in srcs),
                "sources": srcs,
            }
        )
    result["seasons"] = [{"season": n, "episodes": eps} for n, eps in sorted(seasons.items())]
    result["available"] = any(e["available"] for eps in seasons.values() for e in eps)
    return result


@router.get("/nodes")
def list_nodes(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
    rows = conn.execute(
        """
        SELECT n.id, n.name, n.status, n.enabled, n.last_heartbeat, n.agent_version, n.scan_state,
               n.max_transcode_slots, n.active_transcodes, n.sync_generation, n.last_sync_at,
               (SELECT COUNT(*) FROM sources s WHERE s.node_id = n.id AND s.present = 1) AS sources
        FROM nodes n WHERE n.enabled = 1 ORDER BY n.name COLLATE NOCASE
        """
    ).fetchall()
    return [dict(r) | {"enabled": bool(r["enabled"])} for r in rows]
