"""Connexion OIDC (faux Authentik), protections web, limites de débit, métriques."""

import base64
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from tests.test_gateway import MASTER, Agent, movie

ISSUER = "https://auth.example.test/application/o/media-mesh/"
CLIENT_ID, CLIENT_SECRET = "media-mesh", "client-secret"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWK = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())) | {"kid": "k1", "use": "sig", "alg": "RS256"}


END_SESSION = "https://auth.example.test/application/o/media-mesh/end-session/"


class FakeAuthentik:
    def __init__(self):
        self.groups = ["media-mesh-users"]
        self.codes: dict[str, dict] = {}
        self.issuer = ISSUER
        self.audience = CLIENT_ID

    def authorize(self, url: str, sub="u-123", name="Paul") -> str:
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        code = f"code-{len(self.codes)}"
        self.codes[code] = {**q, "sub": sub, "name": name}
        return f"/auth/callback?code={code}&state={q['state']}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={
                "issuer": ISSUER,
                "authorization_endpoint": "https://auth.example.test/application/o/authorize/",
                "token_endpoint": "https://auth.example.test/application/o/token/",
                "jwks_uri": "https://auth.example.test/application/o/media-mesh/jwks/",
                "end_session_endpoint": END_SESSION,
            })
        if path.endswith("/jwks/"):
            return httpx.Response(200, json={"keys": [JWK]})
        if path.endswith("/token/"):
            form = parse_qs(request.content.decode())
            req = self.codes.pop(form["code"][0], None)
            assert request.headers["authorization"] == "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            import hashlib

            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
            if req is None or challenge != req["code_challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            now = int(time.time())
            id_token = jwt.encode(
                {"iss": self.issuer, "aud": self.audience, "sub": req["sub"], "iat": now, "exp": now + 300,
                 "nonce": req["nonce"], "name": req["name"], "groups": self.groups},
                KEY, algorithm="RS256", headers={"kid": "k1"},
            )
            return httpx.Response(200, json={"id_token": id_token, "access_token": "x"})
        return httpx.Response(404)


@pytest.fixture()
def web(tmp_path, monkeypatch):
    for k, v in {
        "MESH_DB_PATH": str(tmp_path / "gw.db"), "MESH_MASTER_KEY": MASTER, "MESH_BOOTSTRAP_JOIN_TOKENS": "join-token-dev",
        "OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": CLIENT_ID, "OIDC_CLIENT_SECRET": CLIENT_SECRET,
        "MESH_PUBLIC_APP_URL": "https://app.example.test", "MESH_PUBLIC_STREAM_URL": "https://stream.example.test",
        "MESH_COOKIE_SECURE": "false", "MESH_METRICS_TOKEN": "metrics-secret",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("MESH_DEV_USER", raising=False)
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    from app import oidc
    from app.config import get_settings

    get_settings.cache_clear()
    idp = FakeAuthentik()
    oidc.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(idp.handler)))
    from app.main import app

    with TestClient(app, follow_redirects=False) as c:
        yield c, idp
    oidc.set_http_client(None)
    get_settings.cache_clear()


def login(c, idp, **kw):
    r = c.get("/auth/login", params={"next": "/#/title/x"})
    assert r.status_code == 302
    r = c.get(idp.authorize(r.headers["location"], **kw))
    return r


def test_catalog_requires_login(web):
    c, _ = web
    assert c.get("/api/v1/titles").status_code == 401
    assert c.get("/img/w342/abcdef123.jpg").status_code == 401


def test_login_flow_creates_user_and_session(web):
    c, idp = web
    r = login(c, idp)
    assert r.status_code == 302 and r.headers["location"] == "/#/title/x"
    assert "mesh_session" in r.cookies or "mesh_session" in c.cookies
    me = c.get("/api/v1/me").json()
    assert me["name"] == "Paul" and me["role"] == "member"
    assert c.get("/api/v1/titles").status_code == 200


def test_admin_group_gives_admin_role(web):
    c, idp = web
    idp.groups = ["media-mesh-users", "media-mesh-admins"]
    login(c, idp)
    assert c.get("/api/v1/me").json()["role"] == "admin"


def test_user_outside_group_is_refused(web):
    c, idp = web
    idp.groups = ["autre-groupe"]
    r = login(c, idp)
    assert r.status_code == 403 and "pas encore accès" in r.text
    assert c.get("/api/v1/me").status_code == 401


def test_tampered_state_and_wrong_audience_are_refused(web):
    c, idp = web
    r = c.get("/auth/login")
    callback = idp.authorize(r.headers["location"])
    assert c.get(callback.replace("state=", "state=x")).status_code == 400
    idp.audience = "un-autre-client"
    r = c.get("/auth/login")
    assert c.get(idp.authorize(r.headers["location"])).status_code == 400
    assert c.get("/api/v1/me").status_code == 401


def test_disabled_user_and_logout(web):
    c, idp = web
    login(c, idp)
    assert c.post("/auth/logout").status_code == 403  # CSRF : en-tête manquant
    r = c.post("/auth/logout", headers={"x-mesh-client": "web"})
    assert r.status_code == 200 and r.json()["redirect"] == END_SESSION
    c.cookies.clear()
    assert c.get("/api/v1/me").status_code == 401
    login(c, idp)
    from app.db import connect

    conn = connect()
    conn.execute("UPDATE users SET disabled = 1")
    conn.close()
    assert c.get("/api/v1/me").status_code == 403


def test_csrf_header_required_for_cookie_writes(web):
    c, idp = web
    login(c, idp)
    assert c.post("/api/v1/items/x/play", json={}).status_code == 403
    assert c.post("/api/v1/items/x/play", json={}, headers={"x-mesh-client": "web"}).status_code == 404


def test_security_headers_and_stream_cors(web):
    c, _ = web
    r = c.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "https://stream.example.test" in csp and "frame-ancestors 'none'" in csp
    r = c.options("/s/abc/hls/index.m3u8")
    assert r.status_code == 204 and r.headers["access-control-allow-origin"] == "https://app.example.test"
    assert c.get("/s/not-a-token/file").headers["access-control-allow-origin"] == "https://app.example.test"


def test_metrics_need_token(web):
    c, _ = web
    assert c.get("/metrics").status_code == 401
    r = c.get("/metrics", headers={"Authorization": "Bearer metrics-secret"})
    assert r.status_code == 200 and "mesh_egress_budget_kbps 500000.0" in r.text and 'mesh_nodes{status="online"}' in r.text


def test_admission_limits(web, monkeypatch):
    c, idp = web
    from app import agents, playback

    monkeypatch.setenv("MESH_MAX_STREAMS_PER_USER", "1")
    monkeypatch.setenv("MESH_EGRESS_BUDGET_MBPS", "10")
    from app.config import get_settings

    get_settings.cache_clear()

    async def ok(*a, **k):
        return True

    monkeypatch.setattr(playback, "probe_node", ok)
    a = Agent(c, "A")
    a.heartbeat()
    big = movie("f/big.mp4", "Gros Film", 2020)
    big["container"], big["bitrate_kbps"] = "mp4", 12000
    small = movie("f/small.mp4", "Petit Film", 2020)
    small["container"], small["bitrate_kbps"] = "mp4", 4000
    a.full_sync([big, small])
    login(c, idp)
    h = {"x-mesh-client": "web"}
    ids = {t["title"]: c.get(f"/api/v1/titles/{t['id']}").json()["item_id"] for t in c.get("/api/v1/titles").json()["items"]}
    r = c.post(f"/api/v1/items/{ids['Gros Film']}/play", json={"player": "external"}, headers=h)
    assert r.status_code == 503 and "saturé" in r.json()["detail"]  # 12 Mb/s > budget de 10
    r = c.post(f"/api/v1/items/{ids['Petit Film']}/play", json={"player": "external"}, headers=h)
    assert r.status_code == 200
    r = c.post(f"/api/v1/items/{ids['Petit Film']}/play", json={"player": "external"}, headers=h)
    assert r.status_code == 429  # 1 lecture par personne
    metrics = c.get("/metrics", headers={"Authorization": "Bearer metrics-secret"}).text
    assert 'mesh_play_rejections_total{reason="egress_budget"} 1.0' in metrics
    assert "mesh_reserved_kbps 4000.0" in metrics
    assert agents  # client HTTP non utilisé : sondes simulées


def test_identity_provider_down_shows_clear_page(web):
    c, _ = web
    from app import oidc

    def down(request):
        raise httpx.ConnectError("injoignable", request=request)

    oidc.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(down)))
    r = c.get("/auth/login", follow_redirects=False)
    assert r.status_code == 503 and "Authentik" in r.text


def test_offline_page_and_service_worker_are_served(web):
    """Page d'état hors ligne (spec §6.4) : servie sans session, le service worker à la racine (portée /)."""
    c, _ = web
    r = c.get("/sw.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"] and "offline.html" in r.text
    r = c.get("/offline.html")
    assert r.status_code == 200 and "momentanément indisponible" in r.text and '<script src="/offline.js"' in r.text
    assert c.get("/offline.js").status_code == 200


def test_member_kit_is_served(web):
    """Kit membre : guide et script d'installation, servis sans session (le membre n'a pas de compte)."""
    c, _ = web
    assert "Ajouter ton serveur" in c.get("/rejoindre/").text
    r = c.get("/rejoindre/installer.sh")
    assert r.status_code == 200 and r.text.startswith("#!/usr/bin/env bash") and "mm1." in r.text
    # Réseau privé : toujours un Tailscale en conteneur, dans la pile réseau de l'agent (aucun port sur l'hôte),
    # jamais celui de la machine ; rien ne part vers le réseau privé hors de Tailscale.
    assert "tailscale/tailscale:stable" in r.text and "network_mode: service:agent" in r.text
    assert "tailscale up --" not in r.text and "tailscale.com/install.sh" not in r.text
    assert "MESH_TAILNET_GUARD" in r.text and "pile réseau perdue" in r.text
    assert "TS_USERSPACE" in r.text and "--mettre-a-jour" in r.text and "--desinstaller" in r.text
    # Mise à jour automatique : minuterie nocturne à délai aléatoire, retour à l'image précédente, option pour la couper.
    assert "OnCalendar=" in r.text and "RandomizedDelaySec=" in r.text and "--mettre-a-jour --auto" in r.text
    assert "--sans-maj-auto" in r.text and ".maj-refusee" in r.text and "connecté à la gateway" in r.text


def test_agent_announces_connection_as_installer_expects():
    """L'installateur juge une mise à jour réussie sur cette ligne du journal de l'agent : elles doivent rester d'accord."""
    import pathlib

    root = pathlib.Path(__file__).parents[2]
    assert 'log.info("connecté à la gateway (agent %s)"' in (root / "agent" / "app" / "main.py").read_text()
    assert 'grep -q "connecté à la gateway"' in (root / "web" / "rejoindre" / "installer.sh").read_text()
