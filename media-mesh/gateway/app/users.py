"""Utilisateur courant : session web OIDC, ou compte de développement (MESH_DEV_USER) en dev."""

from __future__ import annotations

import sqlite3
import uuid

from fastapi import Depends, HTTPException, Request

from .config import get_settings
from .db import get_conn, now
from .oidc import SESSION_COOKIE, user_from_cookie


def current_user(request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> sqlite3.Row:
    user = user_from_cookie(conn, request.cookies.get(SESSION_COOKIE))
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
