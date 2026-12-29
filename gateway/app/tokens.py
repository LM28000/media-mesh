"""Jetons de flux : signés (HMAC), sans état, placés dans le chemin des URL (/s/<jeton>/...).

Vérifiables sans base de données : une gateway redémarrée accepte les jetons déjà émis.
La révocation passe par la session (ended_at), vérifiée quand elle existe encore en base.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from .config import get_settings


class TokenError(Exception):
    pass


def _key() -> bytes:
    return hmac.new(get_settings().master_key.encode(), b"mesh-stream-token", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue(
    session_id: str, source_id: str, mode: str, ttl_sec: int, profile: str | None = None, audio_index: int | None = None
) -> tuple[str, int]:
    exp = int(time.time()) + ttl_sec
    claims = {"sid": session_id, "src": source_id, "m": mode, "exp": exp}
    if profile:
        claims["p"] = profile  # permet de recréer la session HLS même si la base a été perdue
    if audio_index is not None:
        claims["a"] = audio_index
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}", exp


def verify(token: str) -> dict:
    try:
        body, sig = token.split(".", 1)
        expected = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected, sig):
            raise TokenError("signature invalide")
        claims = json.loads(_unb64(body))
    except (ValueError, json.JSONDecodeError) as exc:
        raise TokenError("jeton illisible") from exc
    if claims.get("exp", 0) < time.time():
        raise TokenError("jeton expiré")
    return claims
