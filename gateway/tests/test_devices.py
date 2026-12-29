"""Connexion des applications : PKCE + jeton d'appareil, code d'appareil (TV), révocation."""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

from tests.test_web import login, web  # noqa: F401 - fixture


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def app_login(c, idp, redirect_uri="meshapp://auth", **kw):
    verifier, challenge = pkce()
    r = c.get("/auth/app/start", params={"challenge": challenge, "redirect_uri": redirect_uri, "state": "etat-de-l-app",
                                          "device": "Pixel 8", "platform": "android"})
    assert r.status_code == 302, r.text
    r = c.get(idp.authorize(r.headers["location"], **kw))
    assert r.status_code == 302, r.text
    back = urlsplit(r.headers["location"])
    q = {k: v[0] for k, v in parse_qs(back.query).items()}
    return r, back, q, verifier


def bearer(token):
    return {"authorization": f"Bearer {token}", "x-mesh-app": "0.1.0 android"}


def test_app_login_with_pkce_gives_device_token(web):
    c, idp = web
    r, back, q, verifier = app_login(c, idp)
    assert f"{back.scheme}://{back.netloc}" == "meshapp://auth" and q["state"] == "etat-de-l-app"
    assert "mesh_session" not in c.cookies  # pas de session web pour une connexion d'app
    c.cookies.clear()
    assert c.post("/auth/app/token", json={"code": q["code"], "verifier": "x" * 43}).status_code == 400  # mauvais vérificateur
    # … et le code est perdu : pas de nouvel essai possible, même avec le bon vérificateur.
    assert c.post("/auth/app/token", json={"code": q["code"], "verifier": verifier}).status_code == 400
    r, back, q, verifier = app_login(c, idp)
    c.cookies.clear()
    tok = c.post("/auth/app/token", json={"code": q["code"], "verifier": verifier})
    assert tok.status_code == 200, tok.text
    token = tok.json()["token"]
    assert token.startswith("mmd_")
    assert c.post("/auth/app/token", json={"code": q["code"], "verifier": verifier}).status_code == 400  # usage unique
    me = c.get("/api/v1/me", headers=bearer(token))
    assert me.status_code == 200 and me.json()["name"] == "Paul"
    devices = c.get("/api/v1/me/devices", headers=bearer(token)).json()
    assert [(d["name"], d["platform"], d["app_version"], d["current"]) for d in devices] == [("Pixel 8", "android", "0.1.0 android", True)]
    # Pas de cookie, donc pas de CSRF : les écritures passent avec le seul jeton.
    assert c.post("/api/v1/devices/approve", json={"user_code": "BCDF-GHJK"}, headers=bearer(token)).status_code == 404


def test_loopback_redirect_for_desktop_and_unsafe_redirects_refused(web):
    c, idp = web
    r, back, q, _ = app_login(c, idp, redirect_uri="http://127.0.0.1:53682/retour")
    assert back.netloc == "127.0.0.1:53682" and back.path == "/retour" and q["code"]
    _, challenge = pkce()
    for bad in ["https://evil.example/cb", "http://evil.example:80/cb", "http://127.0.0.1/cb", "meshapp://autre",
                "http://127.0.0.1:5000/cb?x=1", "javascript:alert(1)"]:
        r = c.get("/auth/app/start", params={"challenge": challenge, "redirect_uri": bad, "state": "etat-de-l-app"})
        assert r.status_code == 400, bad
    r = c.get("/auth/app/start", params={"challenge": "court", "redirect_uri": "meshapp://auth", "state": "etat-de-l-app"})
    assert r.status_code == 400


def test_revoked_device_and_disabled_user_lose_access(web):
    c, idp = web
    _, _, q, verifier = app_login(c, idp)
    c.cookies.clear()
    token = c.post("/auth/app/token", json={"code": q["code"], "verifier": verifier}).json()["token"]
    _, _, q2, verifier2 = app_login(c, idp)
    c.cookies.clear()
    other = c.post("/auth/app/token", json={"code": q2["code"], "verifier": verifier2}).json()["token"]

    devices = c.get("/api/v1/me/devices", headers=bearer(token)).json()
    other_id = next(d["id"] for d in devices if not d["current"])
    assert c.delete(f"/api/v1/me/devices/{other_id}", headers=bearer(token)).status_code == 204
    assert c.get("/api/v1/me", headers=bearer(other)).status_code == 401
    assert c.get("/api/v1/me", headers={"authorization": "Bearer mmd_inconnu"}).status_code == 401

    from app.db import connect

    conn = connect()
    conn.execute("UPDATE users SET disabled = 1")
    conn.close()
    assert c.get("/api/v1/me", headers=bearer(token)).status_code == 403
    conn = connect()
    conn.execute("UPDATE users SET disabled = 0")
    conn.close()
    assert c.post("/auth/app/logout", headers=bearer(token)).status_code == 204
    assert c.get("/api/v1/me", headers=bearer(token)).status_code == 401


def test_tv_device_code_flow(web):
    c, idp = web
    start = c.post("/auth/device/start", json={"name": "TV du salon", "platform": "androidtv"}).json()
    assert len(start["user_code"]) == 9 and start["verification_uri"].endswith("/#/appareil") and start["interval"] == 5
    assert c.post("/auth/device/token", json={"device_code": start["device_code"]}).json()["detail"] == "authorization_pending"
    assert c.post("/auth/device/token", json={"device_code": start["device_code"]}).json()["detail"] == "slow_down"

    assert c.post("/api/v1/devices/approve", json={"user_code": start["user_code"]}).status_code == 401  # pas connecté
    login(c, idp)
    assert c.post("/api/v1/devices/approve", json={"user_code": start["user_code"]}).status_code == 403  # CSRF
    r = c.post("/api/v1/devices/approve", json={"user_code": start["user_code"].lower().replace("-", " ")},
               headers={"x-mesh-client": "web"})
    assert r.status_code == 200 and r.json()["name"] == "TV du salon"

    c.cookies.clear()
    from app.db import connect

    conn = connect()
    conn.execute("UPDATE device_codes SET last_poll = 0")
    conn.close()
    tok = c.post("/auth/device/token", json={"device_code": start["device_code"]})
    assert tok.status_code == 200, tok.text
    me = c.get("/api/v1/me/devices", headers=bearer(tok.json()["token"])).json()
    assert [(d["name"], d["platform"]) for d in me] == [("TV du salon", "androidtv")]
    assert c.post("/auth/device/token", json={"device_code": start["device_code"]}).json()["detail"] == "expired_token"


def test_device_code_guessing_is_limited(web):
    c, idp = web
    login(c, idp)
    h = {"x-mesh-client": "web"}
    codes = [c.post("/api/v1/devices/approve", json={"user_code": "BBBB-BBBB"}, headers=h).status_code for _ in range(11)]
    assert codes[:10] == [404] * 10 and codes[10] == 429
