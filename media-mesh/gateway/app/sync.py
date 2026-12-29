"""API agent -> gateway : enrôlement, heartbeat, synchronisation par générations, présence."""

from __future__ import annotations

import ipaddress
import logging
import sqlite3
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from . import library
from .auth import hash_token, node_secret, require_agent
from .config import get_settings
from .db import connect, get_conn, now, transaction

log = logging.getLogger("mesh.sync")
router = APIRouter(prefix="/agent/v1", tags=["agent"])


class EnrollIn(BaseModel):
    join_token: str = Field(min_length=8, max_length=200)
    name: str = Field(min_length=1, max_length=80)


class HeartbeatIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    agent_version: str | None = Field(default=None, max_length=40)
    api_port: int = Field(default=8787, ge=1, le=65535)
    active_transcodes: int = Field(default=0, ge=0)
    max_transcode_slots: int = Field(default=1, ge=0, le=32)
    cpu_load: float | None = None
    scan_state: str | None = Field(default=None, max_length=40)
    advertise_host: str | None = Field(default=None, max_length=64)


# Plages du réseau privé Tailscale/Headscale : seule adresse qu'un agent peut déclarer.
TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def overlay_host(declared: str | None, observed: str | None) -> str | None:
    """Adresse à laquelle la gateway joindra l'agent.

    Par défaut l'adresse observée. Derrière un routeur de sous-réseau Tailscale, elle est remplacée par la
    passerelle Docker (NAT) : l'agent déclare alors son IP du réseau privé, acceptée seulement dans ces
    plages. Une adresse déclarée à tort ne sert à rien : la sonde exige la preuve d'identité du nœud.
    """
    if declared:
        try:
            ip = ipaddress.ip_address(declared)
        except ValueError:
            ip = None
        if ip is not None and any(ip in net for net in TAILNET_NETS):
            return str(ip)
        log.warning("adresse déclarée refusée (hors réseau privé) : %r", declared)
    return observed


class TrackIn(BaseModel):
    kind: Literal["audio", "subtitle"]
    idx: int
    codec: str | None = None
    language: str | None = None
    channels: int | None = None
    is_default: bool = False
    is_forced: bool = False
    external_rel_path: str | None = None


class ParsedIn(BaseModel):
    kind: Literal["movie", "episode"]
    title: str = Field(min_length=1, max_length=300)
    year: int | None = Field(default=None, ge=1870, le=2100)
    season: int | None = Field(default=None, ge=0)
    episode: int | None = Field(default=None, ge=0)
    tmdb_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _episode_numbers(self) -> ParsedIn:
        if self.kind == "episode" and (self.season is None or self.episode is None):
            raise ValueError("un épisode doit avoir une saison et un numéro")
        if self.kind == "movie":
            self.season = self.episode = None
        return self


class FileIn(BaseModel):
    rel_path: str = Field(min_length=1, max_length=1024)
    size_bytes: int = Field(ge=0)
    mtime: int
    quick_hash: str = Field(min_length=8, max_length=128)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    container: str | None = None
    video_codec: str | None = None
    video_profile: str | None = None
    bit_depth: int | None = None
    width: int | None = None
    height: int | None = None
    hdr: str | None = None
    bitrate_kbps: int | None = None
    duration_sec: int | None = None
    tracks: list[TrackIn] = Field(default_factory=list)
    parsed: ParsedIn


class BatchIn(BaseModel):
    generation: int
    files: list[FileIn] = Field(max_length=1000)


class CommitIn(BaseModel):
    generation: int
    total_files: int = Field(ge=0)


# --- Enrôlement ----------------------------------------------------------------------------


def bootstrap_join_tokens() -> None:
    """Jetons d'enrôlement fournis par l'environnement (réutilisables, pour le dev)."""
    tokens = get_settings().bootstrap_join_tokens
    if not tokens:
        return
    conn = connect()
    try:
        for token in tokens:
            conn.execute(
                "INSERT OR IGNORE INTO join_tokens(token_hash, label, max_uses, created_at) VALUES (?, 'bootstrap', NULL, ?)",
                (hash_token(token), now()),
            )
    finally:
        conn.close()


@router.post("/enroll")
def enroll(body: EnrollIn, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    with transaction(conn):
        row = conn.execute("SELECT * FROM join_tokens WHERE token_hash = ?", (hash_token(body.join_token),)).fetchone()
        if row is None:
            raise HTTPException(403, "jeton d'enrôlement inconnu")
        if row["expires_at"] is not None and row["expires_at"] < now():
            raise HTTPException(403, "jeton d'enrôlement expiré")
        if row["max_uses"] is not None and row["uses"] >= row["max_uses"]:
            raise HTTPException(403, "jeton d'enrôlement déjà utilisé")
        node_id = str(uuid.uuid4())
        conn.execute("INSERT INTO nodes(id, name, created_at) VALUES (?, ?, ?)", (node_id, body.name, now()))
        conn.execute("UPDATE join_tokens SET uses = uses + 1 WHERE token_hash = ?", (row["token_hash"],))
    log.info("nœud enrôlé node_id=%s name=%r", node_id, body.name)
    return {"node_id": node_id, "node_secret": node_secret(node_id)}


# --- Heartbeat & présence ------------------------------------------------------------------


@router.post("/heartbeat")
def heartbeat(
    body: HeartbeatIn,
    request: Request,
    node_id: str = Depends(require_agent),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    ts = now()
    with transaction(conn):
        # Upsert : un agent correctement signé mais inconnu (gateway reconstruite) est recréé.
        conn.execute(
            """
            INSERT INTO nodes(id, name, overlay_host, api_port, status, last_heartbeat, agent_version,
                              max_transcode_slots, active_transcodes, cpu_load, scan_state, created_at)
            VALUES (:id, :insert_name, :overlay_host, :api_port, 'online', :ts, :agent_version,
                    :max_transcode_slots, :active_transcodes, :cpu_load, :scan_state, :ts)
            ON CONFLICT(id) DO UPDATE SET
                name = COALESCE(:name, nodes.name),
                overlay_host = excluded.overlay_host,
                api_port = excluded.api_port,
                -- Un heartbeat prouve que l'agent joint la gateway, pas l'inverse : « degraded »
                -- n'est levé que par une sonde réussie (presence.py).
                status = CASE WHEN nodes.status = 'degraded' THEN 'degraded' ELSE 'online' END,
                last_heartbeat = excluded.last_heartbeat,
                agent_version = excluded.agent_version,
                max_transcode_slots = excluded.max_transcode_slots,
                active_transcodes = excluded.active_transcodes,
                cpu_load = excluded.cpu_load,
                scan_state = excluded.scan_state
            """,
            {
                **body.model_dump(exclude={"advertise_host"}),
                "id": node_id,
                "insert_name": body.name or f"node-{node_id[:8]}",
                # Adresse observée plutôt que déclarée : évite qu'un agent fasse sonder un hôte arbitraire.
                "overlay_host": overlay_host(body.advertise_host, request.client.host if request.client else None),
                "ts": ts,
            },
        )
        row = conn.execute("SELECT sync_generation, enabled FROM nodes WHERE id = ?", (node_id,)).fetchone()
    return {"committed_generation": row["sync_generation"], "enabled": bool(row["enabled"]), "server_time": ts}


# --- Synchronisation -----------------------------------------------------------------------


def _require_node(conn: sqlite3.Connection, node_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
    if row is None:
        raise HTTPException(409, "nœud inconnu : envoyer un heartbeat avant de synchroniser")
    return row


def _require_open_generation(conn: sqlite3.Connection, node_id: str, generation: int) -> None:
    node = _require_node(conn, node_id)
    if node["sync_open_generation"] != generation:
        raise HTTPException(409, "génération de synchronisation périmée ou non ouverte")


@router.post("/sync/begin")
def sync_begin(node_id: str = Depends(require_agent), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    with transaction(conn):
        node = _require_node(conn, node_id)
        if not node["enabled"]:
            raise HTTPException(403, "serveur retiré du réseau par l'administrateur")
        generation = max(node["sync_generation"], node["sync_open_generation"] or 0) + 1
        conn.execute("UPDATE nodes SET sync_open_generation = ? WHERE id = ?", (generation, node_id))
    return {"generation": generation}


def upsert_file(conn: sqlite3.Connection, node_id: str, generation: int, f: FileIn) -> str:
    p = f.parsed
    title_kind = "movie" if p.kind == "movie" else "series"
    title_id = library.resolve_title(conn, title_kind, p.title, p.year, p.tmdb_id)
    item_id = library.resolve_item(conn, title_id, p.season, p.episode, f.duration_sec)
    sid = library.source_id(node_id, f.rel_path)
    conn.execute(
        """
        INSERT INTO sources(id, item_id, node_id, rel_path, size_bytes, mtime, quick_hash, sha256, container, video_codec,
                            video_profile, bit_depth, width, height, hdr, bitrate_kbps, duration_sec, present, last_seen_gen)
        VALUES (:id, :item_id, :node_id, :rel_path, :size_bytes, :mtime, :quick_hash, :sha256, :container, :video_codec,
                :video_profile, :bit_depth, :width, :height, :hdr, :bitrate_kbps, :duration_sec, 1, :gen)
        ON CONFLICT(node_id, rel_path) DO UPDATE SET
            item_id = excluded.item_id, size_bytes = excluded.size_bytes, mtime = excluded.mtime,
            sha256 = COALESCE(excluded.sha256, CASE WHEN sources.quick_hash = excluded.quick_hash THEN sources.sha256 END),
            quick_hash = excluded.quick_hash, container = excluded.container, video_codec = excluded.video_codec,
            video_profile = excluded.video_profile, bit_depth = excluded.bit_depth, width = excluded.width,
            height = excluded.height, hdr = excluded.hdr, bitrate_kbps = excluded.bitrate_kbps,
            duration_sec = excluded.duration_sec, present = 1, last_seen_gen = excluded.last_seen_gen
        """,
        {
            **f.model_dump(exclude={"tracks", "parsed"}),
            "id": sid,
            "item_id": item_id,
            "node_id": node_id,
            "gen": generation,
        },
    )
    conn.execute("DELETE FROM source_tracks WHERE source_id = ?", (sid,))
    conn.executemany(
        "INSERT OR REPLACE INTO source_tracks(source_id, kind, idx, codec, language, channels, is_default, is_forced, external_rel_path) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (sid, t.kind, t.idx, t.codec, t.language, t.channels, int(t.is_default), int(t.is_forced), t.external_rel_path)
            for t in f.tracks
        ],
    )
    return sid


@router.post("/sync/batch")
def sync_batch(body: BatchIn, node_id: str = Depends(require_agent), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    with transaction(conn):
        _require_open_generation(conn, node_id, body.generation)
        for f in body.files:
            upsert_file(conn, node_id, body.generation, f)
    return {"accepted": len(body.files)}


@router.post("/sync/commit")
def sync_commit(body: CommitIn, node_id: str = Depends(require_agent), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    with transaction(conn):
        _require_open_generation(conn, node_id, body.generation)
        seen = conn.execute(
            "SELECT COUNT(*) FROM sources WHERE node_id = ? AND last_seen_gen = ?", (node_id, body.generation)
        ).fetchone()[0]
        if seen != body.total_files:
            raise HTTPException(409, f"synchronisation incomplète : {seen} fichiers reçus sur {body.total_files} annoncés")
        removed = conn.execute(
            "UPDATE sources SET present = 0 WHERE node_id = ? AND present = 1 AND last_seen_gen < ?",
            (node_id, body.generation),
        ).rowcount
        conn.execute(
            "UPDATE nodes SET sync_generation = ?, sync_open_generation = NULL, last_sync_at = ? WHERE id = ?",
            (body.generation, now(), node_id),
        )
    log.info("sync terminée node_id=%s generation=%d fichiers=%d retirés=%d", node_id, body.generation, seen, removed)
    return {"generation": body.generation, "files": seen, "marked_absent": removed}
