"""API pour les apps : images relayées (cache), catalogue avec ETag."""

import httpx

from tests.test_gateway import Agent, client, movie  # noqa: F401 - fixture

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 1000


def test_images_are_relayed_and_cached(client, monkeypatch):
    from app import images

    calls = []

    def tmdb(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/absent.jpg"):
            return httpx.Response(404)
        return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})

    images.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(tmdb)))
    try:
        r = client.get("/img/w342/abcdef123.jpg")
        assert r.status_code == 200 and r.content == JPEG and "immutable" in r.headers["cache-control"]
        assert client.get("/img/w342/abcdef123.jpg").content == JPEG
        assert calls == ["/t/p/w342/abcdef123.jpg"]  # deuxième fois : depuis le disque
        assert client.get("/img/w342/absent.jpg").status_code == 404
        for bad in ["/img/w9999/abcdef123.jpg", "/img/w342/..%2Fgw.db", "/img/w342/abc.exe", "/img/original/abcdef123.jpg"]:
            assert client.get(bad).status_code == 404, bad
        assert len(calls) == 2
    finally:
        images.set_http_client(None)


def test_catalogue_etag_gives_304_until_something_changes(client):
    a = Agent(client, "A")
    a.heartbeat()
    a.full_sync([movie("f/a.mkv", "Sintel", 2010)])
    r = client.get("/api/v1/titles", params={"page_size": 1000})
    tag = r.headers["etag"]
    assert r.status_code == 200 and r.json()["items"][0]["poster_url"] is None
    assert client.get("/api/v1/titles", params={"page_size": 1000}, headers={"if-none-match": tag}).status_code == 304
    detail = client.get(f"/api/v1/titles/{r.json()['items'][0]['id']}")
    assert client.get(detail.url, headers={"if-none-match": detail.headers["etag"]}).status_code == 304
    a.full_sync([movie("f/a.mkv", "Sintel", 2010), movie("f/b.mkv", "Spring", 2019)])
    r2 = client.get("/api/v1/titles", params={"page_size": 1000}, headers={"if-none-match": tag})
    assert r2.status_code == 200 and r2.json()["total"] == 2


def test_poster_and_backdrop_urls_point_to_the_gateway(client):
    from app.db import connect

    a = Agent(client, "A")
    a.heartbeat()
    a.full_sync([movie("f/a.mkv", "Sintel", 2010)])
    conn = connect()
    conn.execute("UPDATE titles SET poster_path = '/p0ster1.jpg', backdrop_path = '/b4ckdrop.jpg'")
    conn.close()
    t = client.get("/api/v1/titles").json()["items"][0]
    assert t["poster_url"] == "/img/w342/p0ster1.jpg" and t["backdrop_url"] == "/img/w1280/b4ckdrop.jpg"
    assert client.get(f"/api/v1/titles/{t['id']}").json()["backdrop_url"] == "/img/w1280/b4ckdrop.jpg"


def test_offline_progress_most_recent_wins(client):
    import time

    a = Agent(client, "A")
    a.heartbeat()
    a.full_sync([movie("f/a.mkv", "Sintel", 2010), movie("f/b.mkv", "Spring", 2019)])
    titles = client.get("/api/v1/titles").json()["items"]
    ids = {t["title"]: client.get(f"/api/v1/titles/{t['id']}").json()["item_id"] for t in titles}
    t0 = int(time.time())
    r = client.post("/api/v1/me/progress", json={"entries": [
        {"item_id": ids["Sintel"], "position_sec": 120, "at": t0 - 100},
        {"item_id": ids["Spring"], "position_sec": 0, "completed": True, "at": t0 - 50},
        {"item_id": "inconnu", "position_sec": 5, "at": t0},
    ]}).json()
    assert r == {"applied": 2, "ignored": 1}
    # Une position plus ancienne (autre appareil resté hors ligne) n'écrase pas la plus récente.
    assert client.post("/api/v1/me/progress", json={"entries": [{"item_id": ids["Sintel"], "position_sec": 30, "at": t0 - 500}]}).json() == {"applied": 0, "ignored": 1}
    # Horodatage dans le futur : ramené à maintenant, appliqué.
    assert client.post("/api/v1/me/progress", json={"entries": [{"item_id": ids["Sintel"], "position_sec": 300, "at": t0 + 10_000}]}).json()["applied"] == 1
    got = {p["item_id"]: p for p in client.get("/api/v1/me/progress").json()}
    assert got[ids["Sintel"]]["position_sec"] == 300 and got[ids["Sintel"]]["updated_at"] <= int(time.time())
    assert got[ids["Spring"]]["completed"] is True
    assert client.get("/api/v1/me/progress", params={"since": int(time.time())}).json() == []
    assert [c["title"] for c in client.get("/api/v1/me/continue").json()] == ["Sintel"]


def test_published_openapi_matches_the_code():
    """docs/api/openapi.json est le contrat lu par les apps : à régénérer (scripts/openapi.sh) à chaque changement d'API."""
    import json
    import pathlib

    from app.main import app

    published = json.loads((pathlib.Path(__file__).parents[2] / "docs" / "api" / "openapi.json").read_text())
    assert published == json.loads(json.dumps(app.openapi())), "API modifiée : lancer scripts/openapi.sh et commiter le résultat"


def test_healthz_announces_api_and_minimum_app_version(client):
    h = client.get("/healthz").json()
    assert h["api_version"] == 1 and h["min_app_version"] == "0.1.0"
