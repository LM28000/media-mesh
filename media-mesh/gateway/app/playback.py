"""Choix de la source et du mode de lecture, sessions de lecture, intégrité (SHA-256)."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from . import agents, tokens
from .config import get_settings
from .db import connect, get_conn, now, transaction
from .presence import probe_node, record_probe
from .users import current_user

log = logging.getLogger("mesh.playback")
router = APIRouter(prefix="/api/v1", tags=["lecture"])

MODE_RANK = {"direct": 0, "remux": 1, "transcode": 2}
HLS_MODES = {"remux", "transcode"}
# Les lecteurs (<video>, hls.js, VLC) gardent l'URL d'origine pendant toute la lecture : le jeton doit
# durer au moins un film. La protection vient de la session : terminée, ou inactive depuis
# SESSION_IDLE_SEC, ses jetons sont refusés.
TOKEN_TTL_SEC = 12 * 3600
SESSION_IDLE_SEC = 3 * 3600
COMPLETED_RATIO = 0.92
LOW_BANDWIDTH_KBPS = 6000


class PlayIn(BaseModel):
    player: Literal["web", "external"] = "web"
    video: list[str] = Field(default_factory=lambda: ["h264"])
    audio: list[str] = Field(default_factory=lambda: ["aac", "mp3", "opus"])
    containers: list[str] = Field(default_factory=lambda: ["mp4", "webm"])
    max_kbps: int | None = Field(default=None, gt=0)
    download: bool = False


class PingIn(BaseModel):
    position_sec: int | None = Field(default=None, ge=0)


def default_audio(tracks: list) -> dict | sqlite3.Row | None:
    audio = [t for t in tracks if t["kind"] == "audio"]
    return next((t for t in audio if t["is_default"]), audio[0] if audio else None)


def decide_mode(src: sqlite3.Row | dict, tracks: list, profile: PlayIn) -> str:
    """direct : le client lit le fichier tel quel ; remux : changer de conteneur / convertir l'audio ;
    transcode : réencoder la vidéo."""
    if profile.download or profile.player == "external":
        return "direct"  # VLC, mpv et un téléchargement prennent le fichier tel quel
    video_ok = (src["video_codec"] or "") in profile.video
    bitrate_ok = not (profile.max_kbps and src["bitrate_kbps"] and src["bitrate_kbps"] > profile.max_kbps)
    audio = default_audio(tracks)
    audio_ok = audio is None or (audio["codec"] or "") in profile.audio
    container_ok = (src["container"] or "") in profile.containers
    if video_ok and bitrate_ok and audio_ok and container_ok:
        return "direct"
    if video_ok and bitrate_ok:
        return "remux"
    return "transcode"


def transcode_profile(src: sqlite3.Row | dict, body: PlayIn) -> str:
    if (body.max_kbps and body.max_kbps < LOW_BANDWIDTH_KBPS) or (src["height"] or 0) <= 720:
        return "h264-720"
    return "h264-1080"


def _load_candidates(item_id: str) -> tuple[sqlite3.Row | None, list[sqlite3.Row], dict[str, list[sqlite3.Row]]]:
    conn = connect()
    try:
        item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        rows = conn.execute(
            """
            SELECT s.*, n.name AS node_name, n.overlay_host, n.api_port, n.upload_mbps,
                   n.active_transcodes, n.max_transcode_slots
            FROM sources s JOIN nodes n ON n.id = s.node_id
            WHERE s.item_id = ? AND s.present = 1 AND n.status = 'online' AND n.enabled = 1
              AND n.overlay_host IS NOT NULL
            """,
            (item_id,),
        ).fetchall()
        tracks: dict[str, list[sqlite3.Row]] = {}
        if rows:
            marks = ",".join("?" * len(rows))
            for t in conn.execute(f"SELECT * FROM source_tracks WHERE source_id IN ({marks})", [r["id"] for r in rows]):
                tracks.setdefault(t["source_id"], []).append(t)
        return item, rows, tracks
    finally:
        conn.close()


def _record_probe_failure(node_id: str) -> None:
    conn = connect()
    try:
        record_probe(conn, node_id, ok=False)
    finally:
        conn.close()


def _urls(request: Request, token: str, mode: str) -> dict:
    base = get_settings().public_stream_url or str(request.base_url).rstrip("/")
    urls = {"direct_url": f"{base}/s/{token}/file", "download_url": f"{base}/s/{token}/file?dl=1"}
    if mode in HLS_MODES:
        urls["hls_url"] = f"{base}/s/{token}/hls/index.m3u8"
    return urls


async def start_agent_session(node: sqlite3.Row | dict, node_id: str, session_id: str, source_id: str, mode: str, profile: str) -> bool:
    """Demande à l'agent de préparer la session HLS. False si plus d'emplacement libre (503)."""
    path = f"/internal/v1/hls/{session_id}"
    body = json.dumps({"source_id": source_id, "mode": mode, "profile": profile}).encode()
    headers = {"content-type": "application/json", **agents.signed_headers(node_id, "POST", path, body)}
    r = await agents.client().post(agents.url(node, path), content=body, headers=headers)
    if r.status_code == 503:
        return False
    r.raise_for_status()
    return True


async def stop_agent_session(node: sqlite3.Row | dict, node_id: str, session_id: str) -> None:
    path = f"/internal/v1/hls/{session_id}"
    try:
        await agents.client().delete(agents.url(node, path), headers=agents.signed_headers(node_id, "DELETE", path))
    except httpx.HTTPError as exc:
        log.info("fermeture de la session %s sur l'agent impossible : %s", session_id, exc)


@router.post("/items/{item_id}/play")
async def play(item_id: str, body: PlayIn, request: Request, user: sqlite3.Row = Depends(current_user)) -> dict:
    item, rows, tracks = await asyncio.to_thread(_load_candidates, item_id)
    if item is None:
        raise HTTPException(404, "élément introuvable")
    if not rows:
        raise HTTPException(503, "aucune source en ligne pour cet élément")

    def rank(mode_src: tuple[str, sqlite3.Row]) -> tuple:
        mode, src = mode_src
        busy = mode == "transcode" and src["active_transcodes"] >= src["max_transcode_slots"]
        return (MODE_RANK[mode], busy, -(src["upload_mbps"] or 0), -(src["height"] or 0))

    ranked = sorted(((decide_mode(r, tracks.get(r["id"], []), body), r) for r in rows), key=rank)
    session_id = str(uuid.uuid4())
    chosen: tuple[str, str | None, sqlite3.Row] | None = None
    slots_full = False
    for mode, src in ranked:
        if not await probe_node(agents.client(), src["overlay_host"], src["api_port"]):
            log.warning("source %s : nœud %r injoignable, essai suivant", src["id"], src["node_name"])
            await asyncio.to_thread(_record_probe_failure, src["node_id"])
            continue
        profile = None
        if mode in HLS_MODES:
            profile = "remux" if mode == "remux" else transcode_profile(src, body)
            try:
                if not await start_agent_session(src, src["node_id"], session_id, src["id"], mode, profile):
                    log.info("nœud %r : plus d'emplacement pour %s, essai suivant", src["node_name"], mode)
                    slots_full = True
                    continue
            except httpx.HTTPError as exc:
                log.warning("nœud %r : session %s refusée (%s), essai suivant", src["node_name"], mode, exc)
                continue
        chosen = (mode, profile, src)
        break
    if chosen is None:
        if slots_full:
            raise HTTPException(503, "tous les emplacements de transcodage sont occupés, réessayer dans quelques minutes")
        raise HTTPException(503, "aucune source joignable pour cet élément")

    mode, profile, src = chosen
    session_mode = "download" if body.download else mode
    player = "download" if body.download else body.player
    ts = now()

    def _create() -> None:
        conn = connect()
        try:
            conn.execute(
                "INSERT INTO playback_sessions(id, user_id, source_id, item_id, mode, player, profile, est_kbps, "
                "started_at, last_activity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, user["id"], src["id"], item_id, session_mode, player, profile, src["bitrate_kbps"] or 0, ts, ts),
            )
        finally:
            conn.close()

    await asyncio.to_thread(_create)
    token, exp = tokens.issue(session_id, src["id"], session_mode, TOKEN_TTL_SEC, profile)
    log.info("lecture %s : source %s sur %r (%s %s)", session_id, src["id"], src["node_name"], session_mode, profile or "")
    return {
        "session_id": session_id,
        "mode": session_mode,
        "profile": profile,
        "node_name": src["node_name"],
        "source_id": src["id"],
        "duration_sec": item["duration_sec"],
        "expires_at": exp,
        "alternatives": len(rows) - 1,
        **_urls(request, token, session_mode),
    }


def _get_session(conn: sqlite3.Connection, session_id: str, user_id: str) -> sqlite3.Row:
    s = conn.execute("SELECT * FROM playback_sessions WHERE id = ? AND user_id = ?", (session_id, user_id)).fetchone()
    if s is None:
        raise HTTPException(404, "session introuvable")
    if s["ended_at"] is not None:
        raise HTTPException(410, "session terminée")
    return s


@router.post("/sessions/{session_id}/ping")
def ping(
    session_id: str,
    body: PingIn,
    request: Request,
    user: sqlite3.Row = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    """Signal du lecteur (toutes les 30 s) : garde la session active et enregistre la position."""
    with transaction(conn):
        s = _get_session(conn, session_id, user["id"])
        ts = now()
        conn.execute("UPDATE playback_sessions SET last_activity = ? WHERE id = ?", (ts, session_id))
        if body.position_sec is not None and s["item_id"]:
            item = conn.execute("SELECT duration_sec FROM items WHERE id = ?", (s["item_id"],)).fetchone()
            duration = item["duration_sec"] if item else None
            completed = int(bool(duration) and body.position_sec >= duration * COMPLETED_RATIO)
            conn.execute(
                "INSERT INTO watch_progress(user_id, item_id, position_sec, completed, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, item_id) DO UPDATE SET position_sec = excluded.position_sec, "
                "completed = excluded.completed, updated_at = excluded.updated_at",
                (user["id"], s["item_id"], body.position_sec, completed, ts),
            )
    token, exp = tokens.issue(session_id, s["source_id"], s["mode"], TOKEN_TTL_SEC, s["profile"])
    return {"session_id": session_id, "expires_at": exp, **_urls(request, token, s["mode"])}


@router.delete("/sessions/{session_id}", status_code=204)
async def end_session(session_id: str, user: sqlite3.Row = Depends(current_user)) -> None:
    def _end() -> sqlite3.Row | None:
        conn = connect()
        try:
            with transaction(conn):
                s = _get_session(conn, session_id, user["id"])
                conn.execute("UPDATE playback_sessions SET ended_at = ? WHERE id = ?", (now(), session_id))
                if s["mode"] not in HLS_MODES:
                    return None
                return conn.execute(
                    "SELECT n.id AS node_id, n.overlay_host, n.api_port FROM sources s JOIN nodes n ON n.id = s.node_id "
                    "WHERE s.id = ?",
                    (s["source_id"],),
                ).fetchone()
        finally:
            conn.close()

    node = await asyncio.to_thread(_end)
    if node is not None and node["overlay_host"]:
        await stop_agent_session(node, node["node_id"], session_id)  # libère tout de suite l'emplacement


def end_idle_sessions(conn: sqlite3.Connection, at: int | None = None) -> int:
    limit = (at if at is not None else now()) - SESSION_IDLE_SEC
    return conn.execute(
        "UPDATE playback_sessions SET ended_at = ? WHERE ended_at IS NULL AND last_activity < ?",
        (at if at is not None else now(), limit),
    ).rowcount


async def session_reaper_loop() -> None:
    def _tick() -> int:
        conn = connect()
        try:
            return end_idle_sessions(conn)
        finally:
            conn.close()

    while True:
        try:
            ended = await asyncio.to_thread(_tick)
            if ended:
                log.info("%d session(s) de lecture inactive(s) terminée(s)", ended)
        except Exception:
            log.exception("échec du nettoyage des sessions")
        await asyncio.sleep(60)


@router.get("/sources/{source_id}/integrity")
async def integrity(source_id: str, user: sqlite3.Row = Depends(current_user)) -> dict:
    """SHA-256 du fichier, pour vérifier un téléchargement. Calculé à la demande par l'agent."""

    def _load() -> sqlite3.Row | None:
        conn = connect()
        try:
            return conn.execute(
                "SELECT s.id, s.sha256, s.size_bytes, s.node_id, n.status, n.overlay_host, n.api_port "
                "FROM sources s JOIN nodes n ON n.id = s.node_id WHERE s.id = ? AND s.present = 1",
                (source_id,),
            ).fetchone()
        finally:
            conn.close()

    row = await asyncio.to_thread(_load)
    if row is None:
        raise HTTPException(404, "source introuvable")
    if row["sha256"]:
        return {"status": "done", "sha256": row["sha256"], "size_bytes": row["size_bytes"]}
    if row["status"] != "online":
        raise HTTPException(503, "serveur source hors ligne : empreinte pas encore calculée")
    path = f"/internal/v1/sources/{source_id}/sha256"
    try:
        r = await agents.client().post(agents.url(row, path), headers=agents.signed_headers(row["node_id"], "POST", path))
        r.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"serveur source injoignable : {exc}") from None
    result = r.json()
    if result.get("status") == "done":

        def _store() -> None:
            conn = connect()
            try:
                conn.execute("UPDATE sources SET sha256 = ? WHERE id = ?", (result["sha256"], source_id))
            finally:
                conn.close()

        await asyncio.to_thread(_store)
        return {"status": "done", "sha256": result["sha256"], "size_bytes": row["size_bytes"]}
    return {"status": "pending", "size_bytes": row["size_bytes"]}
