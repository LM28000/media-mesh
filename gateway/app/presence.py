"""Présence des nœuds.

Deux signaux complémentaires :
- heartbeat (agent -> gateway, toutes les 15 s) : sans heartbeat depuis 45 s, le nœud passe « offline » ;
- sonde (gateway -> agent, toutes les 15 s) : si la gateway ne joint pas l'agent 2 fois de suite alors que
  ses heartbeats arrivent, le nœud passe « degraded » (il ne peut pas servir de flux). Une sonde réussie le
  repasse « online ».
Seuls les nœuds « online » comptent comme sources disponibles.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3

import httpx

from . import agents
from .config import get_settings
from .db import connect, now

log = logging.getLogger("mesh.presence")

PRESENCE_TICK_SEC = 5
PROBE_INTERVAL_SEC = 15
PROBE_TIMEOUT_SEC = 2
DEGRADE_AFTER_FAILURES = 2


def mark_stale_nodes_offline(conn: sqlite3.Connection, offline_after_sec: int, at: int | None = None) -> list[str]:
    limit = (at if at is not None else now()) - offline_after_sec
    rows = conn.execute(
        "UPDATE nodes SET status = 'offline' WHERE status != 'offline' "
        "AND (last_heartbeat IS NULL OR last_heartbeat < ?) RETURNING name",
        (limit,),
    ).fetchall()
    return [r["name"] for r in rows]


def nodes_to_probe(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, name, overlay_host, api_port, status FROM nodes "
        "WHERE status IN ('online', 'degraded') AND enabled = 1 AND overlay_host IS NOT NULL"
    ).fetchall()


def record_probe(conn: sqlite3.Connection, node_id: str, ok: bool, at: int | None = None) -> str | None:
    """Enregistre le résultat d'une sonde et renvoie le statut résultant."""
    ts = at if at is not None else now()
    if ok:
        row = conn.execute(
            "UPDATE nodes SET probe_failures = 0, last_probe_at = ?, "
            "status = CASE WHEN status = 'degraded' THEN 'online' ELSE status END "
            "WHERE id = ? RETURNING status",
            (ts, node_id),
        ).fetchone()
    else:
        row = conn.execute(
            "UPDATE nodes SET probe_failures = probe_failures + 1, last_probe_at = ?, "
            "status = CASE WHEN status = 'online' AND probe_failures + 1 >= ? THEN 'degraded' ELSE status END "
            "WHERE id = ? RETURNING status",
            (ts, DEGRADE_AFTER_FAILURES, node_id),
        ).fetchone()
    return row["status"] if row else None


async def probe_node(client: httpx.AsyncClient, host: str, port: int, node_id: str) -> bool:
    """Sonde signée : réussit seulement si l'agent joint à cette adresse EST ce nœud (il vérifie la signature
    avec son propre secret et renvoie son node_id). Un autre service, ou un autre agent, échoue."""
    url_host = f"[{host}]" if ":" in host else host
    path = "/internal/v1/whoami"
    try:
        r = await client.get(f"http://{url_host}:{port}{path}", headers=agents.signed_headers(node_id, "GET", path),
                             timeout=PROBE_TIMEOUT_SEC)
        return r.status_code == 200 and r.json().get("node_id") == node_id
    except (httpx.HTTPError, ValueError):
        return False


async def presence_loop() -> None:
    offline_after = get_settings().offline_after_sec

    def _tick() -> list[str]:
        conn = connect()
        try:
            return mark_stale_nodes_offline(conn, offline_after)
        finally:
            conn.close()

    while True:
        try:
            for name in await asyncio.to_thread(_tick):
                log.warning("nœud %r hors ligne (plus de heartbeat depuis %ds)", name, offline_after)
        except Exception:
            log.exception("échec de la boucle de présence")
        await asyncio.sleep(PRESENCE_TICK_SEC)


async def probe_loop() -> None:
    def _targets() -> list[sqlite3.Row]:
        conn = connect()
        try:
            return nodes_to_probe(conn)
        finally:
            conn.close()

    def _record(results: list[tuple[sqlite3.Row, bool]]) -> list[tuple[str, str, str | None]]:
        conn = connect()
        try:
            return [(n["name"], n["status"], record_probe(conn, n["id"], ok)) for n, ok in results]
        finally:
            conn.close()

    async with httpx.AsyncClient() as client:
        while True:
            try:
                targets = await asyncio.to_thread(_targets)
                oks = await asyncio.gather(*(probe_node(client, n["overlay_host"], n["api_port"], n["id"]) for n in targets))
                for name, before, after in await asyncio.to_thread(_record, list(zip(targets, oks, strict=True))):
                    if after and after != before:
                        log.warning("nœud %r : %s -> %s (sonde)", name, before, after)
            except Exception:
                log.exception("échec de la boucle de sonde")
            await asyncio.sleep(PROBE_INTERVAL_SEC)
