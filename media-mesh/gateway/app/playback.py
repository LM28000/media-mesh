"""Choix de la source et du mode de lecture, sessions de lecture, intégrité (SHA-256)."""

from __future__ import annotations

import asyncio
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
IMPLEMENTED_MODES = {"direct"}  # remux et transcode : Jalon 4
TOKEN_TTL_SEC = {"web": 15 * 60, "external": 12 * 3600, "download": 12 * 3600}
COMPLETED_RATIO = 0.92


class PlayIn(BaseModel):
    player: Literal["web", "external"] = "web"
    video: list[str] = Field(default_factory=lambda: ["h264"])
    audio: list[str] = Field(default_factory=lambda: ["aac", "mp3", "opus"])
    containers: list[str] = Field(default_factory=lambda: ["mp4", "webm"])
    max_kbps: int | None = Field(default=None, gt=0)
    download: bool = False


class PingIn(BaseModel):
    position_sec: int | None = Field(default=None, ge=0)


def default_audio(tracks: list[sqlite3.Row]) -> sqlite3.Row | None:
    audio = [t for t in tracks if t["kind"] == "audio"]
    return next((t for t in audio if t["is_default"]), audio[0] if audio else None)


def decide_mode(src: sqlite3.Row | dict, tracks: list[sqlite3.Row], profile: PlayIn) -> str:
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


def _load_candidates(item_id: str) -> tuple[sqlite3.Row | None, list[sqlite3.Row], dict[str, list[sqlite3.Row]]]:
    conn = connect()
    try:
        item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        rows = conn.execute(
            """
            SELECT s.*, n.name AS node_name, n.overlay_host, n.api_port, n.upload_mbps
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


def _urls(request: Request, token: str) -> dict:
    base = get_settings().public_stream_url or str(request.base_url).rstrip("/")
    return {"direct_url": f"{base}/s/{token}/file", "download_url": f"{base}/s/{token}/file?dl=1"}


@router.post("/items/{item_id}/play")
async def play(item_id: str, body: PlayIn, request: Request, user: sqlite3.Row = Depends(current_user)) -> dict:
    item, rows, tracks = await asyncio.to_thread(_load_candidates, item_id)
    if item is None:
        raise HTTPException(404, "élément introuvable")
    if not rows:
        raise HTTPException(503, "aucune source en ligne pour cet élément")

    ranked = sorted(
        ((decide_mode(r, tracks.get(r["id"], []), body), r) for r in rows),
        key=lambda mr: (MODE_RANK[mr[0]], -(mr[1]["upload_mbps"] or 0), -(mr[1]["height"] or 0)),
    )
    chosen: tuple[str, sqlite3.Row] | None = None
    needed_modes: set[str] = set()
    for mode, src in ranked:
        if mode not in IMPLEMENTED_MODES:
            needed_modes.add(mode)
            continue
        if await probe_node(agents.client(), src["overlay_host"], src["api_port"]):
            chosen = (mode, src)
            break
        log.warning("source %s : nœud %r injoignable, essai suivant", src["id"], src["node_name"])
        await asyncio.to_thread(_record_probe_failure, src["node_id"])
    if chosen is None:
        if needed_modes:
            best = min(needed_modes, key=MODE_RANK.__getitem__)
            raise HTTPException(
                409,
                {
                    "message": f"lecture navigateur impossible sans {best} (disponible au Jalon 4) ; "
                    "utiliser player=external (VLC/mpv) ou le téléchargement",
                    "required_mode": best,
                },
            )
        raise HTTPException(503, "aucune source joignable pour cet élément")

    mode, src = chosen
    session_mode = "download" if body.download else mode
    player = "download" if body.download else body.player
    session_id = str(uuid.uuid4())
    ts = now()

    def _create() -> None:
        conn = connect()
        try:
            conn.execute(
                "INSERT INTO playback_sessions(id, user_id, source_id, item_id, mode, player, est_kbps, started_at, last_activity) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, user["id"], src["id"], item_id, session_mode, player, src["bitrate_kbps"] or 0, ts, ts),
            )
        finally:
            conn.close()

    await asyncio.to_thread(_create)
    token, exp = tokens.issue(session_id, src["id"], session_mode, TOKEN_TTL_SEC[player])
    log.info("lecture %s : source %s sur %r (%s)", session_id, src["id"], src["node_name"], session_mode)
    return {
        "session_id": session_id,
        "mode": session_mode,
        "node_name": src["node_name"],
        "source_id": src["id"],
        "expires_at": exp,
        "alternatives": len(rows) - 1,
        **_urls(request, token),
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
    """Signal du lecteur (toutes les 30 s) : enregistre la position et renouvelle le jeton."""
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
    token, exp = tokens.issue(session_id, s["source_id"], s["mode"], TOKEN_TTL_SEC.get(s["player"], 15 * 60))
    return {"session_id": session_id, "expires_at": exp, **_urls(request, token)}


@router.delete("/sessions/{session_id}", status_code=204)
def end_session(session_id: str, user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> None:
    with transaction(conn):
        _get_session(conn, session_id, user["id"])
        conn.execute("UPDATE playback_sessions SET ended_at = ? WHERE id = ?", (now(), session_id))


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
