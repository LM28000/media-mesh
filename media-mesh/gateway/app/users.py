"""Utilisateur courant.

Jalon 3 : compte de développement unique (MESH_DEV_USER). L'authentification OIDC Authentik
remplacera cette dépendance au Jalon 5 sans changer les routes qui l'utilisent.
"""

from __future__ import annotations

import sqlite3
import uuid

from fastapi import Depends, HTTPException

from .config import get_settings
from .db import get_conn, now


def current_user(conn: sqlite3.Connection = Depends(get_conn)) -> sqlite3.Row:
    dev = get_settings().dev_user
    if not dev:
        raise HTTPException(401, "authentification requise")
    sub = f"dev:{dev}"
    conn.execute(
        "INSERT OR IGNORE INTO users(id, oidc_sub, display_name, role, created_at) VALUES (?, ?, ?, 'admin', ?)",
        (str(uuid.uuid4()), sub, dev, now()),
    )
    return conn.execute("SELECT * FROM users WHERE oidc_sub = ?", (sub,)).fetchone()
