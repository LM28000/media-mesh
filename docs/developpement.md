# Développer Media Mesh

## Organisation du dépôt

```
mesh                  commande d'administration du serveur hôte (bash)
compose.yml           production : gateway + agent local (profil agent-local)
compose.dev.yml       développement : gateway + 2 agents sur des vidéos de test
gateway/              API, catalogue, comptes, relais des flux (FastAPI, SQLite en WAL)
agent/                inventaire et lecture des fichiers d'un serveur, HLS avec ffmpeg
web/                  interface web (JS sans framework), page hors ligne, kit membre (web/rejoindre/)
deploy/               politique Headscale, supervision (Prometheus, Grafana)
docs/                 guides et spécification
scripts/deploy.sh     envoie le dépôt sur le serveur hôte et lance ./mesh demarrer
scripts/e2e/          tests de bout en bout sur la stack de dev (un par jalon)
testdata/generate.sh  vidéos de test synthétiques (mire + bip, noms d'œuvres libres)
.github/workflows/    tests puis publication des images sur ghcr.io (amd64 + arm64)
```

Spécification et feuille de route : [`specification.md`](specification.md).

## Stack de dev

```bash
./testdata/generate.sh                         # ffmpeg requis
docker compose -f compose.dev.yml up -d --build
open http://127.0.0.1:18788                    # connecté d'office avec le compte MESH_DEV_USER
./scripts/e2e/jalon1.sh                        # catalogue films + séries, dédoublonnage
./scripts/e2e/jalon2.py                        # pannes : agent, gateway, perte de la base
./scripts/e2e/jalon3.py                        # lecture directe, Range, reprise, SHA-256
./scripts/e2e/jalon4.py                        # remux / transcodage HLS, emplacements
./scripts/e2e/jalon5.py                        # connexion, CSRF, métriques, budget de débit
```

Avec `TMDB_API_KEY` dans l'environnement : affiches, résumés et fusion des œuvres aux noms différents.

## Tests unitaires

```bash
cd gateway && uv run --python 3.12 --no-project --with 'fastapi>=0.115,<1' --with httpx --with pytest --with 'pyjwt[crypto]' --with prometheus-client python -m pytest -q
cd agent   && uv run --python 3.12 --no-project --with 'fastapi>=0.115,<1' --with httpx --with pytest python -m pytest -q
```

## Publier une version

Chaque push sur `main` qui touche `agent/`, `gateway/` ou `web/` publie `ghcr.io/<compte>/media-mesh-agent:latest`
et `…-gateway:latest` (après les tests). Une version figée : `git tag v1.2.0 && git push --tags` → étiquette `1.2.0`.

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
| `GET /api/v1/admin/nodes` | Serveurs avec identifiant et adresse (Bearer admin ; `./mesh etat`) |
| `DELETE /api/v1/admin/nodes/{id}` | Retire un serveur (Bearer admin) : ses fichiers quittent le catalogue, il ne peut plus se synchroniser |
| `POST /api/v1/admin/join-tokens` | Jeton d'enrôlement d'un nouveau serveur (Bearer admin) |
| `POST /agent/v1/{enroll,heartbeat,sync/begin,sync/batch,sync/commit}` | Agents (signature HMAC) |
