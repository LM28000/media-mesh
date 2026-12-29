"""Connexion des utilisateurs : OpenID Connect (Authentik), code d'autorisation + PKCE.

- /auth/login    : redirige vers Authentik (state, nonce et vérificateur PKCE dans un cookie signé de 10 min)
- /auth/callback : échange le code, valide l'ID token (signature JWKS, émetteur, audience, nonce),
                   vérifie le groupe, crée ou met à jour l'utilisateur et ouvre une session web
- /auth/logout   : ferme la session web
Les applications passent par le même flux (devices.py : /auth/app/start), puis reçoivent un jeton d'appareil.
Les sessions web sont stockées côté serveur (empreinte du cookie uniquement) : révocables à tout moment.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .config import get_settings
from .db import connect, now

log = logging.getLogger("mesh.oidc")
router = APIRouter(prefix="/auth", include_in_schema=False)

SESSION_COOKIE = "mesh_session"
FLOW_COOKIE = "mesh_oidc"
SESSION_TTL_SEC = 30 * 86400
FLOW_TTL_SEC = 600
DISCOVERY_TTL_SEC = 3600

_cache: dict[str, tuple[float, dict]] = {}
_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=10)
    return _http


def set_http_client(client: httpx.AsyncClient | None) -> None:
    """Pour les tests : injecte un client (transport simulé)."""
    global _http
    _http = client
    _cache.clear()


async def _get_json(url: str) -> dict:
    hit = _cache.get(url)
    if hit and hit[0] > time.time():
        return hit[1]
    r = await _client().get(url)
    r.raise_for_status()
    data = r.json()
    _cache[url] = (time.time() + DISCOVERY_TTL_SEC, data)
    return data


async def discovery() -> dict:
    issuer = get_settings().oidc_issuer.rstrip("/")
    return await _get_json(f"{issuer}/.well-known/openid-configuration")


# --- Cookie de flux signé (state / nonce / PKCE) -----------------------------------------


def _flow_key() -> bytes:
    return hmac.new(get_settings().master_key.encode(), b"mesh-oidc-flow", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _seal(payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_b64(hmac.new(_flow_key(), body.encode(), hashlib.sha256).digest())}"


def _unseal(value: str) -> dict:
    body, sig = value.split(".", 1)
    if not hmac.compare_digest(_b64(hmac.new(_flow_key(), body.encode(), hashlib.sha256).digest()), sig):
        raise ValueError("cookie altéré")
    payload = json.loads(_unb64(body))
    if payload["exp"] < time.time():
        raise ValueError("connexion trop lente, recommencer")
    return payload


def _redirect_uri() -> str:
    return f"{get_settings().public_app_url}/auth/callback"


def _cookie_kwargs() -> dict:
    return {"httponly": True, "secure": get_settings().cookie_secure, "samesite": "lax", "path": "/"}


# --- Sessions web ---------------------------------------------------------------------------


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def create_web_session(user_id: str) -> str:
    raw = secrets.token_urlsafe(32)
    ts = now()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO web_sessions(id_hash, user_id, created_at, expires_at, last_seen) VALUES (?, ?, ?, ?, ?)",
            (_hash(raw), user_id, ts, ts + SESSION_TTL_SEC, ts),
        )
    finally:
        conn.close()
    return raw


def user_from_cookie(conn, raw: str | None):
    if not raw:
        return None
    row = conn.execute(
        "SELECT u.*, w.last_seen AS session_last_seen, w.id_hash FROM web_sessions w JOIN users u ON u.id = w.user_id "
        "WHERE w.id_hash = ? AND w.expires_at > ?",
        (_hash(raw), now()),
    ).fetchone()
    if row is not None and row["session_last_seen"] < now() - 300:
        # Session glissante : prolongée à l'usage (au plus une écriture toutes les 5 min).
        conn.execute(
            "UPDATE web_sessions SET last_seen = ?, expires_at = ? WHERE id_hash = ?",
            (now(), now() + SESSION_TTL_SEC, row["id_hash"]),
        )
    return row


# --- Flux de connexion ----------------------------------------------------------------------


def _require_oidc() -> None:
    if not get_settings().oidc_enabled:
        raise HTTPException(503, "connexion OIDC non configurée (OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, MESH_PUBLIC_APP_URL)")


IDP_DOWN = "Le service de connexion (Authentik) ne répond pas. Réessaie dans quelques minutes."


@router.get("/login")
async def login(next: str = "/") -> Response:
    return await start_login(next)


async def start_login(next: str = "/", app: dict | None = None) -> Response:
    """Redirige vers Authentik. `app` : connexion d'une application (voir devices.py), rendue par /callback."""
    _require_oidc()
    s = get_settings()
    try:
        meta = await discovery()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Authentik injoignable : %s", exc)
        return _error_page(IDP_DOWN, 503)
    verifier = secrets.token_urlsafe(64)
    flow = {
        "state": secrets.token_urlsafe(24),
        "nonce": secrets.token_urlsafe(24),
        "verifier": verifier,
        "next": next if next.startswith("/") and not next.startswith("//") else "/",
        "exp": int(time.time()) + FLOW_TTL_SEC,
    }
    if app:
        flow["app"] = app
    params = {
        "response_type": "code",
        "client_id": s.oidc_client_id,
        "redirect_uri": _redirect_uri(),
        "scope": "openid profile email",
        "state": flow["state"],
        "nonce": flow["nonce"],
        "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
    }
    resp = RedirectResponse(f"{meta['authorization_endpoint']}?{urlencode(params)}", status_code=302)
    resp.set_cookie(FLOW_COOKIE, _seal(flow), max_age=FLOW_TTL_SEC, **_cookie_kwargs())
    return resp


async def validate_id_token(id_token: str, nonce: str) -> dict:
    s = get_settings()
    meta = await discovery()
    jwks = await _get_json(meta["jwks_uri"])
    header = jwt.get_unverified_header(id_token)
    keys = [k for k in jwks.get("keys", []) if header.get("kid") in (None, k.get("kid"))]
    if not keys:
        _cache.pop(meta["jwks_uri"], None)  # rotation de clés : on rechargera au prochain essai
        raise ValueError("clé de signature inconnue")
    key = jwt.PyJWK.from_dict(keys[0])
    claims = jwt.decode(
        id_token,
        key.key,
        algorithms=["RS256", "RS384", "RS512", "ES256", "ES384"],
        audience=s.oidc_client_id,
        issuer=meta["issuer"],
        options={"require": ["exp", "iat", "sub"]},
        leeway=30,
    )
    if not hmac.compare_digest(claims.get("nonce", ""), nonce):
        raise ValueError("nonce invalide")
    return claims


def upsert_user(claims: dict) -> tuple[str, bool]:
    """Crée ou met à jour l'utilisateur. Renvoie (id, désactivé)."""
    s = get_settings()
    groups = claims.get("groups") or []
    role = "admin" if s.oidc_admins_group and s.oidc_admins_group in groups else "member"
    name = claims.get("name") or claims.get("preferred_username") or claims.get("email") or "Utilisateur"
    ts = now()
    conn = connect()
    try:
        conn.execute(
            """
            INSERT INTO users(id, oidc_sub, display_name, email, role, created_at, last_login_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(oidc_sub) DO UPDATE SET display_name = excluded.display_name, email = excluded.email,
                role = excluded.role, last_login_at = excluded.last_login_at
            """,
            (str(uuid.uuid4()), claims["sub"], name, claims.get("email"), role, ts, ts),
        )
        row = conn.execute("SELECT id, disabled FROM users WHERE oidc_sub = ?", (claims["sub"],)).fetchone()
        return row["id"], bool(row["disabled"])
    finally:
        conn.close()


def _error_page(message: str, status: int) -> HTMLResponse:
    html = (
        "<!doctype html><meta charset=utf-8><title>Media Mesh</title>"
        "<body style='font-family:system-ui;background:#0f1115;color:#e8e8ea;display:grid;place-items:center;height:100vh'>"
        f"<div><h1>Connexion impossible</h1><p>{message}</p><p><a style='color:#8ab4ff' href='/auth/login'>Réessayer</a></p></div>"
    )
    return HTMLResponse(html, status_code=status)


@router.get("/callback")
async def callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None) -> Response:
    _require_oidc()
    s = get_settings()
    if error:
        return _error_page("Authentik a refusé la connexion.", 400)
    try:
        flow = _unseal(request.cookies.get(FLOW_COOKIE, ""))
    except (ValueError, KeyError, json.JSONDecodeError):
        return _error_page("Session de connexion expirée ou invalide.", 400)
    if not code or not state or not hmac.compare_digest(state, flow["state"]):
        return _error_page("Réponse de connexion invalide.", 400)
    try:
        meta = await discovery()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Authentik injoignable : %s", exc)
        return _error_page(IDP_DOWN, 503)
    try:
        r = await _client().post(
            meta["token_endpoint"],
            data={"grant_type": "authorization_code", "code": code, "redirect_uri": _redirect_uri(), "code_verifier": flow["verifier"]},
            auth=(s.oidc_client_id, s.oidc_client_secret),
        )
        r.raise_for_status()
        claims = await validate_id_token(r.json()["id_token"], flow["nonce"])
    except (httpx.HTTPError, KeyError, ValueError, jwt.PyJWTError) as exc:
        log.warning("échec de la validation OIDC : %s", exc)
        return _error_page("Impossible de valider la connexion.", 400)
    if s.oidc_users_group and s.oidc_users_group not in (claims.get("groups") or []):
        log.info("accès refusé à %r : pas dans le groupe %r", claims.get("preferred_username"), s.oidc_users_group)
        return _error_page("Ton compte n'a pas encore accès à Media Mesh. Demande à l'administrateur.", 403)
    user_id, disabled = await asyncio.to_thread(upsert_user, claims)
    if disabled:
        return _error_page("Ton compte est désactivé.", 403)
    if flow.get("app"):
        # Connexion d'une application : pas de session web, un code à usage unique rendu à l'app.
        from . import devices

        target = await asyncio.to_thread(devices.issue_app_code, user_id, flow["app"])
        log.info("connexion de %r depuis l'app (%s)", claims.get("preferred_username") or claims["sub"], flow["app"]["platform"])
        resp = RedirectResponse(target, status_code=302)
        resp.delete_cookie(FLOW_COOKIE, path="/")
        return resp
    raw = await asyncio.to_thread(create_web_session, user_id)
    log.info("connexion de %r", claims.get("preferred_username") or claims["sub"])
    resp = RedirectResponse(flow["next"], status_code=302)
    resp.delete_cookie(FLOW_COOKIE, path="/")
    resp.set_cookie(SESSION_COOKIE, raw, max_age=SESSION_TTL_SEC, **_cookie_kwargs())
    return resp


@router.post("/logout")
async def logout(request: Request) -> Response:
    """Ferme la session web, puis renvoie où envoyer le navigateur.

    Sans passage par la déconnexion d'Authentik, « /auth/login » reconnecterait aussitôt
    l'utilisateur (sa session Authentik est toujours ouverte).
    """
    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        conn = connect()
        try:
            conn.execute("DELETE FROM web_sessions WHERE id_hash = ?", (_hash(raw),))
        finally:
            conn.close()
    redirect = "/"
    if get_settings().oidc_enabled:
        try:
            redirect = (await discovery()).get("end_session_endpoint") or "/"
        except Exception:  # noqa: BLE001 - la déconnexion locale suffit si Authentik ne répond pas
            log.warning("déconnexion : point de fin de session Authentik indisponible")
    resp = JSONResponse({"redirect": redirect})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp
