"""Point d'entrée de la gateway Media Mesh."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager

from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import agents, catalog, devices, images, metadata, metrics, oidc, playback, presence, stream, sync
from .auth import hash_token, require_admin
from .config import get_settings
from .db import connect, init_db, now, transaction

__version__ = "0.6.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("mesh.gateway")


class MaskStreamTokens(logging.Filter):
    """Les jetons de lecture sont dans le chemin des URL : on les masque dans les journaux d'accès."""

    PATTERN = re.compile(r"/s/[^/\s]+/")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self.PATTERN.sub("/s/***/", a) if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(MaskStreamTokens())


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    settings = get_settings()
    if settings.dev_user:
        logging.getLogger("mesh").warning(
            "MESH_DEV_USER=%r : toute personne qui atteint la gateway est connectée sans mot de passe. "
            "À n'utiliser qu'en développement.", settings.dev_user
        )
    if not settings.oidc_enabled and not settings.dev_user:
        logging.getLogger("mesh").warning("OIDC non configuré : personne ne peut se connecter")
    sync.bootstrap_join_tokens()
    agents.start()
    tasks = [
        asyncio.create_task(presence.presence_loop()),
        asyncio.create_task(presence.probe_loop()),
        asyncio.create_task(metadata.enrichment_loop()),
        asyncio.create_task(playback.session_reaper_loop()),
    ]
    yield
    for t in tasks:
        t.cancel()
    await agents.stop()


app = FastAPI(title="Media Mesh Gateway", version=__version__, lifespan=lifespan)
app.include_router(sync.router)
app.include_router(catalog.router)
app.include_router(playback.router)
app.include_router(stream.router)
app.include_router(oidc.router)
app.include_router(devices.auth_router)
app.include_router(devices.api_router)
app.include_router(images.router)
app.include_router(metrics.router)

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _origin(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@app.middleware("http")
async def web_security(request: Request, call_next):
    """CSRF, CORS des flux et en-têtes de sécurité.

    CSRF : une requête qui modifie quelque chose et s'appuie sur le cookie de session doit porter
    l'en-tête X-Mesh-Client. Un autre site ne peut pas l'ajouter sans pré-vérification CORS, que la
    gateway ne lui accorde jamais. Les agents (HMAC) et l'API d'administration (Bearer) n'ont pas de cookie.
    """
    settings = get_settings()
    path = request.url.path
    app_origin = _origin(settings.public_app_url)
    is_stream = path.startswith("/s/")
    if is_stream and request.method == "OPTIONS":
        resp = Response(status_code=204)
    elif (
        request.method in UNSAFE_METHODS
        and oidc.SESSION_COOKIE in request.cookies
        and request.headers.get("x-mesh-client") != "web"
    ):
        return JSONResponse({"detail": "requête refusée (protection CSRF)"}, status_code=403)
    else:
        resp = await call_next(request)
    if is_stream:
        # Le lecteur (hls.js) tourne sur app.<domaine> et lit les flux sur stream.<domaine>.
        if app_origin:
            resp.headers["access-control-allow-origin"] = app_origin
            resp.headers["vary"] = "Origin"
        resp.headers["access-control-allow-headers"] = "Range"
        resp.headers["access-control-expose-headers"] = "Content-Range, Content-Length, Accept-Ranges"
        resp.headers["referrer-policy"] = "no-referrer"
        return resp
    resp.headers.setdefault("x-content-type-options", "nosniff")
    resp.headers.setdefault("referrer-policy", "same-origin")
    if resp.headers.get("content-type", "").startswith("text/html"):
        stream_origin = _origin(settings.public_stream_url) or ""
        resp.headers["content-security-policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; "
            f"media-src 'self' blob: {stream_origin}; connect-src 'self' {stream_origin}; "
            "worker-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        ).replace("  ", " ")
        resp.headers["x-frame-options"] = "DENY"
    return resp


# Version d'API des apps : montée seulement quand un changement casse les apps existantes. Les apps plus anciennes
# que MIN_APP_VERSION demandent à être mises à jour (la gateway N accepte l'app N-1, comme pour les agents).
API_VERSION = 1
MIN_APP_VERSION = "0.1.0"


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    return {"status": "ok", "version": __version__, "api_version": API_VERSION, "min_app_version": MIN_APP_VERSION}


class JoinTokenIn(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    ttl_hours: int = Field(default=72, ge=1, le=24 * 30)


@app.post("/api/v1/admin/join-tokens", dependencies=[Depends(require_admin)], tags=["admin"])
def create_join_token(body: JoinTokenIn) -> dict:
    """Crée un jeton d'enrôlement à usage unique, à transmettre au membre qui installe un agent."""
    token = secrets.token_urlsafe(24)
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO join_tokens(token_hash, label, max_uses, expires_at, created_at) VALUES (?, ?, 1, ?, ?)",
            (hash_token(token), body.label, now() + body.ttl_hours * 3600, now()),
        )
    finally:
        conn.close()
    return {"join_token": token, "expires_in_hours": body.ttl_hours}


@app.get("/api/v1/admin/nodes", dependencies=[Depends(require_admin)], tags=["admin"])
def admin_list_nodes() -> list[dict]:
    """Serveurs actifs avec leur identifiant et leur adresse (pour `./mesh status` et `./mesh retirer`)."""
    conn = connect()
    try:
        rows = conn.execute(
            """
            SELECT n.id, n.name, n.status, n.last_heartbeat, n.agent_version, n.overlay_host, n.last_sync_at,
                   (SELECT COUNT(*) FROM sources s WHERE s.node_id = n.id AND s.present = 1) AS sources
            FROM nodes n WHERE n.enabled = 1 ORDER BY n.name COLLATE NOCASE
            """
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


@app.delete("/api/v1/admin/nodes/{node_id}", dependencies=[Depends(require_admin)], tags=["admin"])
def remove_node(node_id: str) -> dict:
    """Retire un serveur du réseau : ses fichiers quittent le catalogue, et il ne peut plus se synchroniser.

    Les œuvres qui n'existaient que chez lui disparaissent (avec la progression de lecture associée).
    Arrêter l'agent du membre et révoquer sa machine dans Headscale (`./mesh retirer` le fait, voir docs/exploitation.md).
    """
    conn = connect()
    try:
        with transaction(conn):
            if conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node_id,)).fetchone() is None:
                raise HTTPException(404, "serveur inconnu")
            conn.execute(
                "DELETE FROM playback_sessions WHERE source_id IN (SELECT id FROM sources WHERE node_id = ?)", (node_id,)
            )
            sources = conn.execute("DELETE FROM sources WHERE node_id = ?", (node_id,)).rowcount
            conn.execute(
                "UPDATE nodes SET enabled = 0, status = 'offline', sync_open_generation = NULL WHERE id = ?", (node_id,)
            )
            items = conn.execute("DELETE FROM items WHERE id NOT IN (SELECT item_id FROM sources)").rowcount
            titles = conn.execute("DELETE FROM titles WHERE id NOT IN (SELECT title_id FROM items)").rowcount
    finally:
        conn.close()
    log.info("serveur %s retiré : %d fichiers, %d éléments, %d œuvres", node_id, sources, items, titles)
    return {"node_id": node_id, "removed_sources": sources, "removed_items": items, "removed_titles": titles}


# Interface web (SPA), servie en dernier : toutes les routes ci-dessus restent prioritaires.
_web_dir = Path(os.environ.get("MESH_WEB_DIR", "/srv/web"))
if not _web_dir.is_dir():
    _web_dir = Path(__file__).resolve().parents[2] / "web"  # dépôt (développement, tests)
if _web_dir.is_dir():
    app.mount("/", StaticFiles(directory=_web_dir, html=True), name="web")
