#!/usr/bin/env python3
"""Jalon 5 : connexion obligatoire, CSRF, en-têtes de sécurité, métriques, budget de débit (scénario réel).

1. Une gateway « comme en production » (sans compte de dev, OIDC configuré, base à part) est lancée
   à côté de la gateway de dev : tout est fermé sans session, et la protection CSRF s'applique.
2. La gateway de dev est relancée avec un budget de débit de 4 Mb/s : le flux N+1 est refusé,
   puis accepté de nouveau quand une lecture se termine. Le budget normal est rétabli à la fin.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
GW = os.environ.get("GW", "http://127.0.0.1:18788")
PROD = "http://127.0.0.1:18789"
COMPOSE = ["docker", "compose", "-f", os.path.join(ROOT, "docker-compose.dev.yml")]
PROD_NAME = "media-mesh-dev-j5-prodlike"
METRICS_TOKEN = "j5-metrics-token-0123456789"
WEB = {"player": "web", "video": ["h264", "hevc"], "audio": ["aac", "ac3"], "containers": ["mp4"]}
results: list[bool] = []


def check(label: str, cond) -> None:
    results.append(bool(cond))
    print(("  ✅ " if cond else "  ❌ ") + label, flush=True)


def http(method: str, url: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"content-type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read(), {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}


def api(method: str, path: str, body: dict | None = None):
    status, raw, _ = http(method, GW + path, body)
    return status, (json.loads(raw) if raw else None)


def wait_for(pred, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if pred():
                return True
        except Exception:  # noqa: BLE001 - la gateway redémarre
            pass
        time.sleep(1)
    return False


def metric(text: str, name: str) -> float:
    return sum(float(line.rsplit(" ", 1)[1]) for line in text.splitlines() if line.startswith(name) and not line.startswith("#"))


def prod_like() -> None:
    print("1. Gateway configurée comme en production (sans compte de dev)")
    subprocess.run(["docker", "rm", "-f", PROD_NAME], capture_output=True)
    subprocess.run(COMPOSE + [
        "run", "-d", "--rm", "--no-deps", "--name", PROD_NAME, "-p", "127.0.0.1:18789:8788",
        "-e", "MESH_DEV_USER=", "-e", "MESH_DB_PATH=/tmp/j5.db", "-e", "MESH_BOOTSTRAP_JOIN_TOKENS=",
        "-e", "OIDC_ISSUER=https://auth.example.test/application/o/media-mesh/",
        "-e", "OIDC_CLIENT_ID=j5", "-e", "OIDC_CLIENT_SECRET=j5-secret",
        "-e", "MESH_PUBLIC_APP_URL=https://app.example.test", "-e", "MESH_PUBLIC_STREAM_URL=https://stream.example.test",
        "-e", "MESH_COOKIE_SECURE=true", "-e", f"MESH_METRICS_TOKEN={METRICS_TOKEN}", "gateway",
    ], check=True, capture_output=True)
    try:
        check("la gateway démarre", wait_for(lambda: http("GET", PROD + "/healthz")[0] == 200, 60))
        check("catalogue sans session → 401", http("GET", PROD + "/api/v1/titles")[0] == 401)
        check("/api/v1/me sans session → 401", http("GET", PROD + "/api/v1/me")[0] == 401)
        check("session inventée → 401", http("GET", PROD + "/api/v1/titles", headers={"cookie": "mesh_session=inventee"})[0] == 401)
        s, _, _ = http("POST", PROD + "/api/v1/items/x/play", {}, {"cookie": "mesh_session=inventee"})
        check("écriture avec cookie sans en-tête x-mesh-client → 403 (CSRF)", s == 403)
        s, _, _ = http("POST", PROD + "/api/v1/items/x/play", {}, {"cookie": "mesh_session=inventee", "x-mesh-client": "web"})
        check("avec l'en-tête, la session est vérifiée → 401", s == 401)
        s, _, h = http("GET", PROD + "/auth/login")
        check("/auth/login redirige vers le fournisseur d'identité (ou signale qu'il est injoignable)",
              s in (302, 502, 503) and (s != 302 or h.get("location", "").startswith("https://auth.example.test/")))
        s, body, h = http("GET", PROD + "/")
        csp = h.get("content-security-policy", "")
        check("la page est servie avec CSP, nosniff et X-Frame-Options",
              s == 200 and body[:15].lower() == b"<!doctype html>"
              and "script-src 'self'" in csp and "https://stream.example.test" in csp
              and h.get("x-content-type-options") == "nosniff" and h.get("x-frame-options") == "DENY")
        s, _, h = http("OPTIONS", PROD + "/s/jeton/file", headers={"origin": "https://app.example.test"})
        check("préflight CORS des flux pour app.", s == 204 and h.get("access-control-allow-origin") == "https://app.example.test")
        check("/metrics sans jeton → 401", http("GET", PROD + "/metrics")[0] == 401)
        s, body, _ = http("GET", PROD + "/metrics", headers={"authorization": f"Bearer {METRICS_TOKEN}"})
        check("/metrics avec jeton → 200, métriques mesh_*", s == 200 and b"mesh_egress_budget_kbps" in body)
        s, _, _ = http("POST", PROD + "/agent/v1/heartbeat", {"node_id": "x"})
        check("/agent/ sans signature → refusé", s in (401, 403, 422))
    finally:
        subprocess.run(["docker", "rm", "-f", PROD_NAME], capture_output=True)


def item_ids() -> list[str]:
    ids = []
    for t in api("GET", "/api/v1/titles")[1]["items"]:
        d = api("GET", f"/api/v1/titles/{t['id']}")[1]
        if d.get("item_id"):
            ids.append(d["item_id"])
        for season in d.get("seasons", []):
            ids += [e["id"] for e in season["episodes"]]
    return ids


def set_budget(mbps: str) -> None:
    env = {**os.environ, "MESH_EGRESS_BUDGET_MBPS": mbps}
    subprocess.run(COMPOSE + ["up", "-d", "gateway"], env=env, check=True, capture_output=True)
    wait_for(lambda: api("GET", "/healthz")[0] == 200, 60)
    wait_for(lambda: all(n["status"] == "online" for n in api("GET", "/api/v1/nodes")[1]["items"]), 60)


def budget() -> None:
    print("2. Budget de débit : 4 Mb/s")
    set_budget("4")
    sessions: list[tuple[str, str]] = []
    try:
        refused = None
        for item in item_ids():
            s, p = api("POST", f"/api/v1/items/{item}/play", WEB)
            if s == 200:
                sessions.append((p["session_id"], item))
                continue
            refused = (s, p)
            break
        check(f"au moins une lecture acceptée ({len(sessions)})", sessions)
        check("le flux suivant est refusé : 503 « débit »",
              refused and refused[0] == 503 and "débit" in (refused[1] or {}).get("detail", ""))
        _, raw, _ = http("GET", GW + "/metrics")
        text = raw.decode()
        reserved, total = metric(text, "mesh_reserved_kbps"), metric(text, "mesh_egress_budget_kbps")
        check(f"débit réservé ({reserved:.0f} kb/s) ≤ budget ({total:.0f} kb/s)", 0 < reserved <= total == 4000)
        check("refus compté dans mesh_play_rejections_total", metric(text, "mesh_play_rejections_total") >= 1)
        if sessions:
            sid, item = sessions.pop()
            api("DELETE", f"/api/v1/sessions/{sid}")
            s, p = api("POST", f"/api/v1/items/{item}/play", WEB)
            if s == 200:
                sessions.append((p["session_id"], item))
            check("après la fin d'une lecture, une nouvelle lecture est acceptée", s == 200)
    finally:
        for sid, _ in sessions:
            api("DELETE", f"/api/v1/sessions/{sid}")
        set_budget("500")
        print("   (budget normal rétabli)")


def main() -> int:
    prod_like()
    budget()
    ok = all(results)
    print(f"\nJalon 5 : {'VALIDÉ' if ok else 'ÉCHEC'} ({sum(results)}/{len(results)})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
