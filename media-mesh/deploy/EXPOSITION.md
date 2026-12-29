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

## 2. Lancer la production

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

## 7. Avant le premier serveur externe (Jalon 6)

Appliquer la politique Headscale de [`headscale-acl.hujson`](headscale-acl.hujson) **après l'avoir testée sur tes appareils** :
activer une politique coupe tout ce qui n'est pas autorisé.
