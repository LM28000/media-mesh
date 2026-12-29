# Media Mesh

Catalogue unique, sans doublons, de films et séries répartis sur plusieurs serveurs personnels.
Spécification : [`../SPEC-media-mesh-v1.1.md`](../SPEC-media-mesh-v1.1.md).

## Environnement de dev (1 gateway + 2 agents)

```bash
./testdata/generate.sh                                  # vidéos de test synthétiques (ffmpeg requis)
docker compose -f docker-compose.dev.yml up -d --build
./scripts/check-jalon1.sh                               # critères du Jalon 1
./scripts/check-jalon2.py                               # pannes : agent, gateway, perte de la base
./scripts/check-jalon3.py                               # lecture directe, Range, reprise, SHA-256
./scripts/check-jalon4.py                               # remux / transcodage HLS, emplacements, arrêt de ffmpeg
./scripts/check-jalon5.py                               # connexion obligatoire, CSRF, métriques, budget de débit
curl -s 127.0.0.1:18788/api/v1/titles | python3 -m json.tool
```

Avec `TMDB_API_KEY` dans l'environnement, la gateway récupère affiches, résumés et titres d'épisodes,
et fusionne les œuvres reconnues sous des noms différents.

Interface web : http://127.0.0.1:18788 (en dev, connecté d'office avec le compte `MESH_DEV_USER`).

## Production

Redéployer après une modification (depuis ce dépôt, sur le Mac) :

```bash
./scripts/deploy.sh          # production
./scripts/deploy.sh --dev    # production + stack de dev
```


`deploy/docker-compose.prod.yml` (gateway + agent local) et la marche à suivre pas à pas,
Authentik → Cloudflare → box → reverse proxy → Grafana : [`deploy/EXPOSITION.md`](deploy/EXPOSITION.md).
Serveur d'un membre : `deploy/docker-compose.member.yml`.

## Tests

```bash
cd gateway && uv run --python 3.12 --no-project --with 'fastapi>=0.115,<1' --with httpx --with pytest --with 'pyjwt[crypto]' --with prometheus-client python -m pytest -q
cd agent   && uv run --python 3.12 --no-project --with 'fastapi>=0.115,<1' --with httpx --with pytest python -m pytest -q
```

## API

| Endpoint | Rôle |
|---|---|
| `GET /api/v1/titles?q=&kind=movie\|series&available=true` | Catalogue paginé |
| `GET /api/v1/titles/{id}` | Fiche : sources (films) ou saisons/épisodes (séries) |
| `GET /api/v1/nodes` | État des serveurs |
| `POST /api/v1/items/{id}/play` | Choix de la source et du mode ; renvoie `direct_url` / `download_url` signées |
| `POST /api/v1/sessions/{id}/ping` · `DELETE /api/v1/sessions/{id}` | Position de lecture et renouvellement du jeton · fin de session |
| `GET /api/v1/sources/{id}/integrity` | SHA-256 du fichier (calculé à la demande par l'agent) |
| `GET\|HEAD /s/{jeton}/file[?dl=1]` | Flux relayé vers l'agent, `Range` transmis tel quel |
| `GET /s/{jeton}/hls/index.m3u8` (+ segments) | Remux / transcodage HLS (renvoyé par `/play` en `hls_url`) |
| `GET /auth/login` · `GET /auth/callback` · `POST /auth/logout` | Connexion Authentik (OIDC) |
| `GET /api/v1/me` · `GET /api/v1/me/continue` | Compte connecté · reprise de lecture |
| `GET /metrics` | Prometheus (Bearer `MESH_METRICS_TOKEN`) |
| `DELETE /api/v1/admin/nodes/{id}` | Retire un serveur (Bearer admin) : ses fichiers quittent le catalogue, il ne peut plus se synchroniser |
| `POST /api/v1/admin/join-tokens` | Jeton d'enrôlement d'un nouveau serveur (Bearer admin) |
| `POST /agent/v1/{enroll,heartbeat,sync/begin,sync/batch,sync/commit}` | Agents (signature HMAC) |

## Ajouter un serveur membre

1. `curl -X POST -H "Authorization: Bearer $MESH_ADMIN_TOKEN" -H 'content-type: application/json' -d '{"label":"Paul"}' https://…/api/v1/admin/join-tokens`
2. Le membre lance l'image `agent` avec `MESH_JOIN_TOKEN`, `MESH_GATEWAY_URLS`, `MESH_NODE_NAME`, `MESH_LIBRARIES`
   (format `label|movie|series|auto|/chemin;…`) et ses bibliothèques montées en lecture seule.
