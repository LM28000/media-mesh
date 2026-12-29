"""Relais des flux : /s/<jeton>/file -> agent détenteur du fichier, Range transmis tel quel."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from . import agents, metrics, tokens
from .config import get_settings
from .db import connect, now
from .playback import HLS_MODES, SESSION_IDLE_SEC, start_agent_session

log = logging.getLogger("mesh.stream")
router = APIRouter(include_in_schema=False)

PASS_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges", "last-modified", "etag")
FORWARD_HEADERS = ("range", "if-range")
HLS_NAME_RE = re.compile(r"^(index\.m3u8|init\.mp4|seg\d{5}\.(ts|m4s))$")
ACTIVITY_THROTTLE_SEC = 60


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
        session = conn.execute(
            "SELECT ended_at, last_activity, mode, profile FROM playback_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        # Chaque requête de flux prouve que la lecture est active (mise à jour au plus une fois par minute).
        # Jamais pour une session terminée ou déjà expirée : ce serait la ressusciter.
        if (
            session is not None
            and session["ended_at"] is None
            and now() - SESSION_IDLE_SEC <= session["last_activity"] < now() - ACTIVITY_THROTTLE_SEC
        ):
            conn.execute("UPDATE playback_sessions SET last_activity = ? WHERE id = ?", (now(), session_id))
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


def _touch(session_id: str) -> None:
    conn = connect()
    try:
        conn.execute(
            "UPDATE playback_sessions SET last_activity = ? WHERE id = ? AND ended_at IS NULL", (now(), session_id)
        )
    finally:
        conn.close()


async def relay(upstream: httpx.Response, session_id: str, kind: str, max_kbps: int | None = None):
    """Relaie le flux en comptant les octets, en bridant les téléchargements et en gardant la session
    active pendant les longs transferts (un téléchargement est une seule requête qui peut durer une heure)."""
    sent = 0
    started = last_touch = time.monotonic()
    async for chunk in upstream.aiter_raw():
        yield chunk
        sent += len(chunk)
        metrics.STREAM_BYTES.labels(kind).inc(len(chunk))
        t = time.monotonic()
        if t - last_touch > ACTIVITY_THROTTLE_SEC:
            last_touch = t
            await asyncio.to_thread(_touch, session_id)
        if max_kbps:
            ahead = sent * 8 / (max_kbps * 1000) - (t - started)
            if ahead > 0.05:
                await asyncio.sleep(ahead)


async def _authorize(token: str) -> tuple[dict, sqlite3.Row]:
    try:
        claims = tokens.verify(token)
    except tokens.TokenError as exc:
        raise HTTPException(401, f"jeton de lecture refusé : {exc}") from None
    src, session = await asyncio.to_thread(_load, claims["src"], claims["sid"])
    # Session absente (base reconstruite) : le jeton signé suffit. Terminée ou abandonnée : refus.
    if session is not None:
        if session["ended_at"] is not None:
            raise HTTPException(401, "session de lecture terminée")
        if session["last_activity"] < now() - SESSION_IDLE_SEC:
            raise HTTPException(401, "session de lecture expirée, relancer la lecture")
    if src is None or not src["present"]:
        raise HTTPException(404, "fichier plus disponible")
    if src["status"] != "online" or not src["enabled"]:
        raise HTTPException(503, "serveur source hors ligne, relancer la lecture pour changer de source")
    return claims, src


@router.api_route("/s/{token}/file", methods=["GET", "HEAD"])
async def stream_file(token: str, request: Request, dl: int = 0):
    claims, src = await _authorize(token)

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
    throttle = get_settings().download_max_kbps if claims.get("m") == "download" else None
    return StreamingResponse(
        relay(upstream, claims["sid"], "file", throttle),
        status_code=upstream.status_code,
        headers=out,
        background=BackgroundTask(upstream.aclose),
    )


SUB_MEDIA_TYPES = {"subrip": "application/x-subrip", "ass": "text/x-ssa", "ssa": "text/x-ssa", "vtt": "text/vtt", "webvtt": "text/vtt"}


def _external_sub(source_id: str, idx: int) -> sqlite3.Row | None:
    conn = connect()
    try:
        return conn.execute(
            "SELECT codec FROM source_tracks WHERE source_id = ? AND kind = 'subtitle' AND idx = ? AND external_rel_path IS NOT NULL",
            (source_id, idx),
        ).fetchone()
    finally:
        conn.close()


@router.get("/s/{token}/sub/{idx}")
async def stream_subtitle(token: str, idx: int):
    """Sous-titres externes (.srt, .ass… posés à côté du film), servis par l'agent (≥ 0.7)."""
    claims, src = await _authorize(token)
    track = await asyncio.to_thread(_external_sub, src["id"], idx)
    if track is None:
        raise HTTPException(404, "sous-titres inconnus")
    path = f"/internal/v1/sources/{src['id']}/subtitles/{idx}"
    try:
        r = await agents.client().get(agents.url(src, path), headers=agents.signed_headers(src["node_id"], "GET", path))
    except httpx.HTTPError as exc:
        log.warning("agent injoignable pour les sous-titres de %s : %s", src["id"], exc)
        raise HTTPException(502, "serveur source injoignable") from None
    if r.status_code == 404 and b'"Not Found"' in r.content:
        # Agent antérieur à 0.7 : la route n'existe pas. Le film reste lisible, sans ces sous-titres.
        raise HTTPException(404, "sous-titres indisponibles : le serveur source doit être mis à jour")
    if r.status_code != 200:
        raise HTTPException(404 if r.status_code == 404 else 502, "sous-titres indisponibles")
    # Encodage laissé tel quel (UTF-8 ou Latin-1 selon le fichier) : les lecteurs le détectent.
    return Response(r.content, media_type=SUB_MEDIA_TYPES.get(track["codec"] or "", "text/plain"),
                    headers={"cache-control": "private, max-age=3600"})


@router.get("/s/{token}/hls/{name}")
async def stream_hls(token: str, name: str):
    """Playlist et segments HLS (remux / transcodage) produits par l'agent."""
    if not HLS_NAME_RE.match(name):
        raise HTTPException(404, "fichier HLS inconnu")
    claims, src = await _authorize(token)
    if claims.get("m") not in HLS_MODES or not claims.get("p"):
        raise HTTPException(400, "cette session n'est pas une lecture HLS")
    path = f"/internal/v1/hls/{claims['sid']}/{name}"
    client = agents.client()

    async def fetch() -> httpx.Response:
        req = client.build_request("GET", agents.url(src, path), headers=agents.signed_headers(src["node_id"], "GET", path))
        return await client.send(req, stream=True)

    try:
        upstream = await fetch()
        if upstream.status_code == 404 and b"unknown_session" in await upstream.aread():
            # L'agent a fermé la session (pause prolongée, redémarrage) : on la recrée et on réessaie.
            await upstream.aclose()
            log.info("session HLS %s recréée sur l'agent", claims["sid"])
            if not await start_agent_session(src, src["node_id"], claims["sid"], src["id"], claims["m"], claims["p"], claims.get("a")):
                raise HTTPException(503, "plus d'emplacement de transcodage libre sur le serveur source")
            upstream = await fetch()
    except httpx.HTTPError as exc:
        log.warning("agent injoignable pour la session HLS %s : %s", claims["sid"], exc)
        raise HTTPException(502, "serveur source injoignable") from None
    if upstream.status_code != 200:
        await upstream.aclose()
        raise HTTPException(504 if upstream.status_code == 504 else 502, "segment indisponible sur le serveur source")
    out = {k: upstream.headers[k] for k in ("content-type", "content-length") if k in upstream.headers}
    out["cache-control"] = "no-cache" if name.endswith(".m3u8") else "private, max-age=3600"
    return StreamingResponse(
        relay(upstream, claims["sid"], "hls"), status_code=200, headers=out, background=BackgroundTask(upstream.aclose)
    )
