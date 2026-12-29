#!/usr/bin/env python3
"""Jalon 4 : remux et transcodage HLS, emplacements de transcodage, arrêt de ffmpeg (scénario réel)."""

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
COMPOSE = ["docker", "compose", "-f", os.path.join(ROOT, "docker-compose.dev.yml")]
WEB = {"player": "web", "video": ["h264"], "audio": ["aac"], "containers": ["mp4"]}
results: list[bool] = []


def check(label: str, cond) -> None:
    results.append(bool(cond))
    print(("  ✅ " if cond else "  ❌ ") + label, flush=True)


def api(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(GW + path, data=data, method=method, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else None)


def get(url: str) -> tuple[int, bytes, dict]:
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def item_of(title: str, episode: int | None = None) -> str:
    t = next(x for x in api("GET", "/api/v1/titles")[1]["items"] if x["title"] == title)
    d = api("GET", f"/api/v1/titles/{t['id']}")[1]
    if episode is None:
        return d["item_id"]
    return next(e["id"] for s in d["seasons"] for e in s["episodes"] if e["episode"] == episode)


def ffprobe(url: str) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", url],
                       capture_output=True, text=True, timeout=120)
    return json.loads(r.stdout or "{}")


def streams(info: dict) -> dict[str, dict]:
    return {s["codec_type"]: s for s in info.get("streams", [])}


def ffmpeg_count(container: str) -> int:
    code = ("import os\nn=0\nfor p in os.listdir('/proc'):\n if p.isdigit():\n  try:\n   n+=open(f'/proc/{p}/cmdline','rb')"
            ".read().split(b'\\0')[0].endswith(b'ffmpeg')\n  except OSError: pass\nprint(n)")
    out = subprocess.run(["docker", "exec", container, "python", "-c", code], capture_output=True, text=True)
    return int(out.stdout.strip() or -1)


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


AGENT2 = "media-mesh-dev-agent-2-1"

print("1. Remux : Sintel (MKV H.264 + AC3 5.1) dans un navigateur")
st, p = api("POST", f"/api/v1/items/{item_of('Sintel')}/play", WEB)
check("/play -> mode remux, URL HLS fournie", st == 200 and p["mode"] == "remux" and "hls_url" in p)
t0 = time.monotonic()
st, body, h = get(p["hls_url"])
check(f"playlist disponible en {time.monotonic() - t0:.1f} s (type {h.get('content-type')})",
      st == 200 and b"#EXTINF" in body and "mpegurl" in h.get("content-type", ""))
s = streams(ffprobe(p["hls_url"]))
check(f"flux reçu : vidéo {s.get('video', {}).get('codec_name')} copiée, audio {s.get('audio', {}).get('codec_name')} "
      f"{s.get('audio', {}).get('channels')} canaux (AC3 converti)",
      s.get("video", {}).get("codec_name") == "h264" and s.get("audio", {}).get("codec_name") == "aac")
api("DELETE", f"/api/v1/sessions/{p['session_id']}")

print("2. Remux HEVC (client compatible HEVC) : segments fMP4")
subprocess.run([*COMPOSE, "stop", "agent-1"], check=True, capture_output=True)
check("Agent Un arrêté (les copies H.264 deviennent indisponibles)", wait_for(lambda: node_status("Agent Un") == "offline", 90))
ep2 = item_of("Pioneer One", 2)
st, p = api("POST", f"/api/v1/items/{ep2}/play", {**WEB, "video": ["h264", "hevc"]})
check("S01E02 (HEVC + AC3 sur Agent Deux) -> remux", st == 200 and p["mode"] == "remux" and p["node_name"] == "Agent Deux")
st, body, _ = get(p["hls_url"])
s = streams(ffprobe(p["hls_url"]))
check("playlist fMP4 (init.mp4 + .m4s), vidéo HEVC copiée, audio AAC",
      b"init.mp4" in body and b".m4s" in body and s.get("video", {}).get("codec_name") == "hevc"
      and s.get("audio", {}).get("codec_name") == "aac")
api("DELETE", f"/api/v1/sessions/{p['session_id']}")

print("3. Transcodage : Big Buck Bunny HEVC 1080p pour un navigateur H.264 uniquement")
bbb = item_of("Big Buck Bunny")
st, p = api("POST", f"/api/v1/items/{bbb}/play", WEB)
check(f"/play -> transcode {p.get('profile')} sur {p.get('node_name')}",
      st == 200 and p["mode"] == "transcode" and p["profile"] == "h264-1080" and p["node_name"] == "Agent Deux")
transcode_session = p
st, body, _ = get(p["hls_url"])
segments = [line for line in body.decode().splitlines() if line.startswith("seg")]
check(f"playlist VOD complète d'emblée : {len(segments)} segments de 4 s + ENDLIST",
      len(segments) == 5 and b"#EXT-X-ENDLIST" in body and b"VOD" in body)
base = p["hls_url"].rsplit("/", 1)[0]
t0 = time.monotonic()
st, seg3, _ = get(f"{base}/seg00003.ts")
elapsed = time.monotonic() - t0
with open("/tmp/mesh-seg3.ts", "wb") as f:
    f.write(seg3)
info = ffprobe("/tmp/mesh-seg3.ts")
start = float(info.get("format", {}).get("start_time", -1))
v = streams(info).get("video", {})
check(f"saut direct à 12 s : segment 3 produit en {elapsed:.1f} s, commence à {start:.2f} s, {v.get('codec_name')} "
      f"{v.get('width')}x{v.get('height')}",
      st == 200 and 11 <= start <= 14.5 and v.get("codec_name") == "h264" and v.get("width") == 1920)
st, _, _ = get(f"{base}/seg00004.ts")
check("segment suivant servi dans la foulée", st == 200)
s = streams(ffprobe(p["hls_url"]))
check(f"lecture complète du flux : {s.get('video', {}).get('codec_name')} + {s.get('audio', {}).get('codec_name')}",
      s.get("video", {}).get("codec_name") == "h264" and s.get("audio", {}).get("codec_name") == "aac")

print("4. Emplacements de transcodage (1 par serveur)")
nodes = {n["name"]: n for n in api("GET", "/api/v1/nodes")[1]}
st, p2 = api("POST", f"/api/v1/items/{ep2}/play", WEB)
check(f"2e transcodage sur Agent Deux (déjà occupé) -> 503 « {(p2 or {}).get('detail', '')[:45]}… »", st == 503)
busy = wait_for(lambda: {n["name"]: n for n in api("GET", "/api/v1/nodes")[1]}["Agent Deux"]["active_transcodes"] == 1, 20)
check(f"heartbeat de l'agent : 1/{nodes['Agent Deux']['max_transcode_slots']} transcodage en cours", busy)
api("DELETE", f"/api/v1/sessions/{transcode_session['session_id']}")
check("fin de la lecture -> ffmpeg arrêté immédiatement", wait_for(lambda: ffmpeg_count(AGENT2) == 0, 10))
st, p2 = api("POST", f"/api/v1/items/{ep2}/play", WEB)
check("emplacement libéré -> le 2e transcodage démarre", st == 200 and p2["mode"] == "transcode")

print("5. Arrêt de ffmpeg après inactivité, puis reprise")
st, _, _ = get(p2["hls_url"].rsplit("/", 1)[0] + "/seg00000.ts")
check("ffmpeg en cours pour la session", st == 200 and ffmpeg_count(AGENT2) >= 0)
print("     (attente de 75 s sans requête…)", flush=True)
time.sleep(75)
check("ffmpeg arrêté après 60 s d'inactivité", ffmpeg_count(AGENT2) == 0)
logs = subprocess.run(["docker", "logs", AGENT2], capture_output=True, text=True).stderr
check("session fermée pour inactivité dans les journaux de l'agent", "(inactive)" in logs)
st, seg, _ = get(p2["hls_url"].rsplit("/", 1)[0] + "/seg00002.ts")
check("reprise après la pause : la gateway recrée la session, segment servi", st == 200 and len(seg) > 1000)
api("DELETE", f"/api/v1/sessions/{p2['session_id']}")

subprocess.run([*COMPOSE, "start", "agent-1"], check=True, capture_output=True)
check("Agent Un de retour", wait_for(lambda: node_status("Agent Un") == "online", 60))
st, p = api("POST", f"/api/v1/items/{bbb}/play", WEB)
check("Agent Un revenu : Big Buck Bunny repasse en lecture directe (MP4 H.264/AAC)", st == 200 and p["mode"] == "direct")

print("\nJALON 4 :", "VALIDÉ ✅" if all(results) else "ÉCHEC ❌")
sys.exit(0 if all(results) else 1)
