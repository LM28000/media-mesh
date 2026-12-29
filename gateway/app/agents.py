"""Appels gateway -> agent : client HTTP partagé et requêtes signées."""

from __future__ import annotations

import sqlite3
import time

import httpx

from . import netwatch
from .auth import node_secret, signature

_client: httpx.AsyncClient | None = None


def start() -> None:
    global _client
    _client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5, read=60, write=60, pool=5),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        event_hooks={"request": [netwatch.guard]},  # pas de requête vers le réseau privé sans lui
    )


async def stop() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def client() -> httpx.AsyncClient:
    if _client is None:
        start()
    return _client  # type: ignore[return-value]


def url(node: sqlite3.Row | dict, path: str) -> str:
    host = node["overlay_host"]
    host = f"[{host}]" if ":" in host else host
    return f"http://{host}:{node['api_port']}{path}"


def signed_headers(node_id: str, method: str, path: str, body: bytes = b"") -> dict[str, str]:
    ts = int(time.time())
    return {"x-mesh-ts": str(ts), "x-mesh-signature": signature(node_secret(node_id), method, path, ts, body)}
