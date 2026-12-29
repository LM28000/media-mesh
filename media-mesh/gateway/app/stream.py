"""Relais des flux : /s/<jeton>/file -> agent détenteur du fichier, Range transmis tel quel."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from . import agents, tokens
from .db import connect

log = logging.getLogger("mesh.stream")
router = APIRouter(include_in_schema=False)

PASS_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges", "last-modified", "etag")
FORWARD_HEADERS = ("range", "if-range")


def _load(source_id: str, session_id: str) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
    conn = connect()
    try:
        src = conn.execute(
            """
            SELECT s.id, s.rel_path, s.present, s.node_id, n.status, n.enabled, n.overlay_host, n.api_port,
                   t.title, t.year, i.season_number, i.episode_number
            FROM sources s
            JOIN nodes n ON n.id = s.node_id
            JOIN items i ON i.id = s.item_id
            JOIN titles t ON t.id = i.title_id
            WHERE s.id = ?
            """,
            (source_id,),
        ).fetchone()
        session = conn.execute("SELECT ended_at FROM playback_sessions WHERE id = ?", (session_id,)).fetchone()
        return src, session
    finally:
        conn.close()


def download_filename(src: sqlite3.Row) -> str:
    ext = PurePosixPath(src["rel_path"]).suffix
    if src["season_number"] is not None:
        name = f"{src['title']} - S{src['season_number']:02d}E{src['episode_number']:02d}"
    else:
        name = f"{src['title']} ({src['year']})" if src["year"] else src["title"]
    return re.sub(r'[\\/:*?"<>|]+', " ", name).strip() + ext


@router.api_route("/s/{token}/file", methods=["GET", "HEAD"])
async def stream_file(token: str, request: Request, dl: int = 0):
    try:
        claims = tokens.verify(token)
    except tokens.TokenError as exc:
        raise HTTPException(401, f"jeton de lecture refusé : {exc}") from None
    src, session = await asyncio.to_thread(_load, claims["src"], claims["sid"])
    # Session absente (base reconstruite) : le jeton signé suffit. Session terminée : refus.
    if session is not None and session["ended_at"] is not None:
        raise HTTPException(401, "session de lecture terminée")
    if src is None or not src["present"]:
        raise HTTPException(404, "fichier plus disponible")
    if src["status"] != "online" or not src["enabled"]:
        raise HTTPException(503, "serveur source hors ligne, relancer la lecture pour changer de source")

    path = f"/internal/v1/sources/{src['id']}/file"
    headers = agents.signed_headers(src["node_id"], request.method, path)
    for h in FORWARD_HEADERS:
        if h in request.headers:
            headers[h] = request.headers[h]
    client = agents.client()
    try:
        upstream = await client.send(client.build_request(request.method, agents.url(src, path), headers=headers), stream=True)
    except httpx.HTTPError as exc:
        log.warning("agent injoignable pour la source %s : %s", src["id"], exc)
        raise HTTPException(502, "serveur source injoignable") from None
    if upstream.status_code not in (200, 206, 416):
        detail = (await upstream.aread())[:300].decode(errors="replace")
        await upstream.aclose()
        log.warning("agent a répondu %d pour la source %s : %s", upstream.status_code, src["id"], detail)
        raise HTTPException(upstream.status_code if upstream.status_code in (404, 409) else 502, "erreur du serveur source")

    out = {k: upstream.headers[k] for k in PASS_HEADERS if k in upstream.headers}
    out["cache-control"] = "private, no-store"
    if dl:
        out["content-disposition"] = f"attachment; filename*=UTF-8''{quote(download_filename(src))}"
    return StreamingResponse(
        upstream.aiter_raw(), status_code=upstream.status_code, headers=out, background=BackgroundTask(upstream.aclose)
    )
