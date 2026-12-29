import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_gateway import MASTER, Agent, movie

FILE = bytes(range(256)) * 4096  # 1 Mio de contenu déterministe


async def _chunks(data: bytes, size: int = 65536):
    for i in range(0, len(data), size):
        yield data[i : i + size]


def fake_agent(seen: list):
    """Simule l'API interne d'un agent : santé + fichier avec Range, et vérifie la signature."""

    def handler(request: httpx.Request) -> httpx.Response:
        from app.auth import node_secret, signature

        seen.append(request)
        if request.url.path == "/internal/v1/health":
            return httpx.Response(200, json={"status": "ok"})
        node_id = request.headers.get("x-node-under-test")
        ts = int(request.headers["x-mesh-ts"])
        expected = signature(node_secret(node_id), request.method, request.url.path, ts, b"")
        if request.headers["x-mesh-signature"] != expected:
            return httpx.Response(401)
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


def test_browser_needs_remux_for_mkv_ac3_but_external_player_is_direct(env):
    c, a, _ = env
    f = movie("f/sintel.mkv", "Sintel", 2010)
    f["tracks"] = [{"kind": "audio", "idx": 1, "codec": "ac3", "channels": 6, "is_default": True}]
    item_id = _sync_and_item(c, a, [f])
    r = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"})
    assert r.status_code == 409 and r.json()["detail"]["required_mode"] == "remux"
    r = c.post(f"/api/v1/items/{item_id}/play", json={"player": "external"})
    assert r.status_code == 200 and r.json()["mode"] == "direct"


def test_play_prefers_direct_source_over_remux(env):
    c, a, _ = env
    b = Agent(c, "B")
    b.heartbeat()
    a.full_sync([movie("f/bbb.mkv", "Big Buck Bunny", 2008)])  # mkv -> remux pour un navigateur
    b.full_sync([mp4("f/bbb.mp4")])  # mp4 h264/aac -> direct
    t = c.get("/api/v1/titles").json()["items"][0]
    item_id = c.get(f"/api/v1/titles/{t['id']}").json()["item_id"]
    play = c.post(f"/api/v1/items/{item_id}/play", json={"player": "web"}).json()
    assert play["node_name"] == "B" and play["alternatives"] == 1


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
