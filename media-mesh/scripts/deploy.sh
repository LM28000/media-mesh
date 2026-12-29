#!/usr/bin/env bash
# Redéploie Media Mesh sur le serveur maison depuis ce dépôt (à lancer sur ton Mac).
#
#   ./scripts/deploy.sh            # production : gateway (+ agent local s'il est activé)
#   ./scripts/deploy.sh --dev      # aussi la stack de dev (gateway + 2 agents de test)
#
# Ce que fait le script :
#   1. copie le code vers ~/media-mesh sur le serveur (sans toucher deploy/.env, les sauvegardes ni testdata) ;
#   2. reconstruit l'image et relance la gateway de production (≈ 10 s de coupure) ;
#   3. vérifie que la gateway répond, et affiche l'état des serveurs.
# Les lectures en cours sont coupées pendant le redémarrage ; le lecteur web reprend tout seul.
set -euo pipefail

SERVER="${MESH_SERVER:-louis@192.168.0.75}"
REMOTE_DIR="media-mesh"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEV=0
[[ "${1:-}" == "--dev" ]] && DEV=1

cd "$ROOT"
if [[ -n "$(git status --porcelain -- . 2>/dev/null)" ]]; then
  echo "⚠️  Modifications non commitées : elles seront déployées quand même."
fi
echo "→ Version : $(git log --oneline -1 2>/dev/null || echo inconnue)"

echo "→ Copie du code vers $SERVER:$REMOTE_DIR"
rsync -az --exclude testdata --exclude .git --exclude __pycache__ --exclude .pytest_cache \
  --exclude 'deploy/.env' --exclude 'deploy/backup' ./ "$SERVER:$REMOTE_DIR/"

echo "→ Reconstruction et redémarrage"
ssh -o BatchMode=yes "$SERVER" DEV="$DEV" 'bash -s' <<'REMOTE'
set -euo pipefail
cd ~/media-mesh
PROFILE=""
# L'agent local n'est relancé que s'il tourne déjà (il est derrière le profil agent-local).
if docker ps --format '{{.Names}}' | grep -q '^media-mesh-agent-1$'; then PROFILE="--profile agent-local"; fi
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env $PROFILE up -d --build 2>&1 | grep -E "Started|Running|Error" || true
if [[ "$DEV" == 1 ]]; then
  docker compose -f docker-compose.dev.yml up -d --build 2>&1 | grep -E "Started|Running|Error" || true
fi
for i in $(seq 1 30); do
  curl -fs -o /dev/null http://192.168.0.75:8788/healthz && break
  sleep 1
done
curl -fs -o /dev/null http://192.168.0.75:8788/healthz && echo "✅ gateway de production en ligne" || { echo "❌ la gateway ne répond pas : docker logs media-mesh-gateway-1"; exit 1; }
sleep 20  # laisse le temps aux agents d'envoyer un heartbeat et à la sonde de passer
MT=$(grep '^MESH_METRICS_TOKEN=' deploy/.env | cut -d= -f2-)
curl -s -H "Authorization: Bearer $MT" http://192.168.0.75:8788/metrics | grep -E '^mesh_(nodes|node_sources|titles)\{' || true
REMOTE
