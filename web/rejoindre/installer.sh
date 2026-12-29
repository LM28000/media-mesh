#!/usr/bin/env bash
# Media Mesh — ajoute ce serveur au réseau. Servi par la gateway : <adresse de l'application>/rejoindre/installer.sh
#
#   sudo bash rejoindre.sh mm1.<code reçu>        installation (le code vient de l'administrateur du réseau)
#        options : --films <dossier> --series <dossier>   (sinon, le script les demande)
#   sudo bash rejoindre.sh --mettre-a-jour        nouvelle version de l'agent (et de son Tailscale)
#   sudo bash rejoindre.sh --desinstaller         arrête et supprime l'agent (tes fichiers ne sont pas touchés)
#
# Ce que fait le script, et rien d'autre :
#   1. vérifie Docker ; 2. te demande où sont tes films et séries (montés en LECTURE SEULE) ;
#   3. connecte l'agent au réseau privé du groupe (Tailscale), si le code le prévoit ;
#   4. installe l'agent dans /opt/media-mesh (ou $MESH_DIR) et le démarre.
# Seule la gateway du groupe peut parler à l'agent, et chacune de ses requêtes est signée.
#
# Réseau privé, trois cas :
#   - machine sans Tailscale : Tailscale est installé sur la machine et rejoint le réseau du groupe ;
#   - machine DÉJÀ connectée à un autre réseau Tailscale : on n'y touche pas. Un Tailscale séparé tourne dans
#     un conteneur, et l'agent partage sa pile réseau (joignable seulement par le réseau privé du groupe) ;
#   - invitation « réseau local » (même réseau que la gateway) : pas de réseau privé.
set -euo pipefail

DIR="${MESH_DIR:-/opt/media-mesh}"
say()  { printf '%s\n' "$*"; }
ok()   { printf '✅ %s\n' "$*"; }
die()  { printf '❌ %s\n' "$*" >&2; exit 1; }
ask()  { local v; read -r -p "$1 : " v </dev/tty || true; printf '%s' "$v"; }
need_root() { [[ $(id -u) == 0 ]] || die "lance-le avec sudo : sudo bash $0 …"; }
env_get() { sed -n "s/^$1=//p" "$DIR/.env" 2>/dev/null | tail -1; }

[[ $(uname -s) == Linux ]] || die "ce script est prévu pour Linux (pour un NAS ou un Mac, voir le guide)"
command -v docker >/dev/null || die "Docker n'est pas installé : https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "il manque « docker compose » (paquet docker-compose-plugin)"
# Root : nécessaire pour /opt et pour le Tailscale de la machine ; pas pour une installation ailleurs en mode conteneur.
[[ $(id -u) == 0 || -w $(dirname "$DIR") ]] || need_root

CODE="" MOVIES="" SERIES="" ACTION=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mettre-a-jour) ACTION=update ;;
    --desinstaller)  ACTION=uninstall ;;
    --films)  MOVIES="${2:-}"; shift ;;
    --series) SERIES="${2:-}"; shift ;;
    mm1.*)    CODE="$1" ;;
    *) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
  esac
  shift
done

case "$ACTION" in
  update)
    cd "$DIR" 2>/dev/null || die "Media Mesh n'est pas installé ici"
    docker compose pull -q
    # En mode conteneur, l'agent partage la pile réseau du conteneur Tailscale : on recrée les deux ensemble.
    docker compose up -d --force-recreate
    ok "agent à jour$([[ $(env_get MESH_NET_MODE) == conteneur ]] && echo ", Tailscale du conteneur aussi")"; exit 0 ;;
  uninstall)
    cd "$DIR" 2>/dev/null || die "Media Mesh n'est pas installé ici"
    mode=$(env_get MESH_NET_MODE); node=$(env_get MESH_NODE_NAME)
    docker compose down -v
    cd / && rm -rf "$DIR"
    ok "agent supprimé$([[ $mode == conteneur ]] && echo " (et son conteneur Tailscale)"), tes fichiers ne sont pas touchés."
    case "$mode" in
      conteneur) say "   Préviens l'administrateur : ./mesh retirer \"$node\" (retire aussi la machine du réseau privé)." ;;
      hote)      say "   Pour quitter aussi le réseau privé : sudo tailscale logout ; l'administrateur fait ./mesh retirer \"$node\"." ;;
      *)         say "   L'administrateur peut retirer ton serveur avec ./mesh retirer \"$node\"." ;;
    esac
    exit 0 ;;
esac
[[ -n $CODE ]] || { sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

# --- Code d'invitation ---------------------------------------------------------------------------
GATEWAY="" JOIN_TOKEN="" NODE_NAME="" LOGIN_SERVER="" AUTHKEY="" IMAGE=""
decoded=$(printf '%s' "${CODE#mm1.}" | base64 -d 2>/dev/null) || die "code d'invitation illisible (copie-le en entier)"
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
[[ -n $MOVIES || -n $SERIES ]] || { MOVIES=$(ask "Dossier de tes films (Entrée si aucun)"); SERIES=$(ask "Dossier de tes séries (Entrée si aucun)"); }
[[ -n $MOVIES || -n $SERIES ]] || die "il faut au moins un dossier"
for d in "$MOVIES" "$SERIES"; do [[ -z $d || -d $d ]] || die "dossier introuvable : $d"; done
LIBS=""
[[ -n $MOVIES ]] && LIBS="films|movie|/media/films"
[[ -n $SERIES ]] && LIBS="${LIBS:+$LIBS;}series|series|/media/series"
mkdir -p "$DIR/vide"

# --- Réseau : choix du mode ------------------------------------------------------------------------
GW_HOST=$(printf '%s' "$GATEWAY" | sed -E 's#^https?://([^/:]+).*#\1#')
HOST_TS_IP=$(command -v tailscale >/dev/null && tailscale ip -4 2>/dev/null | head -1 || true)
if [[ -z $AUTHKEY ]]; then
  NET_MODE=local
elif [[ -n $HOST_TS_IP ]]; then
  NET_MODE=conteneur
  say "Cette machine est déjà sur un réseau Tailscale ($HOST_TS_IP) : on n'y touche pas, l'agent aura son propre Tailscale, dans un conteneur."
else
  NET_MODE=hote
fi
TS_USERSPACE=false
if [[ $NET_MODE == conteneur ]] && { [[ ${MESH_TS_USERSPACE:-} == 1 ]] || [[ ! -c /dev/net/tun ]]; }; then TS_USERSPACE=true; fi
TS_PROXY="http://127.0.0.1:1055"  # mode espace utilisateur : le trafic sortant passe par ce proxy de tailscaled

BIND_IP="" ADVERTISE=""
case "$NET_MODE" in
  hote)
    need_root
    if ! command -v tailscale >/dev/null; then
      say "Le réseau privé du groupe passe par Tailscale, qui n'est pas installé."
      [[ $(ask "L'installer maintenant depuis tailscale.com ? [O/n]") =~ ^[nN] ]] && die "installe Tailscale puis relance le script"
      curl -fsSL https://tailscale.com/install.sh | sh
    fi
    say "→ Connexion au réseau privé du groupe"
    tailscale up --login-server "$LOGIN_SERVER" --authkey "$AUTHKEY" --hostname "media-mesh-$(hostname -s)" >/dev/null
    BIND_IP=$(tailscale ip -4 | head -1)
    ADVERTISE=$BIND_IP
    curl -fsS --max-time 10 -o /dev/null "$GATEWAY/healthz" || die "la gateway ($GATEWAY) ne répond pas depuis ce serveur"
    ;;
  local)
    BIND_IP=$(ip -4 route get "$GW_HOST" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
    [[ -n $BIND_IP ]] || die "impossible de trouver l'adresse de ce serveur vers $GW_HOST"
    curl -fsS --max-time 10 -o /dev/null "$GATEWAY/healthz" || die "la gateway ($GATEWAY) ne répond pas depuis ce serveur"
    ;;
esac

# --- Fichiers d'installation -----------------------------------------------------------------------
umask 077
cat > "$DIR/.env" <<EOF
MESH_NET_MODE=$NET_MODE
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
if [[ $NET_MODE == conteneur ]]; then
  cat >> "$DIR/.env" <<EOF
TS_AUTHKEY=$AUTHKEY
TS_LOGIN_SERVER=$LOGIN_SERVER
TS_HOSTNAME=media-mesh-$(hostname -s)
TS_USERSPACE=$TS_USERSPACE
MESH_HTTP_PROXY=$([[ $TS_USERSPACE == true ]] && echo "$TS_PROXY")
EOF
fi
umask 022

# Service agent commun aux trois modes ; le mode conteneur remplace le port publié par la pile du conteneur Tailscale.
AGENT_COMMON='    image: ${MESH_IMAGE}
    restart: unless-stopped
    environment:
      MESH_GATEWAY_URLS: ${MESH_GATEWAY_URLS}
      MESH_JOIN_TOKEN: ${MESH_JOIN_TOKEN}
      MESH_NODE_NAME: ${MESH_NODE_NAME}
      MESH_LIBRARIES: ${MESH_LIBRARIES}
      MESH_ADVERTISE_HOST: ${MESH_ADVERTISE_HOST:-}
      MESH_MAX_TRANSCODE_SLOTS: ${MESH_MAX_TRANSCODE_SLOTS:-1}
      HTTP_PROXY: ${MESH_HTTP_PROXY:-}
    volumes:
      - ${MESH_MOVIES_DIR}:/media/films:ro
      - ${MESH_SERIES_DIR}:/media/series:ro
      - agent-state:/state
    tmpfs:
      - /tmp/mesh-hls:size=4g,uid=10001
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }'
{
  echo "# Media Mesh — agent d'un serveur membre (créé par installer.sh, mode réseau : $NET_MODE ; réglages dans .env)."
  echo "name: media-mesh-agent"
  echo "services:"
  if [[ $NET_MODE == conteneur ]]; then
    cat <<'EOF'
  # Tailscale séparé de celui de la machine : il rejoint le réseau privé du groupe, l'agent partage sa pile réseau.
  tailscale:
    image: tailscale/tailscale:stable
    restart: unless-stopped
    hostname: ${TS_HOSTNAME}
    environment:
      TS_AUTHKEY: ${TS_AUTHKEY}
      TS_AUTH_ONCE: "true"
      TS_EXTRA_ARGS: --login-server=${TS_LOGIN_SERVER}
      TS_HOSTNAME: ${TS_HOSTNAME}
      TS_STATE_DIR: /var/lib/tailscale
      TS_USERSPACE: ${TS_USERSPACE}
      TS_OUTBOUND_HTTP_PROXY_LISTEN: 127.0.0.1:1055
    volumes:
      - tailscale-state:/var/lib/tailscale
EOF
    if [[ $TS_USERSPACE == false ]]; then
      cat <<'EOF'
    devices:
      - /dev/net/tun:/dev/net/tun
    cap_add: [NET_ADMIN, NET_RAW]
EOF
    fi
    echo "  agent:"
    echo "    network_mode: service:tailscale   # aucun port sur la machine : joignable seulement par le réseau privé"
    echo "    depends_on: [tailscale]"
    printf '%s\n' "$AGENT_COMMON"
    printf 'volumes:\n  agent-state:\n  tailscale-state:\n'
  else
    echo "  agent:"
    printf '%s\n' "$AGENT_COMMON"
    printf '    ports:\n      - "${MESH_BIND_IP}:8787:8787"\n'
    printf 'volumes:\n  agent-state:\n'
  fi
} > "$DIR/compose.yml"

cd "$DIR"
say "→ Téléchargement des images"
docker compose pull -q

if [[ $NET_MODE == conteneur ]]; then
  say "→ Connexion du Tailscale de l'agent au réseau privé du groupe"
  docker compose up -d tailscale
  for _ in $(seq 1 45); do
    BIND_IP=$(docker compose exec -T tailscale tailscale ip -4 2>/dev/null | head -1 | tr -d '\r' || true)
    [[ -n $BIND_IP ]] && break
    sleep 2
  done
  [[ -n $BIND_IP ]] || die "le Tailscale du conteneur ne s'est pas connecté : docker compose -f $DIR/compose.yml logs tailscale"
  proxy_env=(); [[ $TS_USERSPACE == true ]] && proxy_env=(-e "http_proxy=$TS_PROXY")
  reached=0
  for _ in $(seq 1 10); do
    docker compose exec -T "${proxy_env[@]}" tailscale wget -q -T 5 -O /dev/null "$GATEWAY/healthz" 2>/dev/null && { reached=1; break; }
    sleep 3
  done
  [[ $reached == 1 ]] || die "la gateway ($GATEWAY) ne répond pas depuis le conteneur Tailscale"
  ADVERTISE=$BIND_IP
  sed -i "s/^MESH_BIND_IP=.*/MESH_BIND_IP=$BIND_IP/; s/^MESH_ADVERTISE_HOST=.*/MESH_ADVERTISE_HOST=$ADVERTISE/" .env
fi
ok "gateway joignable ; l'agent écoutera sur $BIND_IP:8787"

say "→ Démarrage de l'agent"
docker compose up -d agent
for _ in $(seq 1 30); do
  docker compose logs agent 2>&1 | grep -q "agent enrôlé" && break
  docker compose logs agent 2>&1 | grep -q "enrôlement refusé" && die "la gateway a refusé l'invitation (code déjà utilisé ou expiré ?) : demande-en un nouveau"
  sleep 2
done
docker compose logs agent 2>&1 | grep -q "agent enrôlé" || die "l'agent ne s'est pas enregistré : docker compose -f $DIR/compose.yml logs agent"
say
ok "« $NODE_NAME » fait partie du réseau. Tes films apparaîtront dans le catalogue au fil de l'analyse."
say "   Mise à jour : sudo bash $0 --mettre-a-jour    Désinstallation : sudo bash $0 --desinstaller"
