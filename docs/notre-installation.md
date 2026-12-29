# Notre installation (du-cray.eu)

Ce qui est propre à **notre** réseau, en complément des guides génériques. Aucun secret ici : ils sont dans
`~/media-mesh/.env` sur le serveur (droits 600) et dans le gestionnaire de mots de passe.

## Serveur hôte

- `louis@192.168.0.75` (Debian 13, 12 cœurs, sans GPU), projet dans `~/media-mesh`, IP réseau privé `100.64.0.1`.
- Déploiement depuis le Mac : `./scripts/deploy.sh` (copie le dépôt puis `./mesh demarrer` sur le serveur).
- Agent local « Maison » activé (`COMPOSE_PROFILES=agent-local`), sur les dossiers indiqués dans le `.env`.

## Adresses

| Adresse | Chemin |
|---|---|
| `app.du-cray.eu` | tunnel Cloudflare « Serveur » → `http://192.168.0.75:8788` ; règle WAF « Media Mesh - chemins internes » (bloque `/agent/`, `/metrics`, `/s/`) |
| `stream.du-cray.eu` | DNS A → IP publique, sans proxy ; box 443 → Nginx Proxy Manager (192.168.0.178), certificat `*.du-cray.eu` (défi DNS Cloudflare), `/s/` seulement |
| `vpn.du-cray.eu` | Headscale (conteneur `headscale`, politique en base de données) |
| `authentik.du-cray.eu` | Authentik |

## Authentik

- Fournisseur et application `media-mesh` ; groupes `media-mesh-users` et `media-mesh-admins`.
- Flux `media-mesh-authentication` (identifiant + mot de passe, ou bouton Plex), utilisé seulement par ce fournisseur.
- Source Plex (slug `plex`) : limitée à notre serveur Plex, *Allow friends* **désactivé** (l'API « friends » de
  plex.tv répond 410 et bloquerait toutes les connexions) ; première connexion → flux
  `media-mesh-plex-enrollment` : compte externe sous `media-mesh/plex`, ajouté à `media-mesh-users`.
- L'application `cloudflare-access` est liée aux groupes `admins-socle` et `entite-holding`.

## Réseau privé

- Politique : [`../deploy/headscale-acl.hujson`](../deploy/headscale-acl.hujson) (appliquée le 2026-12-29 ; l'ancienne,
  « tout autorisé », est dans `~/media-mesh/deploy/backup/` sur le serveur).
- Depuis la 0.7, la gateway a son propre Tailscale (conteneur `media-mesh-tailscale-1`, nœud `media-mesh-gateway`,
  tag `tag:mesh-gateway`, utilisateur Headscale `media-mesh-gateway`) ; son IP sur le réseau privé est donnée par
  `./mesh etat`. Le serveur debian (`100.64.0.1`, non tagué) n'a plus de rôle dans Media Mesh : il garde son
  identité d'admin et annonce le LAN `192.168.0.0/24`, réservé au groupe des admins.
- Avant la 0.7, la gateway écoutait sur l'IP privée de debian (`100.64.0.1:8788`), désignée par son IP dans la
  politique (alias `mesh-gateway`).

## Sauvegarde

- 03:30 : `/docker/services/scripts/backup-databases.sh` découvre le label de la gateway et écrit
  `/docker/backups/db/media-mesh-gateway-1_<date>.sqlite.gz` (14 jours) ; un échec passe le moniteur
  Uptime Kuma « Sauvegarde SQL (nocturne) » en rouge.
- 04:00 : Kopia emporte `/docker` vers le dépôt distant.
- Exercice de restauration réussi le 2026-12-29 (gateway jetable, données identiques, sonde signée vers « Maison » OK).
- Le `.env` est **hors** de `/docker` : sa copie est dans le gestionnaire de mots de passe.

## Supervision

- Prometheus : job `media-mesh` dans `/docker/services/core-ops/monitoring/prometheus.yml`, jeton dans
  `secrets-prometheus/media-mesh-metrics.secret`. Grafana : tableau « Media Mesh » (dossier Socle).
