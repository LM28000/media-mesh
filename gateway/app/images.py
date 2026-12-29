"""Images du catalogue (affiches, fonds) : relais TMDB avec cache disque.

Les navigateurs et les apps ne contactent jamais image.tmdb.org (leur adresse IP n'y est pas exposée) ; une image
est téléchargée une fois puis servie depuis le disque de la gateway, avec un long cache côté client
(les noms de fichiers TMDB changent quand l'image change).
"""

from __future__ import annotations

import logging
import os
import re
import secrets
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from .config import get_settings
from .users import current_user

log = logging.getLogger("mesh.images")
router = APIRouter(tags=["catalogue"], dependencies=[Depends(current_user)])

SIZES = {"w185", "w342", "w780", "w1280"}
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}\.(jpg|png|webp)$")
MAX_BYTES = 8 * 1024 * 1024
TMDB_IMAGES = "https://image.tmdb.org/t/p"
CACHE_HEADERS = {"cache-control": "private, max-age=2592000, immutable"}
_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=15)
    return _http


def set_http_client(client: httpx.AsyncClient | None) -> None:
    """Pour les tests."""
    global _http
    _http = client


def cache_dir() -> Path:
    return Path(get_settings().db_path).resolve().parent / "images"


def image_url(size: str, path: str | None) -> str | None:
    """Chemin TMDB (« /abc.jpg ») → URL relative servie par la gateway."""
    return f"/img/{size}{path}" if path else None


@router.get("/img/{size}/{name}")
async def image(size: str, name: str) -> FileResponse:
    if size not in SIZES or not NAME_RE.match(name):
        raise HTTPException(404, "image inconnue")
    target = cache_dir() / size / name
    if not target.is_file():
        try:
            r = await _client().get(f"{TMDB_IMAGES}/{size}/{name}")
        except httpx.HTTPError as exc:
            log.warning("TMDB injoignable pour %s/%s : %s", size, name, exc)
            raise HTTPException(502, "image momentanément indisponible") from None
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/") or len(r.content) > MAX_BYTES:
            raise HTTPException(404, "image introuvable")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(f".{secrets.token_hex(4)}.part")
        tmp.write_bytes(r.content)
        os.replace(tmp, target)  # écriture atomique : deux requêtes simultanées ne voient jamais un fichier partiel
    return FileResponse(target, headers=CACHE_HEADERS)
