import json
import time

import pytest
from fastapi.testclient import TestClient

MASTER = "test-master-key-0123456789abcdef0123456789"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MESH_DB_PATH", str(tmp_path / "gw.db"))
    monkeypatch.setenv("MESH_MASTER_KEY", MASTER)
    monkeypatch.setenv("MESH_ADMIN_TOKEN", "admin")
    monkeypatch.setenv("MESH_BOOTSTRAP_JOIN_TOKENS", "join-token-dev")
    monkeypatch.setenv("MESH_DEV_USER", "louis")
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    from app.config import get_settings

    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c
    get_settings.cache_clear()


class Agent:
    def __init__(self, client: TestClient, name: str):
        self.c = client
        r = client.post("/agent/v1/enroll", json={"join_token": "join-token-dev", "name": name})
        assert r.status_code == 200, r.text
        self.node_id, self.secret = r.json()["node_id"], r.json()["node_secret"]

    def post(self, path, payload):
        from app.auth import signature

        body = json.dumps(payload).encode()
        ts = int(time.time())
        return self.c.post(
            path,
            content=body,
            headers={
                "content-type": "application/json",
                "x-mesh-node": self.node_id,
                "x-mesh-ts": str(ts),
                "x-mesh-signature": signature(self.secret, "POST", path, ts, body),
            },
        )

    def heartbeat(self):
        r = self.post("/agent/v1/heartbeat", {"name": None})
        assert r.status_code == 200, r.text
        return r.json()

    def full_sync(self, files, commit=True):
        gen = self.post("/agent/v1/sync/begin", {}).json()["generation"]
        r = self.post("/agent/v1/sync/batch", {"generation": gen, "files": files})
        assert r.status_code == 200, r.text
        if commit:
            r = self.post("/agent/v1/sync/commit", {"generation": gen, "total_files": len(files)})
            assert r.status_code == 200, r.text
            return r.json()
        return gen


def movie(rel, title, year, w=1280, h=720, codec="h264", qh=None):
    return {
        "rel_path": rel,
        "size_bytes": 1000,
        "mtime": 1,
        "quick_hash": qh or f"hash-{rel}",
        "container": "mkv",
        "video_codec": codec,
        "width": w,
        "height": h,
        "duration_sec": 600,
        "tracks": [{"kind": "audio", "idx": 1, "codec": "aac", "language": "eng", "channels": 2, "is_default": True}],
        "parsed": {"kind": "movie", "title": title, "year": year},
    }


def episode(rel, show, year, s, e):
    f = movie(rel, show, year)
    f["parsed"] = {"kind": "episode", "title": show, "year": year, "season": s, "episode": e}
    return f


def test_rejects_bad_signature(client):
    a = Agent(client, "A")
    a.secret = "wrong"
    assert a.post("/agent/v1/heartbeat", {}).status_code == 401


def test_rejects_unknown_join_token(client):
    r = client.post("/agent/v1/enroll", json={"join_token": "not-a-real-token", "name": "X"})
    assert r.status_code == 403


def test_single_use_join_token(client):
    tok = client.post("/api/v1/admin/join-tokens", json={"label": "Paul"}, headers={"Authorization": "Bearer admin"})
    token = tok.json()["join_token"]
    assert client.post("/agent/v1/enroll", json={"join_token": token, "name": "Paul"}).status_code == 200
    assert client.post("/agent/v1/enroll", json={"join_token": token, "name": "Paul"}).status_code == 403


def test_dedup_movies_and_series_across_nodes(client):
    a, b = Agent(client, "Agent Un"), Agent(client, "Agent Deux")
    a.heartbeat()
    b.heartbeat()
    a.full_sync(
        [
            movie("films/Big Buck Bunny (2008)/Big Buck Bunny (2008).mp4", "Big Buck Bunny", 2008),
            movie("films/Sintel (2010)/Sintel (2010).mkv", "Sintel", 2010),
            episode("series/Pioneer One (2010)/S01/E01.mkv", "Pioneer One", 2010, 1, 1),
            episode("series/Pioneer One (2010)/S01/E02.mkv", "Pioneer One", 2010, 1, 2),
        ]
    )
    b.full_sync(
        [
            movie("films/Big.Buck.Bunny.2008.1080p.mkv", "Big Buck Bunny", 2008, 1920, 1080, "hevc"),
            movie("films/Tears of Steel (2012)/Tears of Steel (2012).mp4", "Tears of Steel", 2012),
            episode("series/Pioneer One (2010)/S01/E02.mkv", "Pioneer One", 2010, 1, 2),
            episode("series/Pioneer One (2010)/S01/E03.mkv", "Pioneer One", 2010, 1, 3),
        ]
    )
    titles = client.get("/api/v1/titles").json()
    by_name = {t["title"]: t for t in titles["items"]}
    assert titles["total"] == 4
    assert by_name["Big Buck Bunny"]["total_sources"] == 2
    series = by_name["Pioneer One"]
    assert series["kind"] == "series" and series["episodes"] == 3 and series["total_sources"] == 4

    detail = client.get(f"/api/v1/titles/{series['id']}").json()
    eps = detail["seasons"][0]["episodes"]
    assert [e["episode"] for e in eps] == [1, 2, 3]
    assert len(eps[1]["sources"]) == 2

    bbb = client.get(f"/api/v1/titles/{by_name['Big Buck Bunny']['id']}").json()
    assert {s["resolution"] for s in bbb["sources"]} == {"720p", "1080p"}


def test_presence_and_availability(client):
    from app.db import connect
    from app.presence import mark_stale_nodes_offline

    a, b = Agent(client, "A"), Agent(client, "B")
    a.heartbeat()
    b.heartbeat()
    a.full_sync([movie("f/x.mkv", "Shared", 2000), movie("f/y.mkv", "Only A", 2001)])
    b.full_sync([movie("f/z.mkv", "Shared", 2000)])

    conn = connect()
    conn.execute("UPDATE nodes SET last_heartbeat = last_heartbeat - 100 WHERE id = ?", (a.node_id,))
    assert mark_stale_nodes_offline(conn, 45) == ["A"]
    conn.close()

    nodes = {n["name"]: n for n in client.get("/api/v1/nodes").json()}
    assert nodes["A"]["status"] == "offline" and nodes["B"]["status"] == "online"
    items = {t["title"]: t for t in client.get("/api/v1/titles").json()["items"]}
    assert items["Shared"]["available"] is True and items["Shared"]["available_sources"] == 1
    assert items["Only A"]["available"] is False
    available = client.get("/api/v1/titles", params={"available": True}).json()
    assert [t["title"] for t in available["items"]] == ["Shared"]

    a.heartbeat()
    assert {n["name"]: n["status"] for n in client.get("/api/v1/nodes").json()}["A"] == "online"


def test_removed_file_marked_absent_only_after_commit(client):
    a = Agent(client, "A")
    a.heartbeat()
    a.full_sync([movie("f/1.mkv", "One", 2001), movie("f/2.mkv", "Two", 2002)])
    # Scan interrompu : batch partiel sans commit -> rien ne disparaît.
    a.full_sync([movie("f/1.mkv", "One", 2001)], commit=False)
    assert client.get("/api/v1/titles").json()["total"] == 2
    # Scan complet sans « Two » -> retiré.
    r = a.full_sync([movie("f/1.mkv", "One", 2001)])
    assert r["marked_absent"] == 1
    assert [t["title"] for t in client.get("/api/v1/titles").json()["items"]] == ["One"]


def test_commit_refuses_incomplete_sync(client):
    a = Agent(client, "A")
    a.heartbeat()
    gen = a.full_sync([movie("f/1.mkv", "One", 2001)], commit=False)
    r = a.post("/agent/v1/sync/commit", {"generation": gen, "total_files": 2})
    assert r.status_code == 409


def test_stale_generation_rejected(client):
    a = Agent(client, "A")
    a.heartbeat()
    old = a.post("/agent/v1/sync/begin", {}).json()["generation"]
    a.post("/agent/v1/sync/begin", {})
    r = a.post("/agent/v1/sync/batch", {"generation": old, "files": [movie("f/1.mkv", "One", 2001)]})
    assert r.status_code == 409


def test_rebuilt_gateway_recognises_agent(client):
    """Un agent signé avec un secret dérivé de la clé maître est recréé même si la base a été perdue."""
    from app.db import connect

    a = Agent(client, "A")
    conn = connect()
    conn.execute("DELETE FROM nodes")
    conn.close()
    hb = a.heartbeat()
    assert hb["committed_generation"] == 0  # l'agent saura qu'il doit tout renvoyer
    assert len(client.get("/api/v1/nodes").json()) == 1


def test_merge_titles_on_same_tmdb(client):
    """Fusion utilisée par l'enrichissement TMDB : « Big Buck Bunny » sans année rejoint la fiche identifiée."""
    from app.db import connect, transaction
    from app.library import merge_titles

    a = Agent(client, "A")
    a.heartbeat()
    a.full_sync([movie("f/1.mkv", "Big Buck Bunny", 2008), movie("f/2.mkv", "Big Buck Bunny", None)])
    ids = {t["year"]: t["id"] for t in client.get("/api/v1/titles").json()["items"]}
    assert len(ids) == 2
    conn = connect()
    with transaction(conn):
        merge_titles(conn, ids[None], ids[2008])
    conn.close()
    titles = client.get("/api/v1/titles").json()["items"]
    assert len(titles) == 1 and titles[0]["total_sources"] == 2
    # Un nouveau scan avec l'ancien nom retombe sur la fiche fusionnée (via les alias).
    a.full_sync([movie("f/1.mkv", "Big Buck Bunny", 2008), movie("f/2.mkv", "Big Buck Bunny", None)])
    assert len(client.get("/api/v1/titles").json()["items"]) == 1


def test_probe_degrades_and_recovers(client):
    from app.db import connect
    from app.presence import DEGRADE_AFTER_FAILURES, nodes_to_probe, record_probe

    a = Agent(client, "A")
    a.heartbeat()
    conn = connect()
    target = nodes_to_probe(conn)[0]
    assert target["overlay_host"] == "testclient"  # adresse observée, pas déclarée
    for _ in range(DEGRADE_AFTER_FAILURES - 1):
        assert record_probe(conn, a.node_id, ok=False) == "online"  # une seule erreur ne suffit pas
    assert record_probe(conn, a.node_id, ok=False) == "degraded"
    conn.close()

    a.full_sync([movie("f/1.mkv", "One", 2001)])
    a.heartbeat()  # un heartbeat ne lève pas « degraded »
    assert client.get("/api/v1/nodes").json()[0]["status"] == "degraded"
    assert client.get("/api/v1/titles").json()["items"][0]["available"] is False

    conn = connect()
    assert record_probe(conn, a.node_id, ok=True) == "online"
    conn.close()
    assert client.get("/api/v1/titles").json()["items"][0]["available"] is True


def test_offline_node_is_not_probed(client):
    from app.db import connect
    from app.presence import mark_stale_nodes_offline, nodes_to_probe

    a = Agent(client, "A")
    a.heartbeat()
    conn = connect()
    mark_stale_nodes_offline(conn, 45, at=10**10)
    assert nodes_to_probe(conn) == []
    conn.close()


def test_migration_from_v1(tmp_path):
    import sqlite3

    from app.db import SCHEMA, SCHEMA_VERSION, init_db

    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    old.execute("PRAGMA user_version = 1")
    old.execute("INSERT INTO nodes(id, name, created_at) VALUES ('n1', 'Ancien', 0)")
    old.commit()
    old.close()
    init_db(path)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT name, probe_failures FROM nodes").fetchone() == ("Ancien", 0)
    conn.close()


def test_source_id_matches_agent():
    # Même valeur que agent/tests/test_parse.py.
    from app.library import source_id

    assert source_id("n1", "films/a.mkv") == "f31d74fc-d34b-59b6-aa1f-1fd9f2ce490c"


def test_remove_node_cleans_catalogue_and_blocks_sync(client):
    a, b = Agent(client, "Agent Un"), Agent(client, "Membre")
    a.heartbeat()
    b.heartbeat()
    a.full_sync([movie("films/Sintel (2010)/Sintel (2010).mkv", "Sintel", 2010)])
    b.full_sync([
        movie("films/Sintel.2010.1080p.mkv", "Sintel", 2010, 1920, 1080),
        movie("films/Tears of Steel (2012)/Tears of Steel (2012).mp4", "Tears of Steel", 2012),
    ])
    assert client.get("/api/v1/titles").json()["total"] == 2
    assert client.get("/api/v1/admin/nodes").status_code == 401
    listed = client.get("/api/v1/admin/nodes", headers={"Authorization": "Bearer admin"}).json()
    assert {n["name"]: n["sources"] for n in listed} == {"Agent Un": 1, "Membre": 2} and all(n["id"] for n in listed)
    assert client.delete(f"/api/v1/admin/nodes/{b.node_id}").status_code == 401
    r = client.delete(f"/api/v1/admin/nodes/{b.node_id}", headers={"Authorization": "Bearer admin"})
    assert r.status_code == 200 and r.json()["removed_sources"] == 2 and r.json()["removed_titles"] == 1
    titles = client.get("/api/v1/titles").json()["items"]
    assert [t["title"] for t in titles] == ["Sintel"] and titles[0]["total_sources"] == 1
    assert [n["name"] for n in client.get("/api/v1/nodes").json()] == ["Agent Un"]
    assert [n["name"] for n in client.get("/api/v1/admin/nodes", headers={"Authorization": "Bearer admin"}).json()] == ["Agent Un"]
    b.heartbeat()  # un agent retiré mais encore allumé ne réapparaît pas
    assert b.post("/agent/v1/sync/begin", {}).status_code == 403
    assert [n["name"] for n in client.get("/api/v1/nodes").json()] == ["Agent Un"]
    assert client.delete("/api/v1/admin/nodes/inconnu", headers={"Authorization": "Bearer admin"}).status_code == 404
    # Supervision : un serveur retiré ne compte plus (ni « hors ligne », ni dans les séries par serveur).
    from app.metrics import DatabaseCollector

    fams = {f.name: f for f in DatabaseCollector().collect()}
    assert sum(s.value for s in fams["mesh_nodes"].samples) == 1
    assert [s.labels["node"] for s in fams["mesh_node_sources"].samples] == ["Agent Un"]


def test_declared_tailnet_address_is_used_only_in_tailnet_ranges(client):
    from app.db import connect

    a = Agent(client, "Membre")
    host = lambda: connect().execute("SELECT overlay_host FROM nodes WHERE id = ?", (a.node_id,)).fetchone()[0]  # noqa: E731
    assert a.post("/agent/v1/heartbeat", {"advertise_host": "100.64.0.4"}).status_code == 200
    assert host() == "100.64.0.4"
    for bad in ("192.168.0.178", "8.8.8.8", "vigie.local", "100.128.0.1"):
        assert a.post("/agent/v1/heartbeat", {"advertise_host": bad}).status_code == 200
        assert host() == "testclient", bad  # adresse observée
    assert a.post("/agent/v1/heartbeat", {"advertise_host": "fd7a:115c:a1e0::4"}).status_code == 200
    assert host() == "fd7a:115c:a1e0::4"


def test_probe_requires_node_identity(client):  # client : configuration (clé maître)
    import asyncio

    import httpx
    from app.auth import node_secret, signature
    from app.presence import probe_node

    def agent_for(real_node_id):
        def handler(request: httpx.Request) -> httpx.Response:
            ts = int(request.headers["x-mesh-ts"])
            ok = request.headers["x-mesh-signature"] == signature(
                node_secret(real_node_id), "GET", request.url.path, ts, b"")
            return httpx.Response(200, json={"node_id": real_node_id}) if ok else httpx.Response(401)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def anything(request):
        return httpx.Response(200, json={"status": "ok"})

    async def run():
        assert await probe_node(agent_for("n1"), "100.64.0.4", 8787, "n1") is True
        assert await probe_node(agent_for("n2"), "100.64.0.4", 8787, "n1") is False  # un autre agent
        other = httpx.AsyncClient(transport=httpx.MockTransport(anything))
        assert await probe_node(other, "172.22.0.1", 8787, "n1") is False  # un autre service

    asyncio.run(run())


def test_backup_snapshot_is_consistent_while_writer_holds_wal(client, tmp_path):
    """La copie (app.backup) contient les données validées, même avec un écrivain en cours en mode WAL."""
    import sqlite3

    from app.backup import snapshot

    assert client.get("/api/v1/me").status_code == 200  # crée l'utilisateur de dev
    db = str(tmp_path / "gw.db")
    writer = sqlite3.connect(db)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE users SET display_name = 'pas encore validé'")
    try:
        data = snapshot(db)
    finally:
        writer.rollback()
        writer.close()
    restored = tmp_path / "restaure.db"  # restauration réelle : le fichier remplace gateway.db
    restored.write_bytes(data)
    copy = sqlite3.connect(restored)
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    names = [r[0] for r in copy.execute("SELECT display_name FROM users")]
    assert names and "pas encore validé" not in names
    assert copy.execute("SELECT count(*) FROM sqlite_master WHERE name = 'watch_progress'").fetchone()[0] == 1


# --- Compatibilité : la gateway N accepte l'agent N-1 ---------------------------------------
# Les membres mettent à jour leur agent la nuit, après le hub : pendant cette fenêtre, et pour
# ceux qui ont coupé la mise à jour automatique, la gateway parle encore à l'agent précédent.

COMPAT = json.loads((__import__("pathlib").Path(__file__).parent / "compat" / "agent-0.6.json").read_text())


def test_gateway_accepts_previous_agent_payloads(client):
    import app.main

    assert COMPAT["agent_version"].split(".")[:2] != app.main.__version__.split(".")[:2], \
        "le contrat figé doit être celui de la version précédente : le regénérer (docs/developpement.md)"
    r = client.post("/agent/v1/enroll", json={**COMPAT["enroll"], "join_token": "join-token-dev"})
    assert r.status_code == 200, r.text
    a = Agent.__new__(Agent)
    a.c, a.node_id, a.secret = client, r.json()["node_id"], r.json()["node_secret"]

    r = a.post("/agent/v1/heartbeat", COMPAT["heartbeat"])
    assert r.status_code == 200, r.text
    assert a.full_sync([COMPAT["sync_record"]])

    listed = client.get("/api/v1/admin/nodes", headers={"Authorization": "Bearer admin"}).json()
    assert [(n["name"], n["status"], n["agent_version"]) for n in listed] == [("Agent 0.6", "online", "0.6.0")]
    titles = client.get("/api/v1/titles").json()["items"]
    assert [(t["title"], t["available"]) for t in titles] == [("Sintel", True)]


# Routes d'agent plus récentes que N-1 : la gateway ne s'en sert que pour une fonction annexe, et répond
# proprement quand l'agent ne l'a pas encore (test ci-dessous). Toute autre nouvelle route casse la règle N-1.
OPTIONAL_AGENT_ROUTES = {"/internal/v1/sources/{}/subtitles/{}": "0.7.0 : sous-titres externes"}


def test_gateway_only_calls_routes_of_previous_agent():
    import pathlib
    import re

    known = {line.split(" ", 1)[1] for line in COMPAT["agent_routes"]} | set(OPTIONAL_AGENT_ROUTES)
    used = set()
    for src in (pathlib.Path(__file__).parents[1] / "app").glob("*.py"):
        for path in re.findall(r'"(/internal/v1/[^"]*)"', src.read_text()):
            used.add(re.sub(r"\{[^}]*\}", "{}", path))
    assert used and used <= known, f"routes absentes de l'agent {COMPAT['agent_version']} : {used - known}"
