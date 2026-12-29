# Héberger Media Mesh (serveur hôte)

Ce guide est pour **la personne qui héberge la gateway** : le serveur central qui tient le catalogue,
les comptes et relaie la vidéo. Les autres membres n'ont rien de tout ça à faire : ils suivent
[`rejoindre.md`](rejoindre.md) (une commande).

```
Navigateur ──HTTPS──▶ app.exemple.fr    (tunnel Cloudflare ou reverse proxy) ──▶ gateway :8788   interface, API
Navigateur / VLC ──HTTPS──▶ stream.exemple.fr (accès direct, reverse proxy)   ──▶ gateway :8788   vidéo (/s/…)
Serveurs des membres ◀──réseau privé Tailscale/Headscale──▶ gateway :8788 ⇄ agent :8787
```

## 0. Prérequis

| Quoi | Pourquoi | Exemple |
|---|---|---|
| Un serveur Linux avec Docker, `curl`, `python3`, `openssl` | fait tourner la gateway | Debian 12+, 2 cœurs, 1 Go de RAM suffisent pour la gateway |
| Un réseau privé Tailscale ou **Headscale** | relie les serveurs des membres à la gateway | Headscale auto-hébergé |
| Un fournisseur d'identité **OpenID Connect** | connexion des utilisateurs | Authentik, Keycloak… |
| Un nom de domaine et deux sous-domaines HTTPS | `app.` (interface) et `stream.` (vidéo) | via Cloudflare |
| Un débit montant correct | chaque lecture distante consomme 5 à 40 Mb/s | fibre |

## 1. Réseau privé

1. La gateway rejoint le réseau privé (`tailscale up …`) ; noter son IP : `tailscale ip -4`.
2. Appliquer une politique d'accès : un serveur membre (tag `tag:mesh-agent`) ne joint **que** `gateway:8788`, et
   seule la gateway joint les agents sur `8787`. Modèle : [`../deploy/headscale-acl.hujson`](../deploy/headscale-acl.hujson)
   (adapter l'IP de la gateway et le groupe d'admins), puis `headscale policy set -f …`.
3. Vérifier depuis un membre : `nc -zv <IP gateway> 8788` réussit, `nc -zv <IP gateway> 22` échoue.

`./mesh inviter` crée lui-même les clés d'accès si Headscale tourne sur le même serveur (conteneur `headscale`).
Avec Tailscale (service hébergé), créer la clé dans la console (taguée `tag:mesh-agent`, usage unique).

## 2. Adresses publiques

**`app.` — l'interface**, derrière Cloudflare (tunnel) ou un reverse proxy :
- tunnel : *Public Hostname* `app.exemple.fr` → `http://<IP LAN>:8788` ;
- règle WAF qui bloque sur `app.` les chemins internes :
  `(http.host eq "app.exemple.fr" and (starts_with(http.request.uri.path, "/agent/") or http.request.uri.path eq "/metrics" or starts_with(http.request.uri.path, "/s/")))` ;
- pas de Cloudflare Access devant : la connexion est faite par le fournisseur d'identité.

**`stream.` — la vidéo**, en accès **direct** (les conditions de Cloudflare excluent la vidéo par le proxy) :
1. DNS `A stream → IP publique`, **sans proxy** (nuage gris) ; box : port 443 → reverse proxy du réseau local ;
2. reverse proxy `stream.exemple.fr` → `http://<IP LAN>:8788`, certificat Let's Encrypt (défi DNS conseillé),
   avec, pour Nginx (ou Nginx Proxy Manager, champ « Custom Nginx Configuration ») :
   ```nginx
   if ($request_uri !~ "^/s/") { return 404; }   # rien d'autre que la vidéo
   proxy_buffering off;  proxy_request_buffering off;
   proxy_read_timeout 1h;  proxy_send_timeout 1h;
   client_max_body_size 0;  gzip off;
   ```

## 3. Connexion des utilisateurs (OpenID Connect)

Exemple avec Authentik :
1. Groupes `media-mesh-users` (tous les utilisateurs) et `media-mesh-admins` (les admins, **aussi** dans le premier).
2. *Providers → OAuth2/OpenID Provider* : client **Confidential** ; redirect URI stricte
   `https://app.exemple.fr/auth/callback` ; clé de signature RSA (pas HS256) ; scopes `openid email profile` ;
   *Include claims in id_token* activé ; grant types `authorization_code` et `refresh_token`
   (sans eux : « invalid_request / otherwise malformed » à chaque connexion).
3. *Applications* : slug `media-mesh`, liée au groupe `media-mesh-users`.
4. L'issuer (`https://auth.exemple.fr/application/o/media-mesh/`) doit être joignable par les navigateurs **et** par la gateway.

Connexion avec un compte Plex (facultatif) : source « Plex » d'Authentik, limitée aux comptes ayant accès à ton
serveur Plex, inscription dans `media-mesh-users`. ⚠️ Chaque compte Plex obtient alors une session Authentik :
vérifier que **toutes** tes autres applications Authentik sont liées à un groupe.

## 4. Installation

```bash
git clone https://github.com/<compte>/media-mesh.git && cd media-mesh
./mesh configurer      # génère les secrets, pose les questions (adresses, OIDC, IP, tes dossiers)
./mesh demarrer        # construit, démarre, vérifie
./mesh etat
```

Puis ouvrir `https://app.exemple.fr` : redirection vers la connexion, retour sur le catalogue.

⚠️ Le fichier `.env` contient les secrets (droits 600). Garde-en une copie dans un gestionnaire de mots de passe :
sans `MESH_MASTER_KEY`, une sauvegarde ne suffit pas à tout restaurer.

## 5. Vérifications

- [ ] un compte hors `media-mesh-users` est refusé ; un compte du groupe arrive sur le catalogue ;
- [ ] `https://app.exemple.fr/metrics` et `/agent/…` → 403 ; `https://stream.exemple.fr/api/v1/titles` → 404 ;
- [ ] une lecture fonctionne depuis le réseau mobile (hors du réseau local).

Ensuite : inviter des membres et faire tourner le réseau, voir [`exploitation.md`](exploitation.md).
