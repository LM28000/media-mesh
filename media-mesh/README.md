# Media Mesh

Catalogue unique, sans doublons, de films et séries répartis sur plusieurs serveurs personnels.
Spécification : [`../SPEC-media-mesh-v1.1.md`](../SPEC-media-mesh-v1.1.md).

## Environnement de dev (1 gateway + 2 agents)

```bash
./testdata/generate.sh                                  # vidéos de test synthétiques (ffmpeg requis)
docker compose -f docker-compose.dev.yml up -d --build
./scripts/check-jalon1.sh                               # critères du Jalon 1
curl -s 127.0.0.1:18788/api/v1/titles | python3 -m json.tool
```

Avec `TMDB_API_KEY` dans l'environnement, la gateway récupère affiches, résumés et titres d'épisodes,
et fusionne les œuvres reconnues sous des noms différents.

## Tests

```bash
cd gateway && uv run --python 3.12 --no-project --with 'fastapi>=0.115,<1' --with httpx --with pytest python -m pytest -q
cd agent   && uv run --python 3.12 --no-project --with 'fastapi>=0.115,<1' --with httpx --with pytest python -m pytest -q
```

## API (Jalon 1)

| Endpoint | Rôle |
|---|---|
| `GET /api/v1/titles?q=&kind=movie\|series&available=true` | Catalogue paginé |
| `GET /api/v1/titles/{id}` | Fiche : sources (films) ou saisons/épisodes (séries) |
| `GET /api/v1/nodes` | État des serveurs |
| `POST /api/v1/admin/join-tokens` | Jeton d'enrôlement d'un nouveau serveur (Bearer admin) |
| `POST /agent/v1/{enroll,heartbeat,sync/begin,sync/batch,sync/commit}` | Agents (signature HMAC) |

## Ajouter un serveur membre

1. `curl -X POST -H "Authorization: Bearer $MESH_ADMIN_TOKEN" -H 'content-type: application/json' -d '{"label":"Paul"}' https://…/api/v1/admin/join-tokens`
2. Le membre lance l'image `agent` avec `MESH_JOIN_TOKEN`, `MESH_GATEWAY_URLS`, `MESH_NODE_NAME`, `MESH_LIBRARIES`
   (format `label|movie|series|auto|/chemin;…`) et ses bibliothèques montées en lecture seule.
