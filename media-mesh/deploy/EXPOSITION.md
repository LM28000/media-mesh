# Mise en production et exposition (Jalon 5)

Ordre conseillé : chaque étape se vérifie avant de passer à la suivante. Rien ici n'est automatisé.

```
Navigateur ──HTTPS──▶ Cloudflare ──tunnel──▶ cloudflared (hôte) ──▶ 192.168.0.75:8788  app.du-cray.eu   (HTML, API)
Navigateur / VLC ──HTTPS──▶ box :443 ──▶ reverse proxy LAN ──▶ 192.168.0.75:8788       stream.du-cray.eu (/s/… seulement)
Agents des membres ──tailnet──▶ 100.64.0.1:8788 (/agent/…)       Gateway ──tailnet──▶ agent:8787
```

## 1. Authentik : fournisseur et application

1. Groupes : `media-mesh-users` (les ~20 utilisateurs) et `media-mesh-admins` (toi). **Un admin doit aussi être dans `media-mesh-users`.**
2. *Providers → Create → OAuth2/OpenID Provider*
   - Nom `media-mesh`, flux d'autorisation : implicite (consentement) ou explicite, au choix.
   - Type de client : **Confidential**. Noter le *Client ID* et le *Client Secret* → `deploy/.env`.
   - Redirect URI (strict) : `https://app.du-cray.eu/auth/callback`
   - Signing key : un certificat RSA (le « authentik Self-signed Certificate » convient). **Pas de HS256.**
   - Scopes : `openid`, `email`, `profile` (le mapping *profile* par défaut fournit `groups`).
   - Avancé : *Include claims in id_token* **activé** (la gateway lit `groups` dans l'id_token).
   - *Grant types* : `authorization_code` (et `refresh_token`). L'interface d'Authentik les coche par défaut ;
     un fournisseur créé par script ou par l'API sans ce champ renvoie `invalid_request`
     (« The request is otherwise malformed ») à chaque connexion.
   - *Authentication flow* : le même que les autres applications (`default-authentication-flow`).
3. *Applications → Create* : slug `media-mesh`, fournisseur `media-mesh`, URL de lancement `https://app.du-cray.eu`.
   *Policy / Group / User Bindings* : lier le groupe `media-mesh-users` (les autres ne voient même pas l'application).
4. `OIDC_ISSUER` = `https://authentik.du-cray.eu/application/o/media-mesh/`.
   Il doit être joignable **par le navigateur** (page de connexion) **et par le conteneur gateway** (jetons, clés).

Vérification : `curl -s $OIDC_ISSUER.well-known/openid-configuration | jq .issuer` depuis le serveur, et le même `issuer` exactement.

### 1 bis. Connexion avec un compte Plex

Déjà en place (créé par script le 2026-12-29) :
- flux `media-mesh-authentication` (identifiant + mot de passe, ou bouton Plex), utilisé **uniquement** par le
  fournisseur `media-mesh` : la page de connexion des autres applications ne change pas ;
- flux `media-mesh-plex-enrollment` : à la première connexion Plex, l'utilisateur confirme son nom d'utilisateur ;
  le compte est créé de type **externe** (pas d'accès à l'interface Authentik), sous `media-mesh/plex`,
  et ajouté d'office à `media-mesh-users` ;
- source `Plex` (slug `plex`), **désactivée**.

À faire dans l'interface d'Authentik (Directory → Federation and Social login → Plex → Edit) :
1. *Load servers* : se connecter à plex.tv avec le compte propriétaire du serveur (le jeton Plex reste dans Authentik) ;
2. cocher le serveur Plex : seuls les comptes qui y ont accès pourront se connecter ;
   *Allow friends* : les amis Plex aussi ;
3. cocher *Enabled*.

⚠️ Avant d'activer : chaque utilisateur Plex obtient une session Authentik. Toute application **sans liaison de groupe**
lui serait ouverte. Vérifier `Applications → (chaque application) → Policy / Group / User Bindings`.



```bash
cp deploy/.env.example deploy/.env && chmod 600 deploy/.env   # remplir
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env up -d --build      # gateway seule
curl -s 192.168.0.75:8788/healthz
# agent local (chemins MESH_LOCAL_*_DIR remplis) : ajouter --profile agent-local
```

La gateway refuse de démarrer sans OIDC complet ni secrets (`:?` dans le compose). `MESH_DEV_USER` n'existe pas en production.

## 3. `app.du-cray.eu` par le tunnel Cloudflare

1. Zero Trust → Networks → Tunnels → (tunnel existant) → *Public Hostname* :
   `app.du-cray.eu` → `HTTP` → `192.168.0.75:8788`.
2. Security → WAF → *Custom rules* : bloquer
   `(http.host eq "app.du-cray.eu" and (starts_with(http.request.uri.path, "/agent/") or http.request.uri.path eq "/metrics" or starts_with(http.request.uri.path, "/s/")))`.
   Les agents passent par le tailnet, la supervision par le LAN, la vidéo par `stream.` (conditions d'utilisation de Cloudflare).
3. Ne **pas** mettre Cloudflare Access devant : l'authentification est faite par Authentik.

Vérification : `https://app.du-cray.eu` → redirection vers Authentik → retour connecté ; `https://app.du-cray.eu/metrics` → 403.

## 4. `stream.du-cray.eu` en accès direct

1. DNS Cloudflare : `A stream → <IP publique de la box>`, **nuage gris (DNS only)**. Si l'IP publique change, prévoir un DDNS (ddclient / API Cloudflare).
2. Box : redirection TCP 443 → reverse proxy LAN :443. (80 seulement si le certificat est obtenu par HTTP-01 ; DNS-01 via l'API Cloudflare est préférable, rien à ouvrir.)
3. Reverse proxy, hôte virtuel `stream.du-cray.eu` → `http://192.168.0.75:8788` :
   - n'accepter **que** les chemins `/s/` (tout le reste → 404) ;
   - pas de mise en tampon des réponses, pas de limite de taille, délais de lecture ≥ 1 h ;
   - transmettre les en-têtes `Range` et `If-Range`, ne pas recompresser (`video/*`, `application/vnd.apple.mpegurl`).

   Avec Nginx Proxy Manager : *Proxy Hosts → Add Proxy Host*
   - *Details* : domaine `stream.du-cray.eu`, schéma `http`, hôte `192.168.0.75`, port `8788` ;
     *Cache Assets* **désactivé**, *Block Common Exploits* activé, *Websockets* inutile.
   - *SSL* : nouveau certificat Let's Encrypt, *Use a DNS Challenge* → Cloudflare (jeton API limité à
     `Zone:DNS:Edit` sur du-cray.eu), *Force SSL* et *HTTP/2* activés.
   - *Advanced*, champ « Custom Nginx Configuration » (niveau serveur, hérité par l'emplacement `/` de NPM) :
     ```
     if ($request_uri !~ "^/s/") { return 404; }
     proxy_buffering off;
     proxy_request_buffering off;
     proxy_read_timeout 1h;
     proxy_send_timeout 1h;
     client_max_body_size 0;
     gzip off;
     ```
     Ne pas ajouter de bloc `location /` : NPM en génère déjà un, nginx refuserait le doublon.

Vérification depuis le réseau mobile (hors LAN) : lancer un film dans l'interface ; `curl -sI https://stream.du-cray.eu/api/v1/titles` → 404.

## 5. Supervision (Prometheus + Grafana existants)

- Prometheus : ajouter le job de [`monitoring/prometheus-job.yml`](monitoring/prometheus-job.yml) à
  `/docker/services/core-ops/monitoring/prometheus.yml`, et le jeton `MESH_METRICS_TOKEN` dans
  `secrets-prometheus/media-mesh-metrics.secret` (propriétaire `nobody`, mode 0400, comme `kuma-apikey.secret`). **Le fichier doit exister avant d'ajouter le job** : sinon la configuration est invalide et Prometheus ne redémarrerait plus. Recharger ensuite avec `docker kill -s HUP prometheus`.
- Grafana : copier [`monitoring/grafana-media-mesh.json`](monitoring/grafana-media-mesh.json) en
  `grafana/dashboards/media-mesh.json` (provisionné dans le dossier « Socle », source de données `prometheus`).

## 6. Critères du Jalon 5

`scripts/check-jalon5.py` vérifie sur le dev : connexion obligatoire sans compte de dev, CSRF, en-têtes de sécurité,
budget de débit (le flux N+1 est refusé), `/metrics`. En production, vérifier à la main :

- [ ] un compte hors `media-mesh-users` est refusé ; un compte du groupe arrive sur le catalogue ;
- [ ] lecture d'un film depuis le réseau mobile, en direct puis en remux ;
- [ ] `stream.` ne répond qu'aux `/s/…`, `app.` ne sert ni `/s/`, ni `/agent/`, ni `/metrics` ;
- [ ] le tableau de bord Grafana affiche les nœuds et les lectures.

## 7. Réseau privé : politique Headscale (Jalon 6)

Appliquée le 2026-12-29 ([`headscale-acl.hujson`](headscale-acl.hujson)) ; l'ancienne (tout autorisé) est sauvegardée
dans `~/media-mesh/deploy/backup/` sur le serveur. Retour arrière :
`docker exec headscale headscale policy set -f /tmp/<fichier>` après `docker cp`.

Accueillir un membre :
1. `docker exec headscale headscale users create <membre>` ;
2. clé d'enregistrement taguée, à usage unique :
   `docker exec headscale headscale preauthkeys create --user <ID du membre, cf. users list> --tags tag:mesh-agent --expiration 24h` ;
3. le membre rejoint le tailnet avec cette clé, puis lance `deploy/docker-compose.member.yml` avec un jeton
   d'enrôlement (`POST /api/v1/admin/join-tokens`, `MESH_ADMIN_TOKEN` du `.env`) ;
4. vérifier depuis sa machine : `nc -zv 100.64.0.1 8788` réussit ; `nc -zv 100.64.0.1 22` et
   `nc -zv 192.168.0.75 22` échouent.

## 8. Sauvegarde des données de la gateway

Ce qui doit être sauvegardé : la base `gateway.db` (comptes, progression de lecture, serveurs
membres, jetons). Le catalogue s'y trouve aussi, mais il se reconstruit tout seul à la synchro
suivante des agents. Les films eux-mêmes restent chez chaque membre.

La base vit dans le volume Docker `media-mesh_gateway-data`, **hors de `/docker`** : Kopia ne la
voit pas directement. Chaque nuit :

1. 03:30 — `/docker/services/scripts/backup-databases.sh` trouve les conteneurs portant le label
   `eu.du-cray.backup.cmd`, lance la commande dans le conteneur (`python -m app.backup` : copie
   cohérente même en pleine écriture, vérifiée par `integrity_check`) et écrit
   `/docker/backups/db/media-mesh-gateway-1_<date>.sqlite.gz` (14 jours gardés).
   Un échec passe le moniteur Uptime Kuma « Sauvegarde SQL (nocturne) » en rouge.
2. 04:00 — Kopia emporte `/docker`, donc ce fichier, vers le dépôt distant.

Copie à la main :

```bash
docker exec media-mesh-gateway-1 python -m app.backup | gzip > gateway_$(date +%F).sqlite.gz
```

Restauration :

```bash
cd ~/media-mesh
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env stop gateway
gunzip -c /docker/backups/db/media-mesh-gateway-1_<date>.sqlite.gz > /tmp/gateway.db
docker run --rm -v media-mesh_gateway-data:/data -v /tmp/gateway.db:/restore.db:ro alpine \
  sh -c 'rm -f /data/gateway.db-wal /data/gateway.db-shm && cp /restore.db /data/gateway.db && chown 10001:999 /data/gateway.db'
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env start gateway
rm /tmp/gateway.db
```

`MESH_MASTER_KEY` (dans `deploy/.env`) doit être la même qu'au moment de la sauvegarde : les
secrets des agents en sont dérivés. Garde une copie de `deploy/.env` dans ton gestionnaire de mots de passe.

**Exercice de restauration (2026-12-29, réussi).** La sauvegarde nocturne a été restaurée avec la
procédure ci-dessus dans une gateway jetable (projet Compose `mm-restore`, volume dédié, écoute sur
`127.0.0.1:18799` seulement) : comptes, serveurs, progression, sessions web, 578 titres et 727 sources
identiques à la prod ; avec la même `MESH_MASTER_KEY`, la gateway restaurée s'authentifie auprès de
l'agent « Maison » (sonde signée `whoami` réussie). À refaire après chaque changement du schéma de la base.
