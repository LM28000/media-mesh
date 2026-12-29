#!/usr/bin/env bash
# Media Mesh — ajoute ce serveur au réseau. Servi par la gateway : <adresse de l'application>/rejoindre/installer.sh
#
#   sudo bash rejoindre.sh mm1.<code reçu>        installation (le code vient de l'administrateur du réseau)
#        options : --films <dossier> --series <dossier>   (sinon, le script les demande)
#                  --sans-maj-auto                         pas de mise à jour automatique de l'agent
#   sudo bash rejoindre.sh --mettre-a-jour        nouvelle version de l'agent (et de son Tailscale) tout de suite
#        options : --sans-maj-auto / --maj-auto   coupe / remet la mise à jour automatique
#   sudo bash rejoindre.sh --desinstaller         arrête et supprime l'agent (tes fichiers ne sont pas touchés)
#
# Mise à jour automatique (par défaut) : une minuterie systemd lance chaque nuit, à une heure tirée au hasard
# entre 2 h et 6 h, « $MESH_DIR/rejoindre.sh --mettre-a-jour --auto ». Elle télécharge la dernière version
# stable de l'agent ; si l'agent mis à jour ne se reconnecte pas à la gateway en 3 minutes, elle remet
# l'image précédente et n'essaie plus cette version-là. Journal : $MESH_DIR/maj.log.
#
# Ce que fait le script, et rien d'autre :
#   1. vérifie Docker ; 2. te demande où sont tes films et séries (montés en LECTURE SEULE) ;
#   3. connecte l'agent au réseau privé du groupe (Tailscale), si le code le prévoit ;
#   4. installe l'agent dans /opt/media-mesh (ou $MESH_DIR) et le démarre ;
#   5. installe la minuterie de mise à jour automatique (sauf --sans-maj-auto).
# Seule la gateway du groupe peut parler à l'agent, et chacune de ses requêtes est signée.
#
# Réseau privé : l'agent a TOUJOURS son propre Tailscale, dans un conteneur, et partage sa pile réseau. Le système
# de ta machine n'est pas touché (rien à installer, pas de « tailscale up ») : tu restes libre d'y mettre ton propre
# Tailscale, aujourd'hui ou plus tard, sur le réseau de ton choix. Seul ce conteneur rejoint le réseau du groupe,
# et l'agent n'ouvre aucun port sur ta machine. Invitation « réseau local » (même réseau que la gateway) : pas de
# réseau privé, l'agent écoute sur l'IP locale de la machine.
set -euo pipefail

DIR="${MESH_DIR:-/opt/media-mesh}"
SELF=$(readlink -f "$0" 2>/dev/null || true)   # chemin absolu du script (le script change de dossier ensuite)
say()  { printf '%s\n' "$*"; }
ok()   { printf '✅ %s\n' "$*"; }
die()  { printf '❌ %s\n' "$*" >&2; exit 1; }
ask()  { local v; read -r -p "$1 : " v </dev/tty || true; printf '%s' "$v"; }
need_root() { [[ $(id -u) == 0 ]] || die "lance-le avec sudo : sudo bash $0 …"; }
env_get() { sed -n "s/^$1=//p" "$DIR/.env" 2>/dev/null | tail -1; }
env_set() { if grep -q "^$1=" "$DIR/.env"; then sed -i "s|^$1=.*|$1=$2|" "$DIR/.env"; else echo "$1=$2" >> "$DIR/.env"; fi; }
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 1; }

[[ $(uname -s) == Linux ]] || die "ce script est prévu pour Linux (pour un NAS ou un Mac, voir le guide)"
command -v docker >/dev/null || die "Docker n'est pas installé : https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "il manque « docker compose » (paquet docker-compose-plugin)"
# Root : nécessaire pour /opt et pour la minuterie systemd ; pas pour une installation dans un dossier à toi.
[[ $(id -u) == 0 || -w $(dirname "$DIR") ]] || need_root

CODE="" MOVIES="" SERIES="" ACTION="" AUTO=0 MAJ_AUTO=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mettre-a-jour) ACTION=update ;;
    --desinstaller)  ACTION=uninstall ;;
    --auto)          AUTO=1 ;;             # lancé par la minuterie
    --sans-maj-auto) MAJ_AUTO=non ;;
    --maj-auto)      MAJ_AUTO=oui ;;
    --films)  MOVIES="${2:-}"; shift ;;
    --series) SERIES="${2:-}"; shift ;;
    mm1.*)    CODE="$1" ;;
    *) usage ;;
  esac
  shift
done

# --- Mise à jour automatique : minuterie systemd ---------------------------------------------------
UNIT=media-mesh-agent-maj
write_units() {  # écrit les unités dans $DIR/systemd (vérifiables sans root : systemd-analyze verify)
  mkdir -p "$DIR/systemd"
  cat > "$DIR/systemd/$UNIT.service" <<EOF
[Unit]
Description=Media Mesh : mise à jour de l'agent (retour à l'image précédente en cas d'échec)
Wants=network-online.target
After=network-online.target docker.service

[Service]
Type=oneshot
Environment="MESH_DIR=$DIR"
ExecStart=/bin/bash "$DIR/rejoindre.sh" --mettre-a-jour --auto
TimeoutStartSec=30min
EOF
  cat > "$DIR/systemd/$UNIT.timer" <<EOF
[Unit]
Description=Media Mesh : mise à jour nocturne de l'agent

[Timer]
OnCalendar=*-*-* 02:00:00
RandomizedDelaySec=4h
Persistent=true

[Install]
WantedBy=timers.target
EOF
}

# Copie fixe du script : la minuterie lance cette copie, jamais un script retéléchargé (la gateway ne peut pas
# faire exécuter du code en root sur ta machine). Une nouvelle version du script s'installe en le relançant.
keep_script_copy() {
  [[ -f $SELF && $SELF != $(readlink -f "$DIR/rejoindre.sh" 2>/dev/null || true) ]] || return 0
  install -m 700 "$SELF" "$DIR/rejoindre.sh"
}

setup_auto_update() {  # selon MESH_MAJ_AUTO du .env
  if [[ $(env_get MESH_MAJ_AUTO) == non ]]; then
    if [[ -f /etc/systemd/system/$UNIT.timer ]]; then
      [[ $(id -u) == 0 ]] || { say "⚠️  pour couper la mise à jour automatique, relance avec sudo"; return 0; }
      systemctl disable --now "$UNIT.timer" >/dev/null 2>&1 || true
      rm -f "/etc/systemd/system/$UNIT.timer" "/etc/systemd/system/$UNIT.service"; systemctl daemon-reload
    fi
    say "ℹ️  mise à jour automatique coupée : sudo bash $DIR/rejoindre.sh --mettre-a-jour de temps en temps (--maj-auto pour la remettre)"
    return 0
  fi
  write_units
  if [[ $(id -u) != 0 ]] || ! command -v systemctl >/dev/null || [[ ! -d /run/systemd/system ]]; then
    say "⚠️  mise à jour automatique NON installée (il faut systemd et sudo) : lance de temps en temps"
    say "   bash $DIR/rejoindre.sh --mettre-a-jour   (unités prêtes dans $DIR/systemd)"
    return 0
  fi
  install -m 644 "$DIR/systemd/$UNIT.service" "$DIR/systemd/$UNIT.timer" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now "$UNIT.timer" >/dev/null 2>&1
  ok "mise à jour automatique : chaque nuit entre 2 h et 6 h (journal : $DIR/maj.log ; --sans-maj-auto pour la couper)"
}

# --- Mise à jour, avec retour à l'image précédente ---------------------------------------------------
log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$DIR/maj.log"; }
running_image() { local c; c=$(docker compose ps -q "$1" 2>/dev/null | head -1); [[ -n $c ]] && docker inspect -f '{{.Image}}' "$c" 2>/dev/null || true; }
tag_image()     { docker image inspect -f '{{.Id}}' "$1" 2>/dev/null || true; }

gateway_reachable() {  # depuis l'agent en service (même chemin réseau et même proxy que lui)
  docker compose exec -T agent python -c 'import os, urllib.request
u = os.environ["MESH_GATEWAY_URLS"].split(",")[0].strip().rstrip("/")
urllib.request.urlopen(u + "/healthz", timeout=10)' >/dev/null 2>&1
}

wait_connected() {  # l'agent recréé a-t-il un heartbeat accepté par la gateway ? (« connecté à la gateway », agent ≥ 0.6)
  local c state restarts
  for _ in $(seq 1 90); do
    grep -q "connecté à la gateway" < <(docker compose logs agent 2>&1) && return 0
    grep -qE "enrôlement refusé|agent arrêté sur erreur" < <(docker compose logs agent 2>&1) && return 1
    c=$(docker compose ps -aq agent | head -1)
    read -r state restarts < <(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "$c" 2>/dev/null || echo "absent 0")
    [[ $state == exited || $state == dead || $state == absent || $restarts -ge 3 ]] && return 1
    sleep 2
  done
  return 1
}

do_update() {
  cd "$DIR" 2>/dev/null || die "Media Mesh n'est pas installé ici"
  if command -v flock >/dev/null; then exec 9>"$DIR/.maj.lock"; flock -n 9 || die "une mise à jour est déjà en cours"; fi
  local image ts_image="tailscale/tailscale:stable" mode
  image=$(env_get MESH_IMAGE); mode=$(env_get MESH_NET_MODE)
  local svc=(agent); [[ $mode == conteneur ]] && svc+=(tailscale)
  local -A old new
  old[agent]=$(running_image agent);         [[ -n ${old[agent]} ]] || old[agent]=$(tag_image "$image")
  [[ $mode == conteneur ]] && { old[tailscale]=$(running_image tailscale); [[ -n ${old[tailscale]} ]] || old[tailscale]=$(tag_image "$ts_image"); }

  if [[ -n $(running_image agent) ]] && ! gateway_reachable; then
    log "gateway injoignable depuis l'agent : mise à jour reportée"; exit 0
  fi
  docker compose pull -q --ignore-pull-failures 2>>"$DIR/maj.log" || log "téléchargement incomplet (réseau ?) : on fait avec les images présentes"
  new[agent]=$(tag_image "$image"); [[ $mode == conteneur ]] && new[tailscale]=$(tag_image "$ts_image")

  local changed=0 s
  for s in "${svc[@]}"; do [[ ${new[$s]} != "${old[$s]}" ]] && changed=1; done
  if [[ $changed == 0 ]]; then
    [[ $AUTO == 1 ]] || ok "déjà à jour"
    return 0
  fi
  local candidate="${new[agent]} ${new[tailscale]:-}"
  if [[ -f $DIR/.maj-refusee && $(cat "$DIR/.maj-refusee") == "$candidate" ]]; then
    for s in "${svc[@]}"; do docker tag "${old[$s]}" "$([[ $s == agent ]] && echo "$image" || echo "$ts_image")"; done
    log "version déjà refusée (l'agent ne s'était pas reconnecté) : on garde l'actuelle, en attendant la suivante"
    return 0
  fi

  log "mise à jour : agent ${old[agent]:7:12} → ${new[agent]:7:12}${new[tailscale]:+, tailscale ${old[tailscale]:7:12} → ${new[tailscale]:7:12}}"
  # Garde l'image précédente sous une étiquette, pour pouvoir y revenir (et qu'un nettoyage ne l'efface pas).
  [[ -n ${old[agent]} ]] && docker tag "${old[agent]}" media-mesh-agent:precedente
  [[ -n ${old[tailscale]:-} ]] && docker tag "${old[tailscale]}" media-mesh-tailscale:precedente
  # En mode conteneur, le Tailscale tourne dans la pile réseau de l'agent : on recrée les deux ensemble.
  if docker compose up -d --force-recreate >/dev/null 2>>"$DIR/maj.log" && wait_connected; then
    log "OK : $(docker compose logs agent 2>&1 | grep -o 'connecté à la gateway (agent [^)]*)' | tail -1)"
    rm -f "$DIR/.maj-refusee"
    docker image rm media-mesh-agent:precedente media-mesh-tailscale:precedente >/dev/null 2>&1 || true
    [[ $AUTO == 1 ]] || ok "agent à jour$([[ $mode == conteneur ]] && echo ", Tailscale du conteneur aussi")"
    return 0
  fi
  log "ÉCHEC : l'agent mis à jour ne se reconnecte pas à la gateway (arrêt, refus ou 3 min sans réponse) ; retour à l'image précédente"
  docker compose logs --tail 20 agent >>"$DIR/maj.log" 2>&1 || true
  echo "$candidate" > "$DIR/.maj-refusee"
  [[ -n ${old[agent]} ]] || die "pas d'image précédente connue : voir $DIR/maj.log"
  docker tag "${old[agent]}" "$image"
  [[ -n ${old[tailscale]:-} ]] && docker tag "${old[tailscale]}" "$ts_image"
  docker compose up -d --force-recreate >/dev/null 2>>"$DIR/maj.log"
  docker image rm media-mesh-agent:precedente media-mesh-tailscale:precedente >/dev/null 2>&1 || true
  log "image précédente remise en service ; cette version ne sera plus essayée (la suivante, si)"
  exit 1
}

case "$ACTION" in
  update)
    cd "$DIR" 2>/dev/null || die "Media Mesh n'est pas installé ici"
    if [[ $AUTO == 0 ]]; then
      keep_script_copy
      [[ -n $MAJ_AUTO ]] && env_set MESH_MAJ_AUTO "$MAJ_AUTO"
    fi
    do_update
    [[ $AUTO == 1 ]] || setup_auto_update
    exit 0 ;;
  uninstall)
    cd "$DIR" 2>/dev/null || die "Media Mesh n'est pas installé ici"
    mode=$(env_get MESH_NET_MODE); node=$(env_get MESH_NODE_NAME)
    if [[ -f /etc/systemd/system/$UNIT.timer ]]; then
      need_root
      systemctl disable --now "$UNIT.timer" >/dev/null 2>&1 || true
      rm -f "/etc/systemd/system/$UNIT.timer" "/etc/systemd/system/$UNIT.service"; systemctl daemon-reload
    fi
    docker compose down -v
    docker image rm media-mesh-agent:precedente media-mesh-tailscale:precedente >/dev/null 2>&1 || true
    cd / && rm -rf "$DIR"
    ok "agent supprimé$([[ $mode == conteneur ]] && echo " (et son conteneur Tailscale)"), tes fichiers ne sont pas touchés."
    case "$mode" in
      conteneur) say "   Préviens l'administrateur : ./mesh retirer \"$node\" (retire aussi la machine du réseau privé)." ;;
      *)         say "   L'administrateur peut retirer ton serveur avec ./mesh retirer \"$node\"." ;;
    esac
    exit 0 ;;
esac
[[ -n $CODE ]] || usage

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
if [[ -z $AUTHKEY ]]; then
  NET_MODE=local
else
  NET_MODE=conteneur
  if command -v tailscale >/dev/null && [[ -n $(tailscale ip -4 2>/dev/null | head -1 || true) ]]; then
    say "Le Tailscale de cette machine n'est pas touché : l'agent a le sien, dans un conteneur."
  fi
fi
TS_USERSPACE=false
if [[ $NET_MODE == conteneur ]] && { [[ ${MESH_TS_USERSPACE:-} == 1 ]] || [[ ! -c /dev/net/tun ]]; }; then TS_USERSPACE=true; fi
TS_PROXY="http://127.0.0.1:1055"  # mode espace utilisateur : le trafic sortant passe par ce proxy de tailscaled

BIND_IP="" ADVERTISE=""
if [[ $NET_MODE == local ]]; then
  BIND_IP=$(ip -4 route get "$GW_HOST" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
  [[ -n $BIND_IP ]] || die "impossible de trouver l'adresse de ce serveur vers $GW_HOST"
  curl -fsS --max-time 10 -o /dev/null "$GATEWAY/healthz" || die "la gateway ($GATEWAY) ne répond pas depuis ce serveur"
fi

# --- Fichiers d'installation -----------------------------------------------------------------------
umask 077
cat > "$DIR/.env" <<EOF
MESH_NET_MODE=$NET_MODE
MESH_IMAGE=$IMAGE
MESH_GATEWAY_URLS=$GATEWAY
# Mode conteneur : le code d'enrôlement n'est donné à l'agent qu'une fois la gateway jointe par le réseau privé.
MESH_JOIN_TOKEN=$([[ $NET_MODE == local ]] && echo "$JOIN_TOKEN")
MESH_NODE_NAME=$NODE_NAME
MESH_BIND_IP=$BIND_IP
MESH_ADVERTISE_HOST=$ADVERTISE
MESH_LIBRARIES=$LIBS
MESH_MOVIES_DIR=${MOVIES:-$DIR/vide}
MESH_SERIES_DIR=${SERIES:-$DIR/vide}
MESH_MAJ_AUTO=${MAJ_AUTO:-oui}
EOF
if [[ $NET_MODE == conteneur ]]; then
  cat >> "$DIR/.env" <<EOF
TS_AUTHKEY=$AUTHKEY
TS_LOGIN_SERVER=$LOGIN_SERVER
TS_HOSTNAME=media-mesh-$(hostname -s)
TS_USERSPACE=$TS_USERSPACE
MESH_HTTP_PROXY=$([[ $TS_USERSPACE == true ]] && echo "$TS_PROXY")
# Rien vers le réseau privé s'il ne passerait pas par Tailscale (app/netwatch.py de l'agent).
MESH_TAILNET_GUARD=$([[ $TS_USERSPACE == false ]] && echo route || echo proxy)
EOF
fi
umask 022

# Service agent commun aux deux modes ; en mode conteneur, l'agent ne publie aucun port : seul le Tailscale qui
# tourne dans sa pile réseau le rend joignable, par le réseau privé.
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
      MESH_TAILNET_GUARD: ${MESH_TAILNET_GUARD:-}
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
    echo "  agent:"
    printf '%s\n' "$AGENT_COMMON"
    cat <<'EOF'
  # Tailscale séparé de celui de la machine, dans la pile réseau de l'agent : il rejoint le réseau privé du groupe.
  # Si l'agent redémarre, il reçoit une pile neuve et ce conteneur reste dans l'ancienne (plus que lo et
  # tailscale0) : il s'arrête alors, et Docker le relance dans la pile actuelle de l'agent.
  tailscale:
    image: tailscale/tailscale:stable
    restart: unless-stopped
    network_mode: service:agent   # aucun port sur la machine : l'agent n'est joignable que par le réseau privé
    depends_on: [agent]
    entrypoint:
      - /bin/sh
      - -c
      - |
        # Le réseau privé ne doit jamais sortir par la route par défaut (Tailscale pas encore connecté) : route
        # « injoignable » dans la pile partagée ; connecté, Tailscale passe avant (ses propres règles de routage).
        ip route add unreachable 100.64.0.0/10 2>/dev/null; ip -6 route add unreachable fd7a:115c:a1e0::/48 2>/dev/null
        containerboot & pid=$$!
        trap 'kill $$pid; wait $$pid; exit 0' TERM INT
        n=0
        while kill -0 $$pid 2>/dev/null; do
          sleep 5
          if tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' ' | grep -qvxE 'lo|tailscale0'; then n=0; else n=$$((n+1)); fi
          if [ $$n -ge 3 ]; then echo "pile réseau perdue (le service a redémarré) : arrêt, Docker relance Tailscale"; kill $$pid; wait $$pid; exit 70; fi
        done
        wait $$pid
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
    echo "    cap_add: [NET_ADMIN, NET_RAW]   # routes de la pile réseau de l'agent (et interface tailscale0)"
    if [[ $TS_USERSPACE == false ]]; then
      printf '    devices:\n      - /dev/net/tun:/dev/net/tun\n'
    fi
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
docker compose pull -q --ignore-pull-failures

if [[ $NET_MODE == conteneur ]]; then
  say "→ Connexion du Tailscale de l'agent au réseau privé du groupe"
  docker compose up -d   # l'agent démarre sans code d'enrôlement : il le recevra une fois le réseau privé vérifié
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
  # Seulement maintenant, l'agent reçoit le code d'enrôlement et son IP privée : Docker Compose le recrée, et son
  # Tailscale avec lui. Avant, une requête vers l'IP de la gateway aurait pu sortir hors du réseau privé (vers une
  # machine du réseau de cette machine qui aurait la même adresse) avec le code.
  sed -i "s|^MESH_BIND_IP=.*|MESH_BIND_IP=$BIND_IP|; s|^MESH_ADVERTISE_HOST=.*|MESH_ADVERTISE_HOST=$ADVERTISE|; s|^MESH_JOIN_TOKEN=.*|MESH_JOIN_TOKEN=$JOIN_TOKEN|" .env
fi
ok "gateway joignable ; l'agent écoutera sur $BIND_IP:8787"

say "→ Démarrage de l'agent"
docker compose up -d
for _ in $(seq 1 30); do
  grep -q "agent enrôlé" < <(docker compose logs agent 2>&1) && break
  grep -q "enrôlement refusé" < <(docker compose logs agent 2>&1) && die "la gateway a refusé l'invitation (code déjà utilisé ou expiré ?) : demande-en un nouveau"
  sleep 2
done
grep -q "agent enrôlé" < <(docker compose logs agent 2>&1) || die "l'agent ne s'est pas enregistré : docker compose -f $DIR/compose.yml logs agent"
say
ok "« $NODE_NAME » fait partie du réseau. Tes films apparaîtront dans le catalogue au fil de l'analyse."
keep_script_copy
setup_auto_update
say "   Mise à jour tout de suite : sudo bash $DIR/rejoindre.sh --mettre-a-jour"
say "   Désinstallation :           sudo bash $DIR/rejoindre.sh --desinstaller"
