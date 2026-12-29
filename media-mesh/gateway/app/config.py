"""Configuration de la gateway, lue depuis l'environnement."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class Settings:
    db_path: str
    master_key: str
    admin_token: str | None
    bootstrap_join_tokens: tuple[str, ...]
    offline_after_sec: int
    tmdb_api_key: str | None
    tmdb_language: str
    dev_user: str | None
    public_stream_url: str | None


@lru_cache
def get_settings() -> Settings:
    master_key = os.environ.get("MESH_MASTER_KEY", "")
    if len(master_key) < 32:
        raise RuntimeError("MESH_MASTER_KEY doit faire au moins 32 caractères")
    tokens = tuple(t.strip() for t in os.environ.get("MESH_BOOTSTRAP_JOIN_TOKENS", "").split(",") if t.strip())
    return Settings(
        db_path=os.environ.get("MESH_DB_PATH", "/data/gateway.db"),
        master_key=master_key,
        admin_token=os.environ.get("MESH_ADMIN_TOKEN") or None,
        bootstrap_join_tokens=tokens,
        offline_after_sec=int(os.environ.get("MESH_OFFLINE_AFTER_SEC", "45")),
        tmdb_api_key=os.environ.get("TMDB_API_KEY") or None,
        tmdb_language=os.environ.get("TMDB_LANGUAGE", "fr-FR"),
        # Compte de développement utilisé tant que l'authentification OIDC (Jalon 5) n'existe pas.
        dev_user=os.environ.get("MESH_DEV_USER") or None,
        # Base des URL de flux (https://stream.du-cray.eu en production). Par défaut : l'URL de la requête.
        public_stream_url=(os.environ.get("MESH_PUBLIC_STREAM_URL") or "").rstrip("/") or None,
    )
