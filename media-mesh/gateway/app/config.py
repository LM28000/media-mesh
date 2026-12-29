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
    public_app_url: str | None
    cookie_secure: bool
    oidc_issuer: str | None
    oidc_client_id: str | None
    oidc_client_secret: str | None
    oidc_users_group: str | None
    oidc_admins_group: str | None
    egress_budget_kbps: int
    max_streams: int
    max_streams_per_user: int
    max_downloads: int
    download_max_kbps: int
    metrics_token: str | None

    @property
    def oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret and self.public_app_url)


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
        # URL publique de l'interface (https://app.du-cray.eu) : redirection OIDC et CORS des flux.
        public_app_url=(os.environ.get("MESH_PUBLIC_APP_URL") or "").rstrip("/") or None,
        cookie_secure=os.environ.get("MESH_COOKIE_SECURE", "true").lower() != "false",
        oidc_issuer=os.environ.get("OIDC_ISSUER") or None,
        oidc_client_id=os.environ.get("OIDC_CLIENT_ID") or None,
        oidc_client_secret=os.environ.get("OIDC_CLIENT_SECRET") or None,
        oidc_users_group=os.environ.get("OIDC_USERS_GROUP", "media-mesh-users") or None,
        oidc_admins_group=os.environ.get("OIDC_ADMINS_GROUP", "media-mesh-admins") or None,
        egress_budget_kbps=int(float(os.environ.get("MESH_EGRESS_BUDGET_MBPS", "500")) * 1000),
        max_streams=int(os.environ.get("MESH_MAX_CONCURRENT_STREAMS", "30")),
        max_streams_per_user=int(os.environ.get("MESH_MAX_STREAMS_PER_USER", "2")),
        max_downloads=int(os.environ.get("MESH_MAX_CONCURRENT_DOWNLOADS", "2")),
        download_max_kbps=int(float(os.environ.get("MESH_DOWNLOAD_MAX_MBPS", "50")) * 1000),
        metrics_token=os.environ.get("MESH_METRICS_TOKEN") or None,
    )
