#!/usr/bin/env bash
# Pour le développeur : envoie ce dépôt sur le serveur hôte et le redémarre (à lancer depuis ton poste).
#
#   ./scripts/deploy.sh            # production : ./mesh demarrer sur le serveur
#   ./scripts/deploy.sh --dev      # aussi la stack de dev (gateway + 2 agents de test)
#
# Le .env, les sauvegardes et les vidéos de test du serveur ne sont jamais touchés.
# Les lectures en cours sont coupées ~10 s pendant le redémarrage ; le lecteur reprend tout seul.
set -euo pipefail

SERVER="${MESH_SERVER:-louis@192.168.0.75}"
REMOTE_DIR="media-mesh"
DEV=0; [[ "${1:-}" == "--dev" ]] && DEV=1

cd "$(dirname "$0")/.."
[[ -n "$(git status --porcelain 2>/dev/null)" ]] && echo "⚠️  Modifications non commitées : elles seront déployées quand même."
echo "→ Version : $(git log --oneline -1 2>/dev/null || echo inconnue)"

echo "→ Copie vers $SERVER:$REMOTE_DIR"
rsync -az --delete \
  --exclude .git --exclude .github --exclude __pycache__ --exclude .pytest_cache \
  --exclude /.env --exclude '/.env.*' --exclude /deploy/.env --exclude '/deploy/.env.*' --exclude /deploy/backup \
  --exclude '/testdata/agent-*' \
  --exclude '*.sqlite.gz' \
  ./ "$SERVER:$REMOTE_DIR/"

ssh -o BatchMode=yes "$SERVER" DEV="$DEV" 'bash -s' <<'REMOTE'
set -euo pipefail
cd ~/media-mesh
./mesh demarrer
if [[ "$DEV" == 1 ]]; then
  docker compose -f compose.dev.yml up -d --build 2>&1 | grep -E "Started|Running|Error" || true
fi
REMOTE
