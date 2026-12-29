"""Utilisateur courant : jeton d'appareil (applications), session web OIDC, ou compte de développement (MESH_DEV_USER)."""

from __future__ import annotations

import hashlib
import sqlite3
import uuid

from fastapi import Depends, HTTPException, Request

from .config import get_settings
from .db import get_conn, now
from .oidc import SESSION_COOKIE, user_from_cookie

DEVICE_TTL_SEC = 90 * 86400
DEVICE_TOKEN_PREFIX = "mmd_"


def hash_device_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def user_from_bearer(conn: sqlite3.Connection, request: Request) -> sqlite3.Row | None:
    """Jeton d'appareil (« Authorization: Bearer mmd_… »). Durée glissante : prolongé à l'usage."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    raw = header[7:].strip()
    if not raw.startswith(DEVICE_TOKEN_PREFIX):
        return None
    row = conn.execute(
        "SELECT u.*, d.id AS device_id, d.last_seen AS device_last_seen, d.app_version AS device_app_version "
        "FROM devices d JOIN users u ON u.id = d.user_id WHERE d.token_hash = ? AND d.expires_at > ?",
        (hash_device_token(raw), now()),
    ).fetchone()
    if row is None:
        raise HTTPException(401, "jeton d'appareil invalide ou révoqué : reconnecte l'application")
    app_version = (request.headers.get("x-mesh-app") or "")[:40] or None
    if row["device_last_seen"] < now() - 300 or (app_version and app_version != row["device_app_version"]):
        conn.execute(
            "UPDATE devices SET last_seen = ?, expires_at = ?, app_version = COALESCE(?, app_version) WHERE id = ?",
            (now(), now() + DEVICE_TTL_SEC, app_version, row["device_id"]),
        )
    return row


def current_user(request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> sqlite3.Row:
    user = user_from_bearer(conn, request) or user_from_cookie(conn, request.cookies.get(SESSION_COOKIE))
    if user is not None:
        if user["disabled"]:
            raise HTTPException(403, "compte désactivé")
        return user
    dev = get_settings().dev_user
    if not dev:
        raise HTTPException(401, "connexion requise")
    sub = f"dev:{dev}"
    conn.execute(
        "INSERT OR IGNORE INTO users(id, oidc_sub, display_name, role, created_at) VALUES (?, ?, ?, 'admin', ?)",
        (str(uuid.uuid4()), sub, dev, now()),
    )
    return conn.execute("SELECT * FROM users WHERE oidc_sub = ?", (sub,)).fetchone()


def require_admin_user(user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
    if user["role"] != "admin":
        raise HTTPException(403, "réservé aux administrateurs")
    return user
