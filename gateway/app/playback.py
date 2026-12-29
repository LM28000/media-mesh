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

from . import agents, metrics, tokens
from .config import get_settings
from .db import connect, get_conn, now, transaction
from .images import image_url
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
# Une session compte dans le budget si elle a montré un signe de vie récemment (ping du lecteur web
# toutes les 30 s, requêtes de flux mises à jour toutes les 60 s).
ACTIVE_WINDOW_SEC = 180
TRANSCODE_KBPS = {"h264-1080": 8500, "h264-720": 4500}
DEFAULT_KBPS = 8000


class PlayIn(BaseModel):
    player: Literal["web", "external", "app"] = "web"
    video: list[str] = Field(default_factory=lambda: ["h264"])
    audio: list[str] = Field(default_factory=lambda: ["aac", "mp3", "opus"])
    containers: list[str] = Field(default_factory=lambda: ["mp4", "webm"])
    max_kbps: int | None = Field(default=None, gt=0)
    download: bool = False
    # Choix de l'utilisateur (app) : une version précise, une piste audio (index de la piste, ou langue).
    source_id: str | None = Field(default=None, max_length=64)
    audio_index: int | None = Field(default=None, ge=0)
    audio_language: str | None = Field(default=None, max_length=8)


class PingIn(BaseModel):
    position_sec: int | None = Field(default=None, ge=0)


def default_audio(tracks: list) -> dict | sqlite3.Row | None:
    audio = [t for t in tracks if t["kind"] == "audio"]
    return next((t for t in audio if t["is_default"]), audio[0] if audio else None)


# Codes de langue des fichiers (ISO 639-2 B ou T, 639-1) ramenés à une même clé : fre = fra = fr.
LANG_ALIASES = {
    "fre": "fr", "fra": "fr", "eng": "en", "ger": "de", "deu": "de", "spa": "es", "ita": "it", "por": "pt",
    "dut": "nl", "nld": "nl", "jpn": "ja", "kor": "ko", "chi": "zh", "zho": "zh", "rus": "ru", "ara": "ar",
    "pol": "pl", "swe": "sv", "nor": "no", "nob": "no", "dan": "da", "fin": "fi", "tur": "tr", "gre": "el",
    "ell": "el", "heb": "he", "hin": "hi", "cze": "cs", "ces": "cs", "hun": "hu", "rum": "ro", "ron": "ro",
}


def lang_key(code: str | None) -> str | None:
    if not code:
        return None
    code = code.strip().lower().split("-")[0]
    return LANG_ALIASES.get(code, code)


def pick_audio(tracks: list, body: PlayIn) -> dict | sqlite3.Row | None:
    """Piste audio : l'index demandé (version choisie), sinon la langue demandée, sinon la piste par défaut."""
    audio = [t for t in tracks if t["kind"] == "audio"]
    if body.audio_index is not None:
        hit = next((t for t in audio if t["idx"] == body.audio_index), None)
        if hit is not None:
            return hit
    want = lang_key(body.audio_language)
    if want:
        hit = [t for t in audio if lang_key(t["language"]) == want]
        if hit:
            return next((t for t in hit if t["is_default"]), hit[0])
    return default_audio(tracks)


def track_list(tracks: list, base_url: str | None) -> dict:
    """Pistes de la version lue, pour le sélecteur du lecteur. Sous-titres externes : URL à part."""
    audio = [
        {"idx": t["idx"], "codec": t["codec"], "language": t["language"], "channels": t["channels"], "default": bool(t["is_default"])}
        for t in tracks if t["kind"] == "audio"
    ]
    subs = []
    for t in tracks:
        if t["kind"] != "subtitle":
            continue
        sub = {"idx": t["idx"], "codec": t["codec"], "language": t["language"], "forced": bool(t["is_forced"]),
               "external": bool(t["external_rel_path"])}
        if t["external_rel_path"] and base_url:
            sub["url"] = f"{base_url}/sub/{t['idx']}"
        subs.append(sub)
    return {"audio": sorted(audio, key=lambda a: a["idx"]), "subtitles": sorted(subs, key=lambda a: a["idx"])}


def decide_mode(src: sqlite3.Row | dict, tracks: list, profile: PlayIn, audio: dict | sqlite3.Row | None = None) -> str:
    """direct : le client lit le fichier tel quel ; remux : changer de conteneur / convertir l'audio ;
    transcode : réencoder la vidéo."""
    if profile.download or profile.player == "external":
        return "direct"  # VLC, mpv et un téléchargement prennent le fichier tel quel
    video_ok = (src["video_codec"] or "") in profile.video
    bitrate_ok = not (profile.max_kbps and src["bitrate_kbps"] and src["bitrate_kbps"] > profile.max_kbps)
    audio = audio if audio is not None else default_audio(tracks)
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


def estimated_kbps(src: sqlite3.Row | dict, mode: str, profile: str | None, download: bool) -> int:
    """Débit réservé dans le budget de sortie pour cette lecture."""
    if download:
        return get_settings().download_max_kbps
    if mode == "transcode":
        return TRANSCODE_KBPS.get(profile or "", DEFAULT_KBPS)
    return (src["bitrate_kbps"] or DEFAULT_KBPS) + (200 if mode == "remux" else 0)


def admission_usage(conn: sqlite3.Connection, user_id: str) -> dict:
    since = now() - ACTIVE_WINDOW_SEC
    row = conn.execute(
        """
        SELECT COUNT(*) AS streams,
               COALESCE(SUM(est_kbps), 0) AS reserved_kbps,
               COALESCE(SUM(mode = 'download'), 0) AS downloads,
               COALESCE(SUM(user_id = ? AND mode != 'download'), 0) AS user_streams
        FROM playback_sessions WHERE ended_at IS NULL AND last_activity >= ?
        """,
        (user_id, since),
    ).fetchone()
    return dict(row)


def admission_refusal(usage: dict, download: bool) -> tuple[int, str, str] | None:
    """Refus indépendant de la source choisie : (statut HTTP, raison, message) ou None."""
    s = get_settings()
    if download and usage["downloads"] >= s.max_downloads:
        return 503, "downloads", f"{s.max_downloads} téléchargements déjà en cours, réessayer plus tard"
    if not download and usage["user_streams"] >= s.max_streams_per_user:
        return 429, "user_streams", f"limite de {s.max_streams_per_user} lectures simultanées par personne atteinte"
    if not download and usage["streams"] >= s.max_streams:
        return 503, "streams", "trop de lectures en cours sur le réseau, réessayer dans quelques minutes"
    return None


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


async def start_agent_session(
    node: sqlite3.Row | dict, node_id: str, session_id: str, source_id: str, mode: str, profile: str, audio_index: int | None = None
) -> bool:
    """Demande à l'agent de préparer la session HLS. False si plus d'emplacement libre (503).

    audio_index : piste choisie ; un agent antérieur à 0.7 l'ignore et prend la piste par défaut."""
    path = f"/internal/v1/hls/{session_id}"
    payload = {"source_id": source_id, "mode": mode, "profile": profile}
    if audio_index is not None:
        payload["audio_index"] = audio_index
    body = json.dumps(payload).encode()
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
    if body.audio_index is not None and not body.source_id:
        raise HTTPException(422, "audio_index désigne une piste d'une version précise : indiquer aussi source_id")
    if body.source_id:
        rows = [r for r in rows if r["id"] == body.source_id]
        if not rows:
            raise HTTPException(503, "cette version n'est pas disponible en ce moment : en choisir une autre")
    if not rows:
        raise HTTPException(503, "aucune source en ligne pour cet élément")
    audio_of = {r["id"]: pick_audio(tracks.get(r["id"], []), body) for r in rows}

    def rank(mode_src: tuple[str, sqlite3.Row]) -> tuple:
        mode, src = mode_src
        busy = mode == "transcode" and src["active_transcodes"] >= src["max_transcode_slots"]
        return (MODE_RANK[mode], busy, -(src["upload_mbps"] or 0), -(src["height"] or 0))

    ranked = sorted(((decide_mode(r, tracks.get(r["id"], []), body, audio_of[r["id"]]), r) for r in rows), key=rank)

    def _usage() -> dict:
        conn = connect()
        try:
            return admission_usage(conn, user["id"])
        finally:
            conn.close()

    usage = await asyncio.to_thread(_usage)
    refusal = admission_refusal(usage, body.download)
    if refusal:
        metrics.PLAY_REJECTIONS.labels(refusal[1]).inc()
        raise HTTPException(refusal[0], refusal[2])
    remaining_kbps = get_settings().egress_budget_kbps - usage["reserved_kbps"]

    session_id = str(uuid.uuid4())
    chosen: tuple[str, str | None, sqlite3.Row, int] | None = None
    slots_full = over_budget = False
    for mode, src in ranked:
        profile = None if mode not in HLS_MODES else ("remux" if mode == "remux" else transcode_profile(src, body))
        est = estimated_kbps(src, mode, profile, body.download)
        if est > remaining_kbps:
            over_budget = True  # une autre source (moins lourde) passera peut-être
            continue
        if not await probe_node(agents.client(), src["overlay_host"], src["api_port"], src["node_id"]):
            log.warning("source %s : nœud %r injoignable, essai suivant", src["id"], src["node_name"])
            await asyncio.to_thread(_record_probe_failure, src["node_id"])
            continue
        if mode in HLS_MODES:
            try:
                audio = audio_of[src["id"]]
                if not await start_agent_session(src, src["node_id"], session_id, src["id"], mode, profile,
                                                 audio["idx"] if audio is not None else None):
                    log.info("nœud %r : plus d'emplacement pour %s, essai suivant", src["node_name"], mode)
                    slots_full = True
                    continue
            except httpx.HTTPError as exc:
                log.warning("nœud %r : session %s refusée (%s), essai suivant", src["node_name"], mode, exc)
                continue
        chosen = (mode, profile, src, est)
        break
    if chosen is None:
        if slots_full:
            metrics.PLAY_REJECTIONS.labels("transcode_slots").inc()
            raise HTTPException(503, "tous les emplacements de transcodage sont occupés, réessayer dans quelques minutes")
        if over_budget:
            metrics.PLAY_REJECTIONS.labels("egress_budget").inc()
            raise HTTPException(503, "débit du réseau saturé, réessayer dans quelques minutes")
        metrics.PLAY_REJECTIONS.labels("unreachable").inc()
        raise HTTPException(503, "aucune source joignable pour cet élément")

    mode, profile, src, est = chosen
    audio = audio_of[src["id"]]
    audio_index = audio["idx"] if audio is not None and mode in HLS_MODES else None
    session_mode = "download" if body.download else mode
    player = "download" if body.download else body.player
    ts = now()

    def _create() -> int:
        conn = connect()
        try:
            conn.execute(
                "INSERT INTO playback_sessions(id, user_id, source_id, item_id, mode, player, profile, est_kbps, "
                "started_at, last_activity, audio_index) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, user["id"], src["id"], item_id, session_mode, player, profile, est, ts, ts, audio_index),
            )
            wp = conn.execute(
                "SELECT position_sec, completed FROM watch_progress WHERE user_id = ? AND item_id = ?", (user["id"], item_id)
            ).fetchone()
            t = conn.execute("SELECT title, kind FROM titles WHERE id = ?", (item["title_id"],)).fetchone()
            label = t["title"] if t else ""
            if item["season_number"] is not None:
                label += f" · S{item['season_number']:02d}E{item['episode_number']:02d}"
                if item["episode_title"]:
                    label += f" · {item['episode_title']}"
            return (wp["position_sec"] if wp and not wp["completed"] else 0), label
        finally:
            conn.close()

    resume, display_title = await asyncio.to_thread(_create)
    metrics.PLAYS.labels(session_mode).inc()
    token, exp = tokens.issue(session_id, src["id"], session_mode, TOKEN_TTL_SEC, profile, audio_index)
    urls = _urls(request, token, session_mode)
    log.info("lecture %s : source %s sur %r (%s %s)", session_id, src["id"], src["node_name"], session_mode, profile or "")
    return {
        "session_id": session_id,
        "mode": session_mode,
        "profile": profile,
        "node_name": src["node_name"],
        "source_id": src["id"],
        "duration_sec": item["duration_sec"],
        "resume_position_sec": resume,
        "title": display_title,
        "expires_at": exp,
        "alternatives": len(rows) - 1,
        "audio_index": audio["idx"] if audio is not None else None,
        "tracks": track_list(tracks.get(src["id"], []), urls["direct_url"].rsplit("/file", 1)[0]),
        **urls,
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
    token, exp = tokens.issue(session_id, s["source_id"], s["mode"], TOKEN_TTL_SEC, s["profile"], s["audio_index"])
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


@router.get("/me")
def me(user: sqlite3.Row = Depends(current_user)) -> dict:
    return {"id": user["id"], "name": user["display_name"], "role": user["role"]}


@router.get("/me/continue")
def continue_watching(user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
    """Éléments commencés et non terminés, les plus récents d'abord."""
    rows = conn.execute(
        """
        SELECT w.item_id, w.position_sec, w.updated_at, i.duration_sec, i.season_number, i.episode_number,
               i.episode_title, t.id AS title_id, t.title, t.kind, t.year, t.poster_path
        FROM watch_progress w JOIN items i ON i.id = w.item_id JOIN titles t ON t.id = i.title_id
        WHERE w.user_id = ? AND w.completed = 0 AND w.position_sec > 30
        ORDER BY w.updated_at DESC LIMIT 20
        """,
        (user["id"],),
    ).fetchall()
    return [
        {
            **{k: r[k] for k in ("item_id", "position_sec", "duration_sec", "title_id", "title", "kind", "year",
                                  "season_number", "episode_number", "episode_title")},
            "poster_url": image_url("w342", r["poster_path"]),
        }
        for r in rows
    ]


# --- Progression synchronisée (apps : lecture hors ligne, « déjà vu ») ----------------------------

PROGRESS_MAX_AGE_SEC = 90 * 86400


class ProgressEntry(BaseModel):
    item_id: str = Field(max_length=64)
    position_sec: int = Field(ge=0)
    completed: bool | None = None  # None : déduit de la position (comme pour le ping)
    at: int = Field(description="Horodatage (s) de l'appareil au moment où la position a été atteinte")


class ProgressIn(BaseModel):
    entries: list[ProgressEntry] = Field(max_length=500)


@router.post("/me/progress")
def push_progress(body: ProgressIn, user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """Positions enregistrées hors ligne par une app, envoyées au retour du réseau. La plus récente gagne,
    d'où qu'elle vienne (autre appareil, navigateur) ; un horodatage dans le futur est ramené à maintenant."""
    applied = ignored = 0
    ts_now = now()
    with transaction(conn):
        for e in body.entries:
            at = min(e.at, ts_now)
            item = conn.execute("SELECT duration_sec FROM items WHERE id = ?", (e.item_id,)).fetchone()
            if item is None or at < ts_now - PROGRESS_MAX_AGE_SEC:
                ignored += 1
                continue
            duration = item["duration_sec"]
            completed = e.completed if e.completed is not None else bool(duration) and e.position_sec >= duration * COMPLETED_RATIO
            cur = conn.execute(
                "UPDATE watch_progress SET position_sec = ?, completed = ?, updated_at = ? "
                "WHERE user_id = ? AND item_id = ? AND updated_at < ?",
                (e.position_sec, int(completed), at, user["id"], e.item_id, at),
            )
            if cur.rowcount == 0:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO watch_progress(user_id, item_id, position_sec, completed, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (user["id"], e.item_id, e.position_sec, int(completed), at),
                )
            if cur.rowcount:
                applied += 1
            else:
                ignored += 1  # une position plus récente existe déjà
    return {"applied": applied, "ignored": ignored}


@router.get("/me/progress")
def pull_progress(since: int = 0, user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
    """Positions et « déjà vu » de l'utilisateur modifiés depuis `since` (copie locale des apps)."""
    rows = conn.execute(
        "SELECT item_id, position_sec, completed, updated_at FROM watch_progress WHERE user_id = ? AND updated_at > ? "
        "ORDER BY updated_at",
        (user["id"], since),
    ).fetchall()
    return [dict(r) | {"completed": bool(r["completed"])} for r in rows]

