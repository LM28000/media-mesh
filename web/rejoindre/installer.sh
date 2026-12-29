#!/usr/bin/env bash
# Media Mesh — ajoute ce serveur au réseau. Servi par la gateway : <adresse de l'application>/rejoindre/installer.sh
#
#   sudo bash rejoindre.sh mm1.<code reçu>        installation (le code vient de l'administrateur du réseau)
#   sudo bash rejoindre.sh --mettre-a-jour        nouvelle version de l'agent
#   sudo bash rejoindre.sh --desinstaller         arrête et supprime l'agent (tes fichiers ne sont pas touchés)
#
# Ce que fait le script, et rien d'autre :
#   1. vérifie Docker ; 2. te demande où sont tes films et séries (montés en LECTURE SEULE) ;
#   3. connecte la machine au réseau privé du groupe (Tailscale), si le code le prévoit ;
#   4. installe l'agent dans /opt/media-mesh et le démarre.
# Seule la gateway du groupe peut parler à l'agent, et chacune de ses requêtes est signée.
set -euo pipefail

DIR=/opt/media-mesh
say()  { printf '%s\n' "$*"; }
ok()   { printf '✅ %s\n' "$*"; }
die()  { printf '❌ %s\n' "$*" >&2; exit 1; }
ask()  { local v; read -r -p "$1 : " v </dev/tty || true; printf '%s' "$v"; }

[[ $(uname -s) == Linux ]] || die "ce script est prévu pour Linux (pour un NAS ou un Mac, voir le guide)"
[[ $(id -u) == 0 ]] || die "lance-le avec sudo : sudo bash $0 …"
command -v docker >/dev/null || die "Docker n'est pas installé : https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "il manque « docker compose » (paquet docker-compose-plugin)"

case "${1:-}" in
  --mettre-a-jour)
    cd "$DIR" 2>/dev/null || die "Media Mesh n'est pas installé ici"
    docker compose pull -q && docker compose up -d
    ok "agent à jour"; exit 0 ;;
  --desinstaller)
    cd "$DIR" 2>/dev/null || die "Media Mesh n'est pas installé ici"
    docker compose down -v
    rm -rf "$DIR"
    ok "agent supprimé. Pour quitter aussi le réseau privé : sudo tailscale logout"
    exit 0 ;;
  mm1.*) ;;
  *) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac

# --- Code d'invitation ---------------------------------------------------------------------------
GATEWAY="" JOIN_TOKEN="" NODE_NAME="" LOGIN_SERVER="" AUTHKEY="" IMAGE=""
decoded=$(printf '%s' "${1#mm1.}" | base64 -d 2>/dev/null) || die "code d'invitation illisible (copie-le en entier)"
while IFS='=' read -r k v; do
  case "$k" in
    GATEWAY) GATEWAY=$v ;; JOIN_TOKEN) JOIN_TOKEN=$v ;; NODE_NAME) NODE_NAME=$v ;;
    LOGIN_SERVER) LOGIN_SERVER=$v ;; AUTHKEY) AUTHKEY=$v ;; IMAGE) IMAGE=$v ;;
  esac
done <<< "$decoded"
[[ -n $GATEWAY && -n $JOIN_TOKEN && -n $IMAGE ]] || die "code d'invitation incomplet"
[[ -f $DIR/.env ]] && die "déjà installé dans $DIR (mise à jour : --mettre-a-jour ; tout recommencer : --desinstaller)"

say "Media Mesh — ajout du serveur « $NODE_NAME » au réseau"
say
say "Rappel de la charte : tu restes responsable de ce que tu partages. N'indique que des dossiers"
say "dont tu as le droit de partager le contenu avec les membres du groupe."
say

# --- Dossiers --------------------------------------------------------------------------------------
MOVIES=$(ask "Dossier de tes films (Entrée si aucun)")
SERIES=$(ask "Dossier de tes séries (Entrée si aucun)")
[[ -n $MOVIES || -n $SERIES ]] || die "il faut au moins un dossier"
for d in "$MOVIES" "$SERIES"; do [[ -z $d || -d $d ]] || die "dossier introuvable : $d"; done
LIBS=""
[[ -n $MOVIES ]] && LIBS="films|movie|/media/films"
[[ -n $SERIES ]] && LIBS="${LIBS:+$LIBS;}series|series|/media/series"
mkdir -p "$DIR/vide"

# --- Réseau ----------------------------------------------------------------------------------------
GW_HOST=$(printf '%s' "$GATEWAY" | sed -E 's#^https?://([^/:]+).*#\1#')
ADVERTISE=""
if [[ -n $AUTHKEY ]]; then
  if ! command -v tailscale >/dev/null; then
    say "Le réseau privé du groupe passe par Tailscale, qui n'est pas installé."
    [[ $(ask "L'installer maintenant depuis tailscale.com ? [O/n]") =~ ^[nN] ]] && die "installe Tailscale puis relance le script"
    curl -fsSL https://tailscale.com/install.sh | sh
  fi
  current=$(tailscale ip -4 2>/dev/null | head -1 || true)
  if [[ -n $current ]]; then
    die "cette machine est déjà connectée à un réseau Tailscale ($current). Le script ne la déplace pas :
   demande à l'administrateur une invitation « --local » si vous êtes sur le même réseau local,
   ou consulte le guide, section « Déjà sur Tailscale »."
  fi
  say "→ Connexion au réseau privé du groupe"
  tailscale up --login-server "$LOGIN_SERVER" --authkey "$AUTHKEY" --hostname "media-mesh-$(hostname -s)" >/dev/null
  BIND_IP=$(tailscale ip -4 | head -1)
  ADVERTISE=$BIND_IP
else
  BIND_IP=$(ip -4 route get "$GW_HOST" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
  [[ -n $BIND_IP ]] || die "impossible de trouver l'adresse de ce serveur vers $GW_HOST"
fi
curl -fsS --max-time 10 -o /dev/null "$GATEWAY/healthz" || die "la gateway ($GATEWAY) ne répond pas depuis ce serveur"
ok "gateway joignable ; l'agent écoutera sur $BIND_IP:8787"

# --- Installation ----------------------------------------------------------------------------------
umask 077
cat > "$DIR/.env" <<EOF
MESH_IMAGE=$IMAGE
MESH_GATEWAY_URLS=$GATEWAY
MESH_JOIN_TOKEN=$JOIN_TOKEN
MESH_NODE_NAME=$NODE_NAME
MESH_BIND_IP=$BIND_IP
MESH_ADVERTISE_HOST=$ADVERTISE
MESH_LIBRARIES=$LIBS
MESH_MOVIES_DIR=${MOVIES:-$DIR/vide}
MESH_SERIES_DIR=${SERIES:-$DIR/vide}
EOF
umask 022
cat > "$DIR/compose.yml" <<'EOF'
# Media Mesh — agent d'un serveur membre (créé par installer.sh ; réglages dans .env).
name: media-mesh-agent
services:
  agent:
    image: ${MESH_IMAGE}
    restart: unless-stopped
    environment:
      MESH_GATEWAY_URLS: ${MESH_GATEWAY_URLS}
      MESH_JOIN_TOKEN: ${MESH_JOIN_TOKEN}
      MESH_NODE_NAME: ${MESH_NODE_NAME}
      MESH_LIBRARIES: ${MESH_LIBRARIES}
      MESH_ADVERTISE_HOST: ${MESH_ADVERTISE_HOST:-}
      MESH_MAX_TRANSCODE_SLOTS: ${MESH_MAX_TRANSCODE_SLOTS:-1}
    volumes:
      - ${MESH_MOVIES_DIR}:/media/films:ro
      - ${MESH_SERIES_DIR}:/media/series:ro
      - agent-state:/state
    ports:
      - "${MESH_BIND_IP}:8787:8787"
    tmpfs:
      - /tmp/mesh-hls:size=4g,uid=10001
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
volumes:
  agent-state:
EOF
cd "$DIR"
say "→ Téléchargement et démarrage de l'agent"
docker compose pull -q
docker compose up -d
for _ in $(seq 1 30); do
  docker compose logs agent 2>&1 | grep -q "agent enrôlé" && break
  docker compose logs agent 2>&1 | grep -q "enrôlement refusé" && die "la gateway a refusé l'invitation (code déjà utilisé ou expiré ?) : demande-en un nouveau"
  sleep 2
done
docker compose logs agent 2>&1 | grep -q "agent enrôlé" || die "l'agent ne s'est pas enregistré : docker compose -f $DIR/compose.yml logs agent"
say
ok "« $NODE_NAME » fait partie du réseau. Tes films apparaîtront dans le catalogue au fil de l'analyse."
say "   Mise à jour : sudo bash $0 --mettre-a-jour    Désinstallation : sudo bash $0 --desinstaller"
