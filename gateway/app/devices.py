"""Connexion des applications (téléphone, ordinateur, TV) : un jeton opaque par appareil, révocable.

Téléphone et ordinateur — « application native » (RFC 8252), PKCE :
  1. l'app ouvre dans le navigateur du système /auth/app/start?challenge=…&redirect_uri=…&state=…&device=…&platform=…
  2. la gateway enchaîne sur son flux Authentik habituel (oidc.py) ;
  3. au retour, elle redirige vers redirect_uri (meshapp://auth, ou une adresse de bouclage http://127.0.0.1:<port>/…)
     avec un code à usage unique valable 60 s ;
  4. l'app échange code + vérificateur PKCE contre un jeton d'appareil (POST /auth/app/token).

TV — code d'appareil (RFC 8628) : la TV demande un code (POST /auth/device/start), l'affiche, l'utilisateur le
valide depuis un appareil déjà connecté (POST /api/v1/devices/approve, page #/appareil du web), la TV
récupère son jeton (POST /auth/device/token, toutes les `interval` secondes).

La gateway ne garde que l'empreinte des jetons. Un jeton vaut 90 jours, prolongés à l'usage ; l'utilisateur voit et
révoque ses appareils (/api/v1/me/devices). Un compte désactivé coupe tous ses appareils.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
import uuid
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import oidc
from .config import get_settings
from .db import connect, get_conn, now, transaction
from .users import DEVICE_TOKEN_PREFIX, DEVICE_TTL_SEC, current_user, hash_device_token

auth_router = APIRouter(prefix="/auth", tags=["appareils"])
api_router = APIRouter(prefix="/api/v1", tags=["appareils"])

APP_CODE_TTL_SEC = 60
DEVICE_CODE_TTL_SEC = 600
POLL_INTERVAL_SEC = 5
MAX_PENDING_DEVICE_CODES = 50
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"  # sans voyelles ni caractères ambigus (RFC 8628 § 6.1)
PLATFORM_RE = re.compile(r"^[a-z0-9-]{1,20}$")
CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")  # SHA-256 en base64url sans remplissage
APP_REDIRECT = "meshapp://auth"
APPROVE_FAILURES: dict[str, list[float]] = {}


def _clean_name(name: str) -> str:
    name = " ".join(name.split())[:60]
    return name or "Appareil"


def _check_platform(platform: str) -> str:
    if not PLATFORM_RE.match(platform):
        raise HTTPException(400, "plateforme invalide")
    return platform


def allowed_redirect(uri: str) -> bool:
    """meshapp://auth (Android, macOS) ou bouclage local http://127.0.0.1:<port>/… (ordinateurs, RFC 8252 § 7.3)."""
    if uri == APP_REDIRECT:
        return True
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1") and port is not None
        and not parts.username and not parts.query and not parts.fragment
    )


def create_device(conn: sqlite3.Connection, user_id: str, name: str, platform: str) -> dict:
    raw = DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)
    device_id, ts = str(uuid.uuid4()), now()
    conn.execute(
        "INSERT INTO devices(id, user_id, token_hash, name, platform, created_at, last_seen, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (device_id, user_id, hash_device_token(raw), name, platform, ts, ts, ts + DEVICE_TTL_SEC),
    )
    return {"token": raw, "device_id": device_id, "expires_in": DEVICE_TTL_SEC}


# --- Téléphone, ordinateur : PKCE --------------------------------------------------------------


@auth_router.get("/app/start", include_in_schema=False)
async def app_start(challenge: str, redirect_uri: str, state: str, device: str = "Appareil", platform: str = "inconnu") -> Response:
    if not CHALLENGE_RE.match(challenge):
        raise HTTPException(400, "challenge PKCE invalide (S256 attendu)")
    if not allowed_redirect(redirect_uri):
        raise HTTPException(400, "adresse de retour non autorisée")
    if not 8 <= len(state) <= 200:
        raise HTTPException(400, "state invalide")
    app = {"challenge": challenge, "redirect_uri": redirect_uri, "state": state,
           "name": _clean_name(device), "platform": _check_platform(platform)}
    return await oidc.start_login("/", app=app)


def issue_app_code(user_id: str, app: dict) -> str:
    """Appelé par /auth/callback : crée le code à usage unique et renvoie l'adresse de retour de l'app."""
    code = secrets.token_urlsafe(32)
    conn = connect()
    try:
        conn.execute("DELETE FROM app_auth_codes WHERE expires_at < ?", (now(),))
        conn.execute(
            "INSERT INTO app_auth_codes(code_hash, user_id, challenge, name, platform, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (hash_device_token(code), user_id, app["challenge"], app["name"], app["platform"], now() + APP_CODE_TTL_SEC),
        )
    finally:
        conn.close()
    return f"{app['redirect_uri']}?{urlencode({'code': code, 'state': app['state']})}"


class AppTokenIn(BaseModel):
    code: str = Field(min_length=10, max_length=200)
    verifier: str = Field(min_length=43, max_length=128)


class DeviceTokenOut(BaseModel):
    token: str
    device_id: str
    expires_in: int


@auth_router.post("/app/token", response_model=DeviceTokenOut)
def app_token(body: AppTokenIn, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """Échange le code reçu par l'app (et son vérificateur PKCE) contre un jeton d'appareil.

    Le code est effacé dès la première tentative, réussie ou non : on valide la transaction avant de répondre.
    """
    error = None
    with transaction(conn):
        row = conn.execute(
            "SELECT a.*, u.disabled FROM app_auth_codes a JOIN users u ON u.id = a.user_id WHERE a.code_hash = ?",
            (hash_device_token(body.code),),
        ).fetchone()
        if row is not None:
            conn.execute("DELETE FROM app_auth_codes WHERE code_hash = ?", (row["code_hash"],))  # usage unique
        expected = base64.urlsafe_b64encode(hashlib.sha256(body.verifier.encode()).digest()).rstrip(b"=").decode()
        if row is None or row["expires_at"] < now() or not hmac.compare_digest(expected, row["challenge"]):
            error = (400, "invalid_grant")
        elif row["disabled"]:
            error = (403, "compte désactivé")
        else:
            out = create_device(conn, row["user_id"], row["name"], row["platform"])
    if error:
        raise HTTPException(*error)
    return out


# --- TV : code d'appareil ------------------------------------------------------------------------


class DeviceStartIn(BaseModel):
    name: str = Field(default="TV", max_length=100)
    platform: str = Field(default="androidtv", max_length=20)


@auth_router.post("/device/start")
def device_start(body: DeviceStartIn, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    platform = _check_platform(body.platform)
    with transaction(conn):
        conn.execute("DELETE FROM device_codes WHERE expires_at < ?", (now(),))
        pending = conn.execute("SELECT COUNT(*) FROM device_codes").fetchone()[0]
        if pending >= MAX_PENDING_DEVICE_CODES:
            raise HTTPException(429, "trop de connexions en attente, réessaie dans quelques minutes")
        device_code = secrets.token_urlsafe(32)
        for _ in range(10):
            user_code = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(8))
            if not conn.execute("SELECT 1 FROM device_codes WHERE user_code = ?", (user_code,)).fetchone():
                break
        conn.execute(
            "INSERT INTO device_codes(device_code_hash, user_code, name, platform, expires_at) VALUES (?, ?, ?, ?, ?)",
            (hash_device_token(device_code), user_code, _clean_name(body.name), platform, now() + DEVICE_CODE_TTL_SEC),
        )
    shown = f"{user_code[:4]}-{user_code[4:]}"
    app_url = get_settings().public_app_url or ""
    return {
        "device_code": device_code,
        "user_code": shown,
        "verification_uri": f"{app_url}/#/appareil",
        "verification_uri_complete": f"{app_url}/#/appareil?code={shown}",
        "interval": POLL_INTERVAL_SEC,
        "expires_in": DEVICE_CODE_TTL_SEC,
    }


class DeviceCodeIn(BaseModel):
    device_code: str = Field(min_length=10, max_length=200)


@auth_router.post("/device/token", response_model=DeviceTokenOut)
def device_token(body: DeviceCodeIn, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """Interrogé par la TV : authorization_pending tant que personne n'a validé le code, puis le jeton."""
    error = None
    with transaction(conn):
        h = hash_device_token(body.device_code)
        row = conn.execute("SELECT * FROM device_codes WHERE device_code_hash = ?", (h,)).fetchone()
        if row is None or row["expires_at"] < now():
            conn.execute("DELETE FROM device_codes WHERE device_code_hash = ?", (h,))
            error = (400, "expired_token")
        elif row["user_id"] is None:
            too_fast = now() - row["last_poll"] < POLL_INTERVAL_SEC - 1
            conn.execute("UPDATE device_codes SET last_poll = ? WHERE device_code_hash = ?", (now(), h))
            error = (400, "slow_down" if too_fast else "authorization_pending")
        else:
            conn.execute("DELETE FROM device_codes WHERE device_code_hash = ?", (h,))
            if conn.execute("SELECT disabled FROM users WHERE id = ?", (row["user_id"],)).fetchone()[0]:
                error = (403, "compte désactivé")
            else:
                out = create_device(conn, row["user_id"], row["name"], row["platform"])
    if error:
        raise HTTPException(*error)
    return out


class ApproveIn(BaseModel):
    user_code: str = Field(min_length=8, max_length=20)


@api_router.post("/devices/approve")
def approve_device(body: ApproveIn, user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """Valide le code affiché par une TV : elle sera connectée à ce compte."""
    window = time.time() - 600
    fails = [t for t in APPROVE_FAILURES.get(user["id"], []) if t > window]
    if len(fails) >= 10:
        raise HTTPException(429, "trop d'essais : réessaie dans 10 minutes")
    code = re.sub(r"[^A-Z]", "", body.user_code.upper())
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM device_codes WHERE user_code = ? AND expires_at > ? AND user_id IS NULL", (code, now())
        ).fetchone()
        if row is None:
            APPROVE_FAILURES[user["id"]] = fails + [time.time()]
            raise HTTPException(404, "code inconnu ou expiré : vérifie le code affiché sur la TV")
        conn.execute("UPDATE device_codes SET user_id = ? WHERE device_code_hash = ?", (user["id"], row["device_code_hash"]))
    return {"name": row["name"], "platform": row["platform"]}


# --- Mes appareils ------------------------------------------------------------------------------


@api_router.get("/me/devices")
def my_devices(user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
    current = user["device_id"] if "device_id" in user.keys() else None
    rows = conn.execute(
        "SELECT id, name, platform, app_version, created_at, last_seen FROM devices WHERE user_id = ? ORDER BY last_seen DESC",
        (user["id"],),
    ).fetchall()
    return [{**dict(r), "current": r["id"] == current} for r in rows]


@api_router.delete("/me/devices/{device_id}", status_code=204)
def revoke_device(device_id: str, user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    if conn.execute("DELETE FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"])).rowcount == 0:
        raise HTTPException(404, "appareil inconnu")
    return Response(status_code=204)


@auth_router.post("/app/logout", status_code=204)
def app_logout(user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    """Déconnexion de l'app : révoque le jeton de l'appareil qui appelle."""
    if "device_id" not in user.keys():
        raise HTTPException(400, "réservé aux applications (jeton d'appareil)")
    conn.execute("DELETE FROM devices WHERE id = ?", (user["device_id"],))
    return Response(status_code=204)
