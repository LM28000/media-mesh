import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_gateway import MASTER, Agent, movie

FILE = bytes(range(256)) * 4096  # 1 Mio de contenu déterministe
PLAYLIST = "#EXTM3U\n#EXTINF:4.000,\nseg00000.ts\n#EXT-X-ENDLIST\n"
STATE: dict = {}


async def _chunks(data: bytes, size: int = 65536):
    for i in range(0, len(data), size):
        yield data[i : i + size]


def fake_agent(seen: list):
    """Simule l'API interne d'un agent : identité + fichier avec Range, et vérifie la signature."""

    def handler(request: httpx.Request) -> httpx.Response:
        from app.auth import node_secret, signature

        seen.append(request)
        if request.url.path == "/internal/v1/health":
            return httpx.Response(200, json={"status": "ok"})
        ts = int(request.headers["x-mesh-ts"])
        # Le nœud visé est celui dont la signature correspond (plusieurs nœuds partagent l'hôte de test).
        candidates = [request.headers.get("x-node-under-test"), *STATE.get("nodes", [])]
        node_id = next((n for n in candidates if n and request.headers["x-mesh-signature"]
                        == signature(node_secret(n), request.method, request.url.path, ts, request.content)), None)
        if node_id is None:
            return httpx.Response(401)
        if request.url.path == "/internal/v1/whoami":
            return httpx.Response(200, json={"node_id": node_id})
        parts = request.url.path.split("/")
        if parts[3:4] == ["hls"]:
            sid = parts[4]
            if request.method == "POST":
                if STATE["slots_full"]:
                    return httpx.Response(503, json={"detail": "plein"})
                STATE["hls_sessions"].add(sid)
                STATE["created"].append(json.loads(request.content))
                return httpx.Response(200, json={"status": "ok"})
            if request.method == "DELETE":
                STATE["hls_sessions"].discard(sid)
                return httpx.Response(204)
            if sid not in STATE["hls_sessions"]:
                return httpx.Response(404, json={"detail": "session inconnue", "code": "unknown_session"})
            if parts[5] == "index.m3u8":
                return httpx.Response(200, content=_chunks(PLAYLIST.encode()), headers={"content-type": "application/vnd.apple.mpegurl"})
            return httpx.Response(200, content=_chunks(b"TS" * 100), headers={"content-type": "video/mp2t"})
        if parts[5:6] == ["subtitles"]:
            if STATE.get("old_agent"):
                return httpx.Response(404, json={"detail": "Not Found"})  # agent 0.6 : route absente
            return httpx.Response(200, content=b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n")
        rng = request.headers.get("range")
        if rng:
            start, end = rng.removeprefix("bytes=").split("-")
            start, end = int(start), int(end or len(FILE) - 1)
            part = FILE[start : end + 1]
            return httpx.Response(
                206,
                content=_chunks(part),
                headers={
                    "content-range": f"bytes {start}-{end}/{len(FILE)}",
                    "content-length": str(len(part)),
                    "accept-ranges": "bytes",
                    "content-type": "video/mp4",
                },
            )
        return httpx.Response(
            200,
            content=_chunks(FILE),
            headers={"content-length": str(len(FILE)), "accept-ranges": "bytes", "content-type": "video/mp4"},
        )

    return handler


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MESH_DB_PATH", str(tmp_path / "gw.db"))
    monkeypatch.setenv("MESH_MASTER_KEY", MASTER)
    monkeypatch.setenv("MESH_BOOTSTRAP_JOIN_TOKENS", "join-token-dev")
    monkeypatch.setenv("MESH_DEV_USER", "louis")
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    from app import agents
    from app.config import get_settings

    get_settings.cache_clear()
    from app.main import app

    seen: list = []
    STATE.clear()
    STATE.update(slots_full=False, hls_sessions=set(), created=[])
    with TestClient(app) as c:
        a = Agent(c, "A")
        a.heartbeat()

        # Ajoute l'identité du nœud dans chaque requête pour que le faux agent vérifie la bonne signature.
        async def add_node(request):
            request.headers["x-node-under-test"] = a.node_id

        monkeypatch.setattr(
            agents, "_client", httpx.AsyncClient(transport=httpx.MockTransport(fake_agent(seen)), event_hooks={"request": [add_node]})
        )
        yield c, a, seen
    get_settings.cache_clear()


def _sync_and_item(c, a, files):
    a.full_sync(files)
    t = c.get("/api/v1/titles").json()["items"][0]
    return c.get(f"/api/v1/titles/{t['id']}").json()["item_id"]


def mp4(rel="f/bbb.mp4"):
    f = movie(rel, "Big Buck Bunny", 2008)
    f["container"] = "mp4"
    return f


def test_direct_play_range_and_download(env):
    c, a, seen = env
    item_id = _sync_and_item(c, a, [mp4()])
    r = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"})
    assert r.status_code == 200, r.text
    play = r.json()
    assert play["mode"] == "direct" and play["node_name"] == "A"
    path = play["direct_url"].replace("http://testserver", "")

    r = c.get(path, headers={"Range": "bytes=524288-525311"})
    assert r.status_code == 206
    assert r.headers["content-range"] == f"bytes 524288-525311/{len(FILE)}"
    assert r.content == FILE[524288:525312]
    assert seen[-1].headers["range"] == "bytes=524288-525311"  # Range relayé tel quel

    r = c.get(play["download_url"].replace("http://testserver", ""))
    assert r.status_code == 200 and r.content == FILE
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''Big%20Buck%20Bunny%20%282008%29.mp4"


def test_token_rejections(env):
    c, a, _ = env
    item_id = _sync_and_item(c, a, [mp4()])
    play = c.post(f"/api/v1/items/{item_id}/play", json={}).json()
    path = play["direct_url"].replace("http://testserver", "")
    token = path.split("/")[2]
    body, sig = token.split(".")
    assert c.get(path.replace(sig, sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB"))).status_code == 401

    from app import tokens

    expired, _ = tokens.issue(play["session_id"], play["source_id"], "direct", -1)
    assert c.get(f"/s/{expired}/file").status_code == 401

    assert c.delete(f"/api/v1/sessions/{play['session_id']}").status_code == 204
    assert c.get(path).status_code == 401  # session terminée : jeton révoqué


def test_ping_renews_token_and_records_progress(env):
    c, a, _ = env
    item_id = _sync_and_item(c, a, [mp4()])
    play = c.post(f"/api/v1/items/{item_id}/play", json={}).json()
    r = c.post(f"/api/v1/sessions/{play['session_id']}/ping", json={"position_sec": 590})
    assert r.status_code == 200 and r.json()["expires_at"] >= play["expires_at"]
    renewed = r.json()["direct_url"].replace("http://testserver", "")
    assert c.get(renewed, headers={"Range": "bytes=0-9"}).status_code == 206
    from app.db import connect

    conn = connect()
    wp = conn.execute("SELECT position_sec, completed FROM watch_progress").fetchone()
    conn.close()
    assert tuple(wp) == (590, 1)  # 590 s sur 600 : considéré comme vu


def _sintel(c, a):
    f = movie("f/sintel.mkv", "Sintel", 2010)
    f["tracks"] = [{"kind": "audio", "idx": 1, "codec": "ac3", "channels": 6, "is_default": True}]
    return _sync_and_item(c, a, [f])


def test_browser_gets_remux_hls_for_mkv_ac3_but_external_player_is_direct(env):
    c, a, _ = env
    item_id = _sintel(c, a)
    r = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"})
    assert r.status_code == 200, r.text
    play = r.json()
    assert play["mode"] == "remux" and play["profile"] == "remux"
    assert STATE["created"][-1]["mode"] == "remux"
    r = c.get(play["hls_url"].replace("http://testserver", ""))
    assert r.status_code == 200 and "seg00000.ts" in r.text and r.headers["cache-control"] == "no-cache"
    seg = c.get(play["hls_url"].replace("http://testserver", "").replace("index.m3u8", "seg00000.ts"))
    assert seg.status_code == 200 and seg.content.startswith(b"TS")
    assert c.get(play["hls_url"].replace("http://testserver", "").replace("index.m3u8", "../etc")).status_code == 404
    r = c.post(f"/api/v1/items/{item_id}/play", json={"player": "external"})
    assert r.status_code == 200 and r.json()["mode"] == "direct" and "hls_url" not in r.json()


def test_hevc_is_transcoded_with_profile(env):
    c, a, _ = env
    f = movie("f/bbb.mkv", "Big Buck Bunny", 2008, 1920, 1080, "hevc")
    item_id = _sync_and_item(c, a, [f])
    play = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"}).json()
    assert play["mode"] == "transcode" and play["profile"] == "h264-1080"
    low = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web", "max_kbps": 3000}).json()
    assert low["profile"] == "h264-720"


def test_slots_full_returns_503(env):
    c, a, _ = env
    item_id = _sync_and_item(c, a, [movie("f/bbb.mkv", "Big Buck Bunny", 2008, 1920, 1080, "hevc")])
    STATE["slots_full"] = True
    r = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"})
    assert r.status_code == 503 and "emplacements" in r.json()["detail"]


def test_hls_session_recreated_when_agent_forgot_it(env):
    c, a, _ = env
    play = c.post(f"/api/v1/items/{_sintel(c, a)}/play", json={"player": "web"}).json()
    STATE["hls_sessions"].clear()  # l'agent a fermé la session (pause prolongée)
    r = c.get(play["hls_url"].replace("http://testserver", ""))
    assert r.status_code == 200 and len(STATE["created"]) == 2


def test_end_session_frees_agent_slot(env):
    c, a, _ = env
    play = c.post(f"/api/v1/items/{_sintel(c, a)}/play", json={"player": "web"}).json()
    assert play["session_id"] in STATE["hls_sessions"]
    assert c.delete(f"/api/v1/sessions/{play['session_id']}").status_code == 204
    assert play["session_id"] not in STATE["hls_sessions"]
    assert c.get(play["hls_url"].replace("http://testserver", "")).status_code == 401


def test_idle_session_token_refused(env):
    c, a, _ = env
    play = c.post(f"/api/v1/items/{_sync_and_item(c, a, [mp4()])}/play", json={}).json()
    from app.db import connect

    conn = connect()
    conn.execute("UPDATE playback_sessions SET last_activity = last_activity - 4 * 3600")
    conn.close()
    assert c.get(play["direct_url"].replace("http://testserver", ""), headers={"Range": "bytes=0-1"}).status_code == 401
    from app.playback import end_idle_sessions

    conn = connect()
    assert end_idle_sessions(conn) == 1
    conn.close()


def test_play_prefers_direct_source_over_remux(env):
    c, a, _ = env
    b = Agent(c, "B")
    b.heartbeat()
    STATE.setdefault("nodes", []).append(b.node_id)
    a.full_sync([movie("f/bbb.mkv", "Big Buck Bunny", 2008)])  # mkv -> remux pour un navigateur
    b.full_sync([mp4("f/bbb.mp4")])  # mp4 h264/aac -> direct
    t = c.get("/api/v1/titles").json()["items"][0]
    item_id = c.get(f"/api/v1/titles/{t['id']}").json()["item_id"]
    play = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"}).json()
    assert play["node_name"] == "B" and play["mode"] == "direct" and play["alternatives"] == 1


def test_no_online_source(env):
    c, a, _ = env
    item_id = _sync_and_item(c, a, [mp4()])
    from app.db import connect

    conn = connect()
    conn.execute("UPDATE nodes SET status = 'offline'")
    conn.close()
    assert c.post(f"/api/v1/items/{item_id}/play", json={}).status_code == 503


def test_play_requires_user(env, monkeypatch):
    c, a, _ = env
    from app.config import get_settings

    monkeypatch.delenv("MESH_DEV_USER")
    get_settings.cache_clear()
    assert c.post("/api/v1/items/x/play", json={}).status_code == 401


def test_decide_mode_matrix():
    from app.playback import PlayIn, decide_mode

    def src(container, video, kbps=5000):
        return {"container": container, "video_codec": video, "bitrate_kbps": kbps}

    def audio(codec):
        return [{"kind": "audio", "codec": codec, "is_default": 1}]

    web = PlayIn()
    assert decide_mode(src("mp4", "h264"), audio("aac"), web) == "direct"
    assert decide_mode(src("mkv", "h264"), audio("aac"), web) == "remux"
    assert decide_mode(src("mp4", "h264"), audio("ac3"), web) == "remux"
    assert decide_mode(src("mkv", "hevc"), audio("aac"), web) == "transcode"
    assert decide_mode(src("mp4", "h264", 40000), audio("aac"), PlayIn(max_kbps=20000)) == "transcode"
    assert decide_mode(src("mkv", "hevc"), audio("truehd"), PlayIn(player="external")) == "direct"
    assert decide_mode(src("mp4", "hevc"), audio("aac"), PlayIn(video=["h264", "hevc"])) == "direct"


def test_access_log_masks_tokens():
    import logging

    from app.main import MaskStreamTokens

    rec = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s"', ("1.2.3.4", "GET", "/s/abc.def/file?dl=1"), None)
    MaskStreamTokens().filter(rec)
    assert rec.getMessage() == '1.2.3.4 - "GET /s/***/file?dl=1"'


# --- Choix des pistes (app) -------------------------------------------------------------------


def two_audio(rel="f/vo-vf.mp4"):
    f = mp4(rel)
    f["tracks"] = [
        {"kind": "audio", "idx": 1, "codec": "ac3", "language": "eng", "channels": 6, "is_default": True},
        {"kind": "audio", "idx": 2, "codec": "aac", "language": "fre", "channels": 2, "is_default": False},
        {"kind": "subtitle", "idx": 3, "codec": "subrip", "language": "fre", "is_forced": False},
        {"kind": "subtitle", "idx": 1000, "codec": "subrip", "language": "fre", "is_forced": False,
         "external_rel_path": "f/vo-vf.fr.srt"},
    ]
    return f


def test_audio_track_choice_changes_mode_and_reaches_agent(env):
    c, a, seen = env
    item_id = _sync_and_item(c, a, [two_audio()])
    # Piste par défaut (AC3) illisible par le navigateur : remux, l'agent reçoit la piste 1.
    play = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"}).json()
    assert play["mode"] == "remux" and play["audio_index"] == 1 and STATE["created"][-1]["audio_index"] == 1
    c.delete(f"/api/v1/sessions/{play['session_id']}")
    # VF demandée par langue (« fra » trouve « fre ») : piste AAC, lecture directe.
    play = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web", "audio_language": "fra"}).json()
    assert play["mode"] == "direct" and play["audio_index"] == 2
    assert [t["idx"] for t in play["tracks"]["audio"]] == [1, 2]
    c.delete(f"/api/v1/sessions/{play['session_id']}")
    # Index de piste : seulement avec une version précise.
    assert c.post(f"/api/v1/items/{item_id}/play", json={"audio_index": 2}).status_code == 422
    play = c.post(f"/api/v1/items/{item_id}/play", json={"audio_index": 2, "source_id": play["source_id"]}).json()
    assert play["mode"] == "direct" and play["audio_index"] == 2
    assert c.post(f"/api/v1/items/{item_id}/play", json={"source_id": "inconnue"}).status_code == 503


def test_app_profile_plays_mkv_hevc_ac3_directly(env):
    c, a, seen = env
    f = movie("f/uhd.mkv", "Sintel", 2010, w=3840, h=2160, codec="hevc")
    f["tracks"][0]["codec"] = "ac3"
    item_id = _sync_and_item(c, a, [f])
    app = {"player": "app", "video": ["h264", "hevc", "av1"], "audio": ["aac", "ac3", "eac3", "dts", "opus"], "containers": ["mkv", "mp4"]}
    play = c.post(f"/api/v1/items/{item_id}/play", json=app).json()
    assert play["mode"] == "direct"
    c.delete(f"/api/v1/sessions/{play['session_id']}")
    assert c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"}).json()["mode"] == "transcode"


def test_external_subtitles_served_and_old_agent_degrades(env):
    c, a, seen = env
    item_id = _sync_and_item(c, a, [two_audio()])
    play = c.post(f"/api/v1/items/{item_id}/play", json={"player": "app"}).json()
    subs = {s["idx"]: s for s in play["tracks"]["subtitles"]}
    assert "url" not in subs[3] and subs[1000]["external"] is True
    url = subs[1000]["url"].replace("http://testserver", "")
    r = c.get(url)
    assert r.status_code == 200 and b"Bonjour" in r.content and r.headers["content-type"].startswith("application/x-subrip")
    assert seen[-1].url.path.endswith("/subtitles/1000")
    assert c.get(url.replace("/sub/1000", "/sub/3")).status_code == 404  # piste intégrée : lue dans le fichier
    STATE["old_agent"] = True
    r = c.get(url)
    assert r.status_code == 404 and "mis à jour" in r.json()["detail"]


def test_ping_keeps_chosen_audio_for_hls_restart(env):
    c, a, seen = env
    from app import tokens

    f = two_audio("f/vo-vf.mkv")
    f["container"] = "mkv"
    item_id = _sync_and_item(c, a, [f])
    play = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web", "audio_language": "fr"}).json()
    assert play["mode"] == "remux" and STATE["created"][-1]["audio_index"] == 2
    renewed = c.post(f"/api/v1/sessions/{play['session_id']}/ping", json={"position_sec": 10}).json()
    token = renewed["hls_url"].split("/s/")[1].split("/")[0]
    assert tokens.verify(token)["a"] == 2
    STATE["hls_sessions"].clear()  # l'agent a redémarré : la session est recréée avec la même piste
    assert c.get(renewed["hls_url"].replace("http://testserver", "")).status_code == 200
    assert STATE["created"][-1]["audio_index"] == 2
