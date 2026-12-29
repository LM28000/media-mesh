"""Authentification des agents (HMAC) et de l'administrateur.

Le secret d'un nœud est dérivé de la clé maître : HMAC(master_key, "mesh-node:" + node_id).
La gateway ne stocke donc aucun secret de nœud, et une gateway reconstruite avec la même
clé maître reconnaît immédiatement les agents déjà enrôlés.
"""

from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import Header, HTTPException, Request

from .config import get_settings

MAX_CLOCK_SKEW_SEC = 60


def node_secret(node_id: str) -> str:
    key = get_settings().master_key.encode()
    return hmac.new(key, f"mesh-node:{node_id}".encode(), hashlib.sha256).hexdigest()


def signature(secret: str, method: str, path: str, ts: int, body: bytes) -> str:
    message = f"{method.upper()}\n{path}\n{ts}\n{hashlib.sha256(body).hexdigest()}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def require_agent(request: Request) -> str:
    """Vérifie la signature d'une requête agent et renvoie son node_id."""
    node_id = request.headers.get("x-mesh-node")
    ts_raw = request.headers.get("x-mesh-ts")
    sig = request.headers.get("x-mesh-signature")
    if not (node_id and ts_raw and sig):
        raise HTTPException(401, "signature agent manquante")
    try:
        ts = int(ts_raw)
    except ValueError:
        raise HTTPException(401, "horodatage invalide") from None
    if abs(time.time() - ts) > MAX_CLOCK_SKEW_SEC:
        raise HTTPException(401, "horodatage hors tolérance (horloge désynchronisée ?)")
    body = await request.body()
    expected = signature(node_secret(node_id), request.method, request.url.path, ts, body)
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(401, "signature agent invalide")
    return node_id


def require_admin(authorization: str | None = Header(default=None)) -> None:
    token = get_settings().admin_token
    if not token:
        raise HTTPException(403, "API d'administration désactivée (MESH_ADMIN_TOKEN absent)")
    if not authorization or not hmac.compare_digest(authorization, f"Bearer {token}"):
        raise HTTPException(401, "jeton administrateur invalide")
