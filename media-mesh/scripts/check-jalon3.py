#!/usr/bin/env python3
"""Jalon 3 : lecture directe, avance rapide, téléchargement avec reprise (scénario réel, à lancer sur l'hôte docker).

Les octets reçus via la gateway sont comparés aux fichiers de testdata/ : on vérifie le contenu, pas seulement les codes HTTP.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
GW = os.environ.get("GW", "http://127.0.0.1:18788")
COMPOSE = ["docker", "compose", "-f", os.path.join(ROOT, "docker-compose.dev.yml")]
FILES = {  # (œuvre, nœud) -> fichier d'origine
    ("Big Buck Bunny", "Agent Un"): "testdata/agent-1/films/Big Buck Bunny (2008)/Big Buck Bunny (2008).mp4",
    ("Big Buck Bunny", "Agent Deux"): "testdata/agent-2/films/Big.Buck.Bunny.2008.1080p.HEVC.mkv",
    ("Sintel", "Agent Un"): "testdata/agent-1/films/Sintel (2010)/Sintel (2010).mkv",
}
results: list[bool] = []


def check(label: str, cond) -> None:
    results.append(bool(cond))
    print(("  ✅ " if cond else "  ❌ ") + label, flush=True)


def http(method: str, url: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"content-type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def api(method: str, path: str, body: dict | None = None):
    status, _, raw = http(method, GW + path, body)
    return status, (json.loads(raw) if raw else None)


def item_of(title: str) -> str:
    t = next(x for x in api("GET", "/api/v1/titles")[1]["items"] if x["title"] == title)
    return api("GET", f"/api/v1/titles/{t['id']}")[1]["item_id"]


def local(title: str, node: str) -> bytes:
    with open(os.path.join(ROOT, FILES[(title, node)]), "rb") as f:
        return f.read()


def wait_for(pred, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def node_status(name: str) -> str:
    return {n["name"]: n["status"] for n in api("GET", "/api/v1/nodes")[1]}[name]


bbb = item_of("Big Buck Bunny")

print("1. Lecture directe (lecteur externe) et requêtes Range")
st, play = api("POST", f"/api/v1/items/{bbb}/play", {"player": "external"})
check(f"/play -> mode direct sur {play.get('node_name')}", st == 200 and play["mode"] == "direct")
url, node = play["direct_url"], play["node_name"]
original = local("Big Buck Bunny", node)
size = len(original)
st, h, _ = http("HEAD", url)
check(f"HEAD -> 200, Content-Length = {size}, Accept-Ranges: bytes",
      st == 200 and int(h.get("content-length", -1)) == size and h.get("accept-ranges") == "bytes")
st, h, body = http("GET", url, headers={"Range": "bytes=0-1023"})
check("Range 0-1023 -> 206 + Content-Range + octets identiques à l'original",
      st == 206 and h.get("content-range") == f"bytes 0-1023/{size}" and body == original[:1024])
mid = size // 2
t0 = time.monotonic()
st, h, body = http("GET", url, headers={"Range": f"bytes={mid}-{mid + 1048575}"})
latency = time.monotonic() - t0
check(f"saut à 50 % : 1 Mio à partir de l'octet {mid} en {latency * 1000:.0f} ms, octets identiques",
      st == 206 and body == original[mid : mid + 1048576] and latency < 1)
st, h, body = http("GET", url, headers={"Range": f"bytes={size - 100}-"})
check("Range ouvert sur la fin du fichier -> 100 derniers octets", st == 206 and body == original[-100:])
st, _, _ = http("GET", url, headers={"Range": f"bytes={size + 10}-"})
check("Range hors fichier -> 416", st == 416)

print("2. Comportement d'un vrai lecteur (ffprobe / ffmpeg sur l'URL)")
probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", url],
                       capture_output=True, text=True, timeout=30)
duration = float(probe.stdout.strip() or 0)
check(f"ffprobe lit le flux à distance (durée {duration:.1f} s)", probe.returncode == 0 and duration > 0)
t0 = time.monotonic()
seek = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{duration / 2:.2f}", "-i", url, "-frames:v", "1", "-f", "null", "-"],
                      capture_output=True, timeout=30)
check(f"ffmpeg saute à 50 % et décode une image en {time.monotonic() - t0:.2f} s", seek.returncode == 0 and time.monotonic() - t0 < 3)

print("3. Téléchargement interrompu puis repris")
st, dl = api("POST", f"/api/v1/items/{bbb}/play", {"download": True})
check("/play download -> session de téléchargement", st == 200 and dl["mode"] == "download")
original = local("Big Buck Bunny", dl["node_name"])
with tempfile.TemporaryDirectory() as tmp:
    out = os.path.join(tmp, "film")
    subprocess.run(["curl", "-s", "-r", f"0-{len(original) // 3}", "-o", out, dl["download_url"]], check=True)
    partial = os.path.getsize(out)
    r = subprocess.run(["curl", "-s", "-C", "-", "-o", out, "-w", "%{http_code}", dl["download_url"]], capture_output=True, text=True)
    with open(out, "rb") as f:
        got = f.read()
check(f"reprise à {partial} octets avec curl -C - (HTTP {r.stdout})", r.stdout == "206" and partial < len(original))
local_sha = hashlib.sha256(got).hexdigest()
check("fichier téléchargé identique à l'original", got == original)
sha = None
for _ in range(30):
    st, integ = api("GET", f"/api/v1/sources/{dl['source_id']}/integrity")
    if st == 200 and integ["status"] == "done":
        sha = integ["sha256"]
        break
    time.sleep(1)
check(f"SHA-256 annoncé par la gateway = SHA-256 du fichier reçu ({local_sha[:16]}…)", sha == local_sha)
st, h, _ = http("HEAD", dl["download_url"])
check("en-tête Content-Disposition avec un nom de fichier lisible",
      "Big%20Buck%20Bunny%20%282008%29" in h.get("content-disposition", ""))

print("4. Jetons et sessions")
token = url.split("/s/")[1].split("/")[0]
forged = url.replace(token, token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB"))
check("jeton falsifié -> 401", http("GET", forged, headers={"Range": "bytes=0-1"})[0] == 401)
st, _ = api("DELETE", f"/api/v1/sessions/{play['session_id']}")
check("fin de session -> jeton révoqué (401)", st == 204 and http("GET", url, headers={"Range": "bytes=0-1"})[0] == 401)

print("5. Profil navigateur")
st, web = api("POST", f"/api/v1/items/{bbb}/play", {"player": "web"})
check("Big Buck Bunny : la source MP4 H.264/AAC est choisie en direct", st == 200 and web["mode"] == "direct" and web["node_name"] == "Agent Un")
st, err = api("POST", f"/api/v1/items/{item_of('Sintel')}/play", {"player": "web"})
check("Sintel (MKV + AC3) : remux HLS proposé (Jalon 4)", st == 200 and err["mode"] == "remux" and "hls_url" in err)
api("DELETE", f"/api/v1/sessions/{err['session_id']}")

print("6. Bascule de source à la lecture")
subprocess.run([*COMPOSE, "stop", "agent-1"], check=True, capture_output=True)
check("Agent Un hors ligne", wait_for(lambda: node_status("Agent Un") == "offline", 90))
st, fb = api("POST", f"/api/v1/items/{bbb}/play", {"player": "external"})
st2, _, body = http("GET", fb["direct_url"], headers={"Range": "bytes=0-1023"}) if st == 200 else (st, {}, b"")
check("Big Buck Bunny servi par Agent Deux", st == 200 and fb["node_name"] == "Agent Deux"
      and st2 == 206 and body == local("Big Buck Bunny", "Agent Deux")[:1024])
subprocess.run([*COMPOSE, "start", "agent-1"], check=True, capture_output=True)
check("Agent Un de retour", wait_for(lambda: node_status("Agent Un") == "online", 60))

print("7. Jeton valide après un redémarrage de la gateway")
st, live = api("POST", f"/api/v1/items/{bbb}/play", {"player": "external"})
subprocess.run([*COMPOSE, "restart", "gateway"], check=True, capture_output=True)
ok = wait_for(lambda: node_status(live["node_name"]) == "online", 90)
st, _, body = http("GET", live["direct_url"], headers={"Range": "bytes=0-1023"})
check("la lecture reprend avec le même jeton", ok and st == 206 and body == local("Big Buck Bunny", live["node_name"])[:1024])

logs = subprocess.run([*COMPOSE, "logs", "--no-color", "gateway"], capture_output=True, text=True).stdout
check("aucun jeton en clair dans les journaux de la gateway", "/s/eyJ" not in logs and "/s/***/file" in logs)

print("\nJALON 3 :", "VALIDÉ ✅" if all(results) else "ÉCHEC ❌")
sys.exit(0 if all(results) else 1)
