"""Métriques Prometheus (/metrics).

Compteurs incrémentés par le code, et jauges lues dans la base au moment de la collecte.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, generate_latest
from prometheus_client.core import GaugeMetricFamily

from .config import get_settings
from .db import connect, now

REGISTRY = CollectorRegistry()  # pas d'auto_describe : la collecte lit la base
PLAYS = Counter("mesh_plays_total", "Lectures démarrées", ["mode"], registry=REGISTRY)
PLAY_REJECTIONS = Counter("mesh_play_rejections_total", "Lectures refusées", ["reason"], registry=REGISTRY)
STREAM_BYTES = Counter("mesh_stream_bytes_total", "Octets relayés vers les utilisateurs", ["kind"], registry=REGISTRY)

ACTIVE_WINDOW_SEC = 180


class DatabaseCollector:
    def collect(self):
        conn = connect()
        try:
            nodes = GaugeMetricFamily("mesh_nodes", "Nœuds par état", labels=["status"])
            for status in ("online", "degraded", "offline"):
                n = conn.execute("SELECT COUNT(*) FROM nodes WHERE enabled = 1 AND status = ?", (status,)).fetchone()[0]
                nodes.add_metric([status], n)
            yield nodes

            node_tc = GaugeMetricFamily("mesh_node_active_transcodes", "Transcodages en cours par nœud", labels=["node"])
            node_src = GaugeMetricFamily("mesh_node_sources", "Fichiers présents par nœud", labels=["node"])
            for r in conn.execute(
                "SELECT n.name, n.active_transcodes, "
                "(SELECT COUNT(*) FROM sources s WHERE s.node_id = n.id AND s.present = 1) AS sources FROM nodes n WHERE n.enabled = 1"  # nœuds retirés : plus suivis
            ):
                node_tc.add_metric([r["name"]], r["active_transcodes"])
                node_src.add_metric([r["name"]], r["sources"])
            yield node_tc
            yield node_src

            sessions = GaugeMetricFamily("mesh_active_sessions", "Lectures actives par mode", labels=["mode"])
            reserved = 0
            since = now() - ACTIVE_WINDOW_SEC
            counts = {m: 0 for m in ("direct", "remux", "transcode", "download")}
            for r in conn.execute(
                "SELECT mode, COUNT(*) AS n, COALESCE(SUM(est_kbps), 0) AS kbps FROM playback_sessions "
                "WHERE ended_at IS NULL AND last_activity >= ? GROUP BY mode",
                (since,),
            ):
                counts[r["mode"]] = r["n"]
                reserved += r["kbps"]
            for mode, n in counts.items():
                sessions.add_metric([mode], n)
            yield sessions
            yield GaugeMetricFamily("mesh_reserved_kbps", "Débit réservé par les lectures actives", value=reserved)
            yield GaugeMetricFamily("mesh_egress_budget_kbps", "Budget de débit sortant", value=get_settings().egress_budget_kbps)

            titles = GaugeMetricFamily("mesh_titles", "Œuvres disponibles au catalogue", labels=["kind"])
            for r in conn.execute(
                "SELECT t.kind, COUNT(DISTINCT t.id) AS n FROM titles t JOIN items i ON i.title_id = t.id "
                "JOIN sources s ON s.item_id = i.id WHERE s.present = 1 GROUP BY t.kind"
            ):
                titles.add_metric([r["kind"]], r["n"])
            yield titles
            yield GaugeMetricFamily(
                "mesh_users", "Comptes utilisateurs", value=conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            )
        finally:
            conn.close()


REGISTRY.register(DatabaseCollector())
router = APIRouter(include_in_schema=False)


@router.get("/metrics")
def metrics(authorization: str | None = Header(default=None)) -> Response:
    token = get_settings().metrics_token
    if token and not (authorization and hmac.compare_digest(authorization, f"Bearer {token}")):
        raise HTTPException(401, "jeton de métriques invalide")
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
