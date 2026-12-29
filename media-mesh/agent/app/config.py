"""Configuration de l'agent, lue depuis l'environnement."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class Library:
    label: str  # préfixe des chemins relatifs envoyés à la gateway, unique par agent
    kind: str  # movie | series | auto
    path: str


@dataclass(frozen=True)
class Settings:
    gateway_urls: tuple[str, ...]
    join_token: str | None
    node_name: str
    libraries: tuple[Library, ...]
    state_dir: str
    api_port: int
    heartbeat_sec: int
    scan_interval_sec: int
    probe_workers: int
    max_transcode_slots: int
    max_remux_sessions: int
    transcode_threads: int
    hls_tmp_dir: str
    advertise_host: str | None = None


def parse_libraries(raw: str) -> tuple[Library, ...]:
    """Format : « films|movie|/media/films;series|series|/media/series »."""
    libs = []
    for chunk in filter(None, (c.strip() for c in raw.split(";"))):
        try:
            label, kind, path = (p.strip() for p in chunk.split("|", 2))
        except ValueError:
            raise RuntimeError(f"MESH_LIBRARIES invalide : {chunk!r} (attendu label|kind|chemin)") from None
        if kind not in ("movie", "series", "auto"):
            raise RuntimeError(f"type de bibliothèque inconnu : {kind!r}")
        if not label or "/" in label:
            raise RuntimeError(f"label de bibliothèque invalide : {label!r}")
        libs.append(Library(label, kind, path))
    if len({lib.label for lib in libs}) != len(libs):
        raise RuntimeError("les labels de bibliothèque doivent être uniques")
    return tuple(libs)


@lru_cache
def get_settings() -> Settings:
    urls = tuple(u.strip().rstrip("/") for u in os.environ.get("MESH_GATEWAY_URLS", "").split(",") if u.strip())
    if not urls:
        raise RuntimeError("MESH_GATEWAY_URLS est obligatoire")
    libraries = parse_libraries(os.environ.get("MESH_LIBRARIES", ""))
    if not libraries:
        raise RuntimeError("MESH_LIBRARIES est obligatoire")
    return Settings(
        gateway_urls=urls,
        join_token=os.environ.get("MESH_JOIN_TOKEN") or None,
        node_name=os.environ.get("MESH_NODE_NAME", "Serveur sans nom"),
        libraries=libraries,
        state_dir=os.environ.get("MESH_STATE_DIR", "/state"),
        api_port=int(os.environ.get("MESH_API_PORT", "8787")),
        heartbeat_sec=int(os.environ.get("MESH_HEARTBEAT_SEC", "15")),
        scan_interval_sec=int(os.environ.get("MESH_SCAN_INTERVAL_SEC", "1800")),
        probe_workers=int(os.environ.get("MESH_PROBE_WORKERS", "4")),
        max_transcode_slots=int(os.environ.get("MESH_MAX_TRANSCODE_SLOTS", "1")),
        max_remux_sessions=int(os.environ.get("MESH_MAX_REMUX_SESSIONS", "4")),
        transcode_threads=int(os.environ.get("MESH_TRANSCODE_THREADS", "0")),  # 0 = automatique
        hls_tmp_dir=os.environ.get("MESH_HLS_TMP_DIR", "/tmp/mesh-hls"),
        # IP de ce serveur sur le réseau privé (tailscale ip -4). La gateway ne voit pas toujours la vraie
        # adresse source (NAT du routeur de sous-réseau) ; elle n'accepte qu'une IP du réseau privé.
        advertise_host=os.environ.get("MESH_ADVERTISE_HOST") or None,
    )
