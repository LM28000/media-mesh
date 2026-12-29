# Media Mesh — Spécifications V1.1 (révisée)

> **Statut** : référence unique (*Single Source of Truth*) pour le développement de la V1.
> **Note d'implémentation (Jalon 1)** : le schéma réellement utilisé est `media-mesh/gateway/app/db.py` (horodatages en secondes epoch, table `title_aliases` pour les clés de rapprochement, compteurs de génération sur `nodes`). En cas d'écart, le code fait foi.
> **Révision 1.1** : issue d'une revue critique de la V1.0 confrontée au serveur réel. Les changements par rapport à la V1.0 sont listés en §11.

---

## 0. En une phrase

**Un catalogue unique, sans doublons, de films et de séries répartis sur plusieurs serveurs personnels, lisible par une vingtaine d'utilisateurs via une seule adresse HTTPS, avec bascule automatique vers une autre copie si un serveur tombe.**

### Pourquoi ne pas utiliser simplement Plex ou Jellyfin ?

| Besoin | Plex / Jellyfin | Media Mesh |
|---|---|---|
| Un serveur rejoint le réseau sans rien configurer côté utilisateurs | ❌ partages à gérer serveur par serveur, utilisateur par utilisateur | ✅ le serveur s'enregistre, son contenu apparaît pour tous |
| Un film présent sur deux serveurs n'apparaît qu'une fois | ❌ affiché en double (Plex) ou invisible (Jellyfin) | ✅ dédupliqué par œuvre (TMDB) |
| Un serveur hors ligne n'empêche pas de lire le film s'il existe ailleurs | ❌ | ✅ bascule vers une autre source |
| Un seul compte et une seule URL pour tous les utilisateurs | ❌ | ✅ |

### Hors périmètre de la V1 (non-objectifs)

- Une architecture P2P pure, ou une fédération entre plusieurs gateways (prévue en V2).
- Des applications natives pour TV ou mobile : en V1, le navigateur web, ainsi que VLC et mpv via une URL.
- Le transcodage matériel (GPU).
- Toute intégration avec des outils d'acquisition de contenu (indexeurs, clients de téléchargement, *arr).

### Cadre d'usage (à faire accepter à chaque membre)

Chaque hébergeur reste **responsable des contenus qu'il expose**. Seuls des contenus que l'hébergeur a le droit de diffuser auprès des membres peuvent être indexés : créations personnelles, œuvres libres de droits ou sous licence ouverte, contenus dont il détient les droits de diffusion. Pour les tests, on utilise uniquement des contenus libres (films de la fondation Blender, œuvres du domaine public).

---

## 1. Contexte et contraintes de départ

| Donnée | Valeur | Conséquence |
|---|---|---|
| Serveurs au lancement | 2 ou 3 | SQLite suffit |
| Utilisateurs | environ 20 | Il faut de vrais comptes : OIDC via **Authentik**, déjà en place |
| Emplacement de la gateway | **Serveur maison de Louis** (Debian 13, 12 threads, 15 Go de RAM) | Toutes les lectures distantes passent par la box de Louis (voir §6) |
| Débit de la box de Louis (mesuré le 2026-12-29) | **≈ 760 Mb/s montant, ≈ 940 Mb/s descendant** (fibre) | Le débit n'est pas la limite pour 20 utilisateurs : c'est le **processeur** (transcodage) qui l'est |
| GPU | Aucun (puce graphique Matrox G200e) | Transcodage uniquement sur le processeur : 1 à 2 emplacements, 1080p au maximum en sortie |
| Réseau privé | Headscale v0.29 déjà en place, tous les appareils sous l'utilisateur `admin`, sans règles d'accès | **Il faut ajouter des règles d'accès (ACL) avant d'accueillir le serveur d'un autre membre** (voir §7) |
| Exposition publique actuelle | Tunnel Cloudflare (`cloudflared`) | **Pas de vidéo via Cloudflare** : les conditions d'utilisation l'interdisent et le débit est limité (voir §6.3) |
| Stockage | `/mnt/pool` (mergerfs) plein à 92 % | Pas de cache de téléchargement côté serveur ; les fichiers temporaires de transcodage sont plafonnés |
| Contenus | Films **et séries** | Modèle « œuvre → épisode → fichier » (§3) |
| Supervision existante | Prometheus, Grafana, Loki, Alloy, Uptime Kuma | Exposer `/metrics` et produire des journaux JSON |

---

## 2. Architecture

```text
                [Utilisateurs ~20] (navigateur, VLC/mpv)
                     │ HTTPS
        ┌────────────┴─────────────┐
        │ app.du-cray.eu           │ stream.du-cray.eu
        │ (via tunnel Cloudflare)  │ (DNS direct, sans Cloudflare,
        │ UI + API                 │  port 443 ouvert sur la box → reverse proxy)
        ▼                          ▼
┌──────────────────────────────────────────────────────────┐
│          GATEWAY (serveur de Louis, conteneur)           │
│  - Authentification utilisateurs : OIDC Authentik        │
│  - Catalogue (SQLite WAL) + enrichissement TMDB          │
│  - Choix de la source et du mode de lecture              │
│  - Proxy de flux : Range et HLS                          │
│  - Contrôle d'admission : budget de débit et nb de flux  │
│  - Gestion de la présence (heartbeats)                   │
└───────────────────────────┬──────────────────────────────┘
                            │ Headscale (tags + ACL)
          ┌─────────────────┼─────────────────┐
          ▼                 ▼                 ▼
   ┌─────────────┐   ┌─────────────┐   ┌─────────────┐
   │ AGENT Louis │   │ AGENT Paul  │   │ AGENT ...   │
   │ scan+ffprobe│   │             │   │             │
   │ Range, HLS  │   │             │   │             │
   │ ffmpeg CPU  │   │             │   │             │
   └─────────────┘   └─────────────┘   └─────────────┘
```

### Responsabilités

| Composant | Fait | Ne fait pas |
|---|---|---|
| **Gateway** | Authentification, catalogue, métadonnées TMDB, choix de la source, proxy, admission, présence | Ne stocke aucune vidéo, ne transcode pas |
| **Agent** | Parcours des dossiers, ffprobe, analyse des noms de fichiers, empreintes, envoi de l'inventaire, service des fichiers avec Range, sessions ffmpeg (remux et transcodage) | Ne parle qu'à la gateway ; ne connaît pas les utilisateurs ; n'appelle pas TMDB |
| **Web** | Catalogue (films et séries), fiche d'une œuvre, lecteur (HTML5 + hls.js), bouton « Ouvrir dans VLC », bouton « Télécharger », état des serveurs | Ne rejoint pas le réseau privé |

L'agent du serveur de Louis tourne **dans un conteneur distinct** de la gateway, sur la même machine. Il n'a aucun traitement particulier.

---

## 3. Modèle de données (gateway, SQLite en mode WAL)

Principe : on distingue **l'œuvre** (un film ou une série), **l'élément lisible** (le film lui-même ou un épisode) et **le fichier** (une copie physique sur un serveur). La déduplication se fait au niveau de l'œuvre et de l'élément, jamais du fichier.

```sql
CREATE TABLE users (
    id            TEXT PRIMARY KEY,
    oidc_sub      TEXT UNIQUE NOT NULL,      -- identifiant Authentik
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'member',  -- 'admin' | 'member'
    disabled      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE nodes (
    id                    TEXT PRIMARY KEY,  -- UUID attribué à l'enrôlement
    name                  TEXT NOT NULL,     -- "Serveur de Paul"
    owner_user_id         TEXT REFERENCES users(id),
    -- Pas de secret stocké : secret du nœud = HMAC(MESH_MASTER_KEY, "mesh-node:" + id) (voir §7.2)
    overlay_ip            TEXT NOT NULL,
    api_port              INTEGER NOT NULL DEFAULT 8787,
    status                TEXT NOT NULL DEFAULT 'offline', -- online | degraded | offline
    last_heartbeat        TEXT,
    agent_version         TEXT,
    max_transcode_slots   INTEGER NOT NULL DEFAULT 1,
    active_transcodes     INTEGER NOT NULL DEFAULT 0,
    upload_mbps           INTEGER,           -- déclaré par l'hébergeur, sert au tri
    enabled               INTEGER NOT NULL DEFAULT 1,
    created_at            TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Œuvre : un film ou une série
CREATE TABLE titles (
    id             TEXT PRIMARY KEY,
    kind           TEXT NOT NULL,            -- 'movie' | 'series'
    tmdb_id        INTEGER,                  -- NULL tant que l'œuvre n'est pas identifiée
    title          TEXT NOT NULL,
    original_title TEXT,
    year           INTEGER,
    overview       TEXT,
    poster_path    TEXT,
    match_key      TEXT NOT NULL,            -- clé de repli : kind|titre normalisé|année
    created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX ux_titles_tmdb  ON titles(kind, tmdb_id) WHERE tmdb_id IS NOT NULL;
CREATE UNIQUE INDEX ux_titles_match ON titles(match_key)     WHERE tmdb_id IS NULL;

-- Élément lisible : le film lui-même, ou un épisode
CREATE TABLE items (
    id              TEXT PRIMARY KEY,
    title_id        TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    season_number   INTEGER,                 -- NULL pour un film ; 0 = épisodes spéciaux
    episode_number  INTEGER,
    episode_title   TEXT,
    duration_sec    INTEGER
);
CREATE UNIQUE INDEX ux_items ON items(title_id, IFNULL(season_number,-1), IFNULL(episode_number,-1));

-- Fichier physique sur un serveur (plusieurs versions possibles pour un même élément sur un même serveur)
CREATE TABLE sources (
    id              TEXT PRIMARY KEY,
    item_id         TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    node_id         TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    rel_path        TEXT NOT NULL,           -- chemin relatif à une racine de bibliothèque de l'agent
    size_bytes      INTEGER NOT NULL,
    mtime           INTEGER NOT NULL,
    quick_hash      TEXT NOT NULL,           -- BLAKE2b-128(taille + 64 premiers Kio + 64 derniers Kio)
    sha256          TEXT,                    -- calculé plus tard, en arrière-plan, pour le téléchargement
    container       TEXT,                    -- mp4 | mkv | ...
    video_codec     TEXT, video_profile TEXT, bit_depth INTEGER,
    width           INTEGER, height INTEGER, hdr TEXT,  -- hdr : NULL | hdr10 | dv | hlg
    bitrate_kbps    INTEGER,
    present         INTEGER NOT NULL DEFAULT 1,  -- 0 = absent du dernier scan complet
    last_seen_gen   INTEGER NOT NULL,            -- génération de scan
    UNIQUE(node_id, rel_path)
);
CREATE INDEX ix_sources_item ON sources(item_id) WHERE present = 1;

-- Pistes audio et sous-titres
CREATE TABLE source_tracks (
    source_id   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,               -- 'audio' | 'subtitle'
    idx         INTEGER NOT NULL,            -- index ffprobe, ou n° du fichier externe
    codec       TEXT,                        -- aac, ac3, eac3, dts, truehd / subrip, ass, pgs...
    language    TEXT,
    channels    INTEGER,
    is_default  INTEGER, is_forced INTEGER,
    external_rel_path TEXT,                  -- sous-titre externe (.srt)
    PRIMARY KEY (source_id, kind, idx)
);

-- Sessions de lecture : admission, renouvellement du jeton, supervision
CREATE TABLE playback_sessions (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    source_id      TEXT NOT NULL REFERENCES sources(id),
    mode           TEXT NOT NULL,            -- direct | remux | transcode | download
    est_kbps       INTEGER NOT NULL,         -- débit réservé dans le budget de sortie
    started_at     TEXT NOT NULL,
    last_activity  TEXT NOT NULL,
    ended_at       TEXT
);

-- Reprise de lecture (simple, mais très attendue par les utilisateurs)
CREATE TABLE watch_progress (
    user_id      TEXT NOT NULL REFERENCES users(id),
    item_id      TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    position_sec INTEGER NOT NULL,
    completed    INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (user_id, item_id)
);
```

### Identification des contenus

1. **L'agent** extrait des noms de fichiers : `Titre (Année)/Titre (Année).mkv` pour les films, `Série (Année)/Season 01/Série - S01E02.mkv` pour les séries. Si un fichier `.nfo` existe, son `tmdbid` est prioritaire.
2. **La gateway** cherche l'œuvre dans TMDB (une seule clé d'API, stockée sur la gateway) et remplit `tmdb_id`, l'affiche, le résumé et le titre des épisodes.
3. Une œuvre non identifiée reste visible avec sa `match_key`. L'administrateur peut la corriger à la main (V1 : un endpoint d'administration suffit).

### Empreintes

- **`quick_hash`** se calcule en quelques millisecondes par fichier. Il sert à détecter qu'un fichier a changé et à repérer un même fichier sur deux serveurs.
- **`sha256`** est calculé **en arrière-plan**, avec une priorité d'entrée-sortie basse (`ionice`), uniquement pour les fichiers téléchargés au moins une fois. On ne le calcule jamais pendant un scan sur 5 To.

---

## 4. Contrat d'API

Préfixes : `/api/v1` pour l'API publique, `/agent/v1` pour les appels des agents vers la gateway, `/internal/v1` pour les appels de la gateway vers les agents.

### A. Agent → Gateway (réseau privé uniquement, signature HMAC avec le secret du serveur)

| Endpoint | Rôle |
|---|---|
| `POST /agent/v1/heartbeat` | Toutes les **15 s**. Contenu : `node_id`, `agent_version`, `active_transcodes`, `max_transcode_slots`, charge CPU, `scan_state`. |
| `POST /agent/v1/sync/begin` | Ouvre un scan complet et renvoie un `generation` (numéro de génération). |
| `POST /agent/v1/sync/batch` | Lots de 500 fichiers au maximum (métadonnées, pistes, éléments extraits du nom). Ajoute ou met à jour les sources avec `last_seen_gen = generation`. |
| `POST /agent/v1/sync/commit` | Clôt le scan : les sources du serveur dont `last_seen_gen < generation` passent à `present = 0`. **Un scan interrompu (sans commit) ne retire jamais rien.** |

Présence : le serveur passe `offline` si aucun heartbeat n'arrive pendant **45 s** (3 manqués). Il passe `degraded` si une sonde de joignabilité échoue alors que les heartbeats continuent d'arriver.

Rescan : un scan complet au démarrage, puis toutes les 30 min, en ne relançant ffprobe que si la taille ou la date de modification a changé. On n'utilise pas inotify, qui n'est pas fiable sur mergerfs.

### B. Utilisateur → Gateway (HTTPS, session OIDC)

| Endpoint | Rôle |
|---|---|
| `GET /api/v1/titles?q=&kind=&available=1&page=` | Catalogue paginé, avec disponibilité calculée (`available_sources`). |
| `GET /api/v1/titles/{id}` | Fiche de l'œuvre ; pour une série : saisons, épisodes et disponibilité de chaque épisode. |
| `POST /api/v1/items/{id}/play` | Choisit la source et le mode de lecture (§5), crée une `playback_session` et renvoie les URL. |
| `POST /api/v1/sessions/{id}/ping` | Signal du lecteur toutes les 30 s : met à jour la position et renouvelle le jeton. |
| `DELETE /api/v1/sessions/{id}` | Fin de lecture : libère le budget de débit et l'emplacement de transcodage. |
| `GET /api/v1/nodes` | État des serveurs (visible par tous). |

Réponse de `/play` :

```json
{
  "session_id": "…",
  "mode": "remux",
  "node_name": "Serveur de Paul",
  "hls_url":    "https://stream.du-cray.eu/s/<token>/hls/master.m3u8",
  "direct_url": "https://stream.du-cray.eu/s/<token>/file",
  "subtitles":  [{"lang": "fr", "url": "https://stream.du-cray.eu/s/<token>/sub/2.vtt"}],
  "alternatives": 1
}
```

### C. Flux (hôte `stream.du-cray.eu`, **hors Cloudflare**)

Le jeton est placé **dans le chemin** (`/s/<token>/…`). Ainsi, les segments HLS, qui sont appelés par des URL relatives, en héritent automatiquement.

| Endpoint | Rôle |
|---|---|
| `GET /s/<token>/file` | Fichier brut. Relaie `Range` vers l'agent ; renvoie `206`, `Accept-Ranges`, `Content-Range`. Avec `?dl=1` : ajoute `Content-Disposition: attachment`. |
| `GET /s/<token>/hls/master.m3u8` et `…/hls/*.ts\|*.m4s` | Flux HLS produit par l'agent (remux ou transcodage). |
| `GET /s/<token>/sub/<idx>.vtt` | Sous-titre texte converti en WebVTT. |

Jeton : signé par HMAC et lié au `session_id`, durée de vie de **12 h** pour tous les lecteurs. *(Révisé au Jalon 4 : un lecteur `<video>` ou hls.js garde l'URL d'origine pendant toute la lecture, un jeton de 15 min renouvelé par ping aurait coupé les films.)* La protection vient de la session : terminée (`DELETE`) ou **inactive depuis 3 h** (aucune requête de flux ni ping), ses jetons sont refusés. Les journaux du proxy masquent le segment `/s/<token>/`.

### D. Gateway → Agent (réseau privé, requête signée par HMAC, durée de vie de 60 s)

| Endpoint | Rôle |
|---|---|
| `GET /internal/v1/sources/{id}/file` | Fichier brut avec Range. L'agent retrouve le chemin dans **son propre index** : il ne reçoit jamais de chemin de la gateway et reste confiné à ses racines de bibliothèque. |
| `POST /internal/v1/hls/{session}` · `GET /internal/v1/hls/{session}/{fichier}` · `DELETE …` | Session ffmpeg liée à la session de lecture. `profile` : `remux` (vidéo copiée, audio converti en AAC si nécessaire ; segments fMP4 pour le HEVC) ou `h264-1080`, `h264-720`. **Transcodage : playlist VOD complète générée d'avance, segments de 4 s à images clés forcées ; un segment demandé loin de la position de ffmpeg le relance à cet endroit, donc l'avance rapide fonctionne partout.** Arrêt après 60 s (transcodage) ou 120 s (remux) d'inactivité ; la gateway recrée la session si le lecteur revient. Plus d'emplacement libre → `503`, la gateway essaie une autre source. |
| `GET /internal/v1/sources/{id}/sub/{idx}.vtt` | Extraction ou conversion d'un sous-titre texte. |
| `GET /internal/v1/health` | Sonde de joignabilité. |

---

## 5. Choix de la source et du mode de lecture

Le client envoie son profil à `/play` : `{ "player": "web"|"external", "video": ["h264","hevc"], "audio": ["aac","opus"], "containers": ["mp4"], "max_kbps": 20000 }`.

**Modes de lecture, du moins coûteux au plus coûteux :**

| Mode | Condition | Coût côté agent |
|---|---|---|
| `direct` | Conteneur, codec vidéo et codec audio tous compatibles, **ou** lecteur externe (VLC et mpv lisent tout) | Nul |
| `remux` | Codec vidéo compatible, mais conteneur (MKV) ou audio (AC3, DTS, TrueHD) non compatible | Faible : copie de la vidéo, audio converti en AAC |
| `transcode` | Codec vidéo incompatible, sous-titre image (PGS) à incruster, ou débit supérieur à `max_kbps` | Élevé : processeur, 1080p au maximum |

Dans un navigateur, il faut s'attendre à ce que **la majorité des fichiers MKV passent en `remux`**, ce qui est normal et peu coûteux.

**Algorithme :**
1. Garder les sources `present=1` dont le serveur est `online`.
2. Calculer le mode de lecture pour chaque source.
3. Trier par : mode (direct, puis remux, puis transcode) → la source se trouve sur le serveur de la gateway (aucun aller-retour réseau) → `upload_mbps` décroissant → résolution la plus proche de la demande.
4. Pour un candidat en `transcode` : exiger `active_transcodes < max_transcode_slots`.
5. **Contrôle d'admission** (§6) : refuser avec une réponse `503` explicite (« réseau saturé, réessaie dans quelques minutes ») plutôt que de dégrader tous les flux.
6. Sonder `/internal/v1/health` du candidat (délai maximal de 1,5 s). En cas d'échec, passer au candidat suivant et marquer le serveur `degraded`.

**Profil de bibliothèque recommandé** pour les hébergeurs (pour maximiser la lecture `direct` dans un navigateur) : MP4 ou MKV, vidéo H.264 High 8 bits (HEVC acceptable), **audio AAC stéréo en piste par défaut** (AC3 5.1 en piste secondaire si souhaité), sous-titres externes `.srt`, 1080p, moins de 15 Mb/s.

---

## 6. Débit et exposition publique

### 6.1 Le débit montant de Louis est la limite principale

Comme la gateway est chez Louis, **chaque lecture distante consomme son débit montant**, quel que soit le serveur qui héberge le fichier. Un film hébergé chez Paul consomme en plus le débit montant de Paul et le débit descendant de Louis.

- Paramètre `EGRESS_BUDGET_MBPS` : **500 Mb/s** par défaut (environ 65 % des 760 Mb/s mesurés), soit une trentaine de flux 1080p à 15 Mb/s en même temps. Largement suffisant pour 20 utilisateurs.
- Chaque session réserve `est_kbps` : le débit du fichier en `direct` ou en `remux`, le débit cible en `transcode`.
- Paramètres `MAX_CONCURRENT_STREAMS` (global) et `MAX_STREAMS_PER_USER` (2 par défaut).
- Téléchargements : plafonnés à `DOWNLOAD_MAX_KBPS` par session et `MAX_CONCURRENT_DOWNLOADS` = 2, pour ne pas étouffer les lectures.

### 6.2 Les sources lourdes

Un remux 4K à 60 Mb/s peut consommer à lui seul tout le budget. En V1, une source dont le débit dépasse le budget disponible n'est proposée qu'**en téléchargement** ou **en transcodage 1080p** (si un emplacement de transcodage est libre).

### 6.3 Exposition publique

- `app.du-cray.eu` (interface et API) : **via le tunnel Cloudflare existant**, qui convient bien à du HTML et du JSON.
- `stream.du-cray.eu` (flux vidéo) : **hors Cloudflare** (enregistrement DNS sans proxy Cloudflare). Les conditions d'utilisation de Cloudflare interdisent de servir majoritairement de la vidéo par leur CDN ou leurs tunnels, et le débit y est limité. Le port 443 de la box est redirigé vers le reverse proxy existant de Louis, qui transmet à la gateway. ⚠️ Ce reverse proxy doit être **sur le réseau local** : s'il est hébergé ailleurs, chaque flux ferait un aller-retour supplémentaire.
  - *Alternative si l'ouverture d'un port est impossible* : un petit VPS qui sert de relais. C'est hors V1.

### 6.4 Indisponibilité de la gateway (point de défaillance unique)

Choix V1 : **une seule gateway, mais remplaçable en quelques minutes**. On ne décentralise pas.

**Ce qui se passe quand la gateway est en panne :**

| Élément | Comportement |
|---|---|
| Catalogue et lecture | Indisponibles. L'interface affiche une page d'état claire plutôt qu'une erreur. *Fait : Cloudflare gratuit ne personnalise pas les 5xx, c'est donc un service worker (`web/sw.js`) qui sert une page hors ligne en cache et recharge l'application dès que le serveur répond.* |
| Lectures en cours | Coupées. Le lecteur web réessaie automatiquement pendant 5 min et reprend à la même position. |
| Agents | Continuent de scanner ; heartbeats envoyés avec un délai croissant (jusqu'à 20 s) ; se resynchronisent tout seuls au retour de la gateway. |

**Les règles qui rendent la gateway remplaçable (obligatoires dès la V1) :**
1. **Presque tout l'état est reconstructible.** Le catalogue, les sources et la présence sont reconstruits à partir des agents par un scan complet (en quelques minutes). Seuls `users`, `nodes` (secrets) et `watch_progress` sont des données propres à la gateway, et elles sont petites.
2. **Ces données propres sont sauvegardées** en continu avec Litestream (ou un export quotidien sauvegardé par Kopia).
3. **Les jetons de lecture se vérifient sans la base** (HMAC sans état) : une gateway redémarrée accepte les jetons déjà émis.
4. **Les agents connaissent une liste de gateways** (`GATEWAY_URLS`), pas une seule adresse.
5. **Toute la gateway se déploie avec un seul `docker compose up`**, avec sa configuration dans un fichier `.env`.

**V2 (si le besoin est confirmé) : gateway de secours sur le serveur d'un autre membre**
- Un deuxième connecteur `cloudflared` pour **le même tunnel** sur ce serveur : Cloudflare bascule `app.du-cray.eu` tout seul.
- Base SQLite répliquée avec Litestream ; la gateway de secours passe en lecture et écriture quand la principale ne répond plus.
- Un sous-domaine de flux propre à chaque gateway (`stream-a`, `stream-b`) : `/play` renvoie l'URL de la gateway active, donc aucune bascule DNS n'est nécessaire.

---

## 7. Sécurité

### 7.1 Règles d'accès Headscale (à mettre en place **avant** l'arrivée d'un serveur externe)

- Un utilisateur Headscale par membre hébergeur. Les serveurs des membres reçoivent le tag `tag:mesh-agent`, et la gateway le tag `tag:mesh-gateway`.
- Politique :
  - `tag:mesh-gateway` → `tag:mesh-agent:8787` (API de l'agent)
  - `tag:mesh-agent` → `tag:mesh-gateway:8788` (heartbeat et sync)
  - `admin` → `*:*` (pour conserver les accès actuels de Louis)
  - **Rien d'autre** : un serveur membre ne voit ni les autres membres, ni les autres services de Louis (Vaultwarden, Nextcloud, etc.).
- ⚠️ Activer une politique d'accès coupe tout ce qui n'est pas explicitement autorisé. Il faut tester d'abord sur les appareils de Louis.

### 7.2 Authentification

- *(Dev seulement : compte unique `MESH_DEV_USER`, absent du compose de production.)*
- **Utilisateurs** : OIDC Authentik (code d'autorisation + PKCE, id_token vérifié : signature RSA/EC, émetteur, audience, nonce). Accès réservé au groupe `media-mesh-users` ; le groupe `media-mesh-admins` donne le rôle admin. Le compte local est créé à la première connexion. Session côté serveur (cookie `HttpOnly`, `Secure`, `SameSite=Lax`, 30 jours glissants). La déconnexion passe par la fin de session d'Authentik, sinon l'utilisateur serait reconnecté aussitôt.
- **Interface web** : les requêtes d'écriture authentifiées par cookie exigent l'en-tête `x-mesh-client: web` (CSRF) ; CSP stricte (aucun script en ligne), `X-Frame-Options: DENY`. Les flux de `stream.` autorisent uniquement l'origine `app.` (CORS).
- **Agents** : l'administrateur crée un **jeton d'enrôlement** à usage unique (`POST /api/v1/admin/join-tokens`), que le membre place dans la configuration de son agent (`MESH_JOIN_TOKEN`). Au premier démarrage, l'agent appelle `POST /agent/v1/enroll` et reçoit `node_id` + secret, qu'il conserve. Le secret est **dérivé de la clé maître** de la gateway : la gateway ne stocke aucun secret, et une gateway reconstruite avec la même clé reconnaît les agents existants. Toutes les requêtes dans les deux sens sont signées par HMAC sur `méthode + chemin + horodatage` (tolérance de 60 s).
- **L'agent écoute uniquement sur son IP du réseau privé**, jamais sur `0.0.0.0`.

### 7.3 Durcissement

- L'agent monte les bibliothèques **en lecture seule** (`:ro`).
- Dossier temporaire ffmpeg sur SSD, plafonné (`TRANSCODE_TMP_MAX_GB`, 10 Go par défaut), purgé à la fin de chaque session.
- Limitation des requêtes sur `/play` et sur la connexion.

---

## 8. Téléchargement (lecture hors ligne)

- `GET /s/<token>/file?dl=1` reprend un téléchargement interrompu via `Range` (VLC, navigateur, `curl -C -`, gestionnaire de téléchargement).
- Le `sha256` est affiché sur la fiche dès qu'il est calculé, pour que l'utilisateur puisse vérifier son fichier. **Le navigateur ne vérifie rien.** L'application client de cache, qui vérifierait automatiquement, est prévue en V2.
- Le téléchargement compte dans le budget de débit (§6.1).

---

## 9. Stack et structure du dépôt

- **Python 3.12, FastAPI, Uvicorn, httpx** (proxy en flux continu), **SQLite en mode WAL**, ffmpeg et ffprobe du système dans l'image de l'agent.
- Interface web : une page sans framework, avec **hls.js** pour la lecture.
- Supervision : `/metrics` au format Prometheus (flux actifs, débit réservé, transcodages, serveurs en ligne), journaux JSON collectés par Alloy vers Loki.

```text
media-mesh/
├── docker-compose.dev.yml      # gateway + 2 agents + dossiers de test
├── docker-compose.prod.yml     # gateway + agent local (serveur de Louis)
├── gateway/
│   ├── Dockerfile
│   ├── pyproject.toml
│   └── app/
│       ├── main.py             # assemblage FastAPI
│       ├── db.py               # schéma et migrations
│       ├── auth.py             # OIDC, sessions, jetons de flux, HMAC agents
│       ├── catalog.py          # titres, séries, recherche
│       ├── metadata.py         # client TMDB
│       ├── sync.py             # sync/begin|batch|commit, heartbeat, présence
│       ├── playback.py         # choix de la source et du mode, admission, sessions
│       └── proxy.py            # proxy Range et HLS
├── agent/
│   ├── Dockerfile
│   └── app/
│       ├── main.py             # API interne
│       ├── scanner.py          # parcours des dossiers, analyse des noms, ffprobe, quick_hash
│       ├── index.py            # index local source_id → chemin
│       ├── files.py            # service des fichiers avec Range
│       ├── hls.py              # sessions ffmpeg remux et transcodage
│       └── client.py           # heartbeat et sync vers la gateway
├── web/
│   └── index.html
└── testdata/                   # scripts de téléchargement de contenus libres (Blender, domaine public)
```

---

## 10. Feuille de route V1 (jalons vérifiables)

| # | Jalon | Critère de réussite (vérifiable) |
|---|---|---|
| **0** | **Cadrage** | ✅ Débit mesuré (760/940 Mb/s) ; ✅ domaine `du-cray.eu` ; ✅ redirection de port possible ; ✅ reverse proxy sur le réseau local ; ✅ clé TMDB obtenue. |
| **1** ✅ | **Infrastructure de dev, catalogue films et séries** | `docker compose -f docker-compose.dev.yml up` → 2 agents `online` ; `GET /api/v1/titles` liste les films **et** une série avec ses épisodes, identifiés dans TMDB ; un même film présent sur les 2 agents (deux fichiers différents) n'apparaît **qu'une fois**, avec 2 sources. |
| **2** ✅ | **Présence et bascule** | `docker stop agent-1` → `offline` en moins de 60 s ; un film présent sur les deux agents reste lisible ; un film présent seulement sur agent-1 est marqué indisponible. Un scan interrompu ne retire aucune source. *Ajouté : la gateway retrouve ses agents seule après une coupure, et reconstruit son catalogue après la perte de sa base (`scripts/check-jalon2.py`).* |
| **3** ✅ | **Lecture directe, avance rapide et téléchargement** | `curl -i -H "Range: bytes=0-1023" …/file` → `206` ; avance à 50 % instantanée dans VLC et dans le navigateur (MP4) ; un téléchargement interrompu puis repris avec `curl -C -` donne un fichier dont le `sha256` correspond. |
| **4** ✅ | **Remux et transcodage HLS** | Un MKV H.264 + AC3 se lit dans Chrome en `remux` ; un fichier HEVC avec un profil client `["h264"]` passe en `transcode` ; quand les emplacements de transcodage sont pleins, `/play` choisit une autre source ou répond `503` ; le processus ffmpeg s'arrête 60 s après la fin de la lecture. |
| **5** ✅ | **Utilisateurs et exposition** | Connexion via Authentik ; `app.` via le tunnel Cloudflare, `stream.` en accès direct HTTPS ; le budget de débit refuse le flux N+1 ; tableau de bord Grafana minimal. *Vérifié en dev (`scripts/check-jalon5.py`, interface web testée dans Chrome), puis en production le 2026-12-29 : connexion Authentik (compte local ou Plex), règle WAF sur `app.`, `stream.` via NPM, cible Prometheus et tableau Grafana. Reprise automatique du lecteur (5 min) et sauvegarde nocturne de la base (Kopia) en place : [`media-mesh/deploy/EXPOSITION.md`](media-mesh/deploy/EXPOSITION.md).* |
| **6** ✅ | **Règles d'accès et premier serveur externe** | Politique Headscale appliquée (le serveur du membre ne peut joindre que `gateway:8788`, à vérifier avec `nc`) ; son contenu apparaît dans le catalogue et se lit à distance. *Politique appliquée le 2026-12-29 (serveur maison non tagué, désigné par son IP ; le LAN annoncé par le routeur de sous-réseau reste réservé aux appareils de l'admin). Connexion par compte Plex préparée dans Authentik (source désactivée en attendant le jeton Plex). Validé le 2026-12-29 avec un membre simulé (conteneur Tailscale tagué + agent) : seul `100.64.0.1:8788` joignable, LAN bloqué même en forçant la route ; contenu au catalogue de production et lu via `app.`/`stream.` (direct + avance rapide) ; retrait propre du membre (`DELETE /api/v1/admin/nodes/{id}`). Corrigé au passage : derrière le routeur de sous-réseau, la gateway voyait l'IP Docker au lieu de celle du membre → l'agent déclare son IP du réseau privé (`MESH_ADVERTISE_HOST`, acceptée seulement dans 100.64.0.0/10) et la sonde exige une preuve d'identité signée (`/internal/v1/whoami`).* |

---

## 11. Changements par rapport à la V1.0 et raisons

| # | V1.0 | V1.1 | Raison |
|---|---|---|---|
| 1 | Raison d'être implicite | §0 : raison d'être, non-objectifs, cadre d'usage | Sans cela, chaque arbitrage reste discutable |
| 2 | `media.content_hash UNIQUE` | Œuvre (TMDB) → élément → fichier ; `quick_hash` + `sha256` calculé en arrière-plan | Deux serveurs n'ont presque jamais le même fichier au bit près ; un SHA-256 sur 5 To prend des jours |
| 3 | `UNIQUE(media_id, node_id)` | `UNIQUE(node_id, rel_path)` | Permettre plusieurs versions (1080p et 4K) d'un même élément sur un serveur |
| 4 | Films uniquement | Films et séries (`titles`/`items`) | Décision de périmètre |
| 5 | Pas d'utilisateurs | `users` + OIDC Authentik | Une vingtaine d'utilisateurs |
| 6 | `compatibility_score` fixe | Mode calculé à chaque lecture selon le profil du client | La compatibilité dépend de l'appareil qui lit |
| 7 | Direct ou transcodage | Direct, **remux** ou transcodage | Les navigateurs ne lisent ni le MKV ni l'AC3 : le remux évite un transcodage coûteux |
| 8 | Jeton de 2 h dans l'URL | Jeton lié à la session, dans le chemin, renouvelé par ping | Ne pas couper les films longs ; faire fonctionner le HLS ; pouvoir révoquer |
| 9 | Pas de limite de débit | Budget de sortie, contrôle d'admission, plafonds | La gateway est chez Louis : son débit montant est la limite |
| 10 | Exposition non précisée | `app.` via Cloudflare, `stream.` en accès direct | Conditions d'utilisation de Cloudflare sur la vidéo |
| 11 | Réseau privé sans règles | Tags et politique d'accès Headscale | Ne pas exposer les autres services de Louis aux membres |
| 12 | Sync en un seul envoi, suppression immédiate | Sync par lots avec numéro de génération, désactivation après un scan complet terminé | Grosses bibliothèques ; un scan interrompu ne doit rien effacer |
| 13 | Heartbeat avec TTL de 60 s | Heartbeat toutes les 15 s, hors ligne après 45 s, état `degraded` via sonde | Bascule plus rapide |
| 14 | « Cache local » flou | Téléchargement avec reprise et SHA-256 affiché ; application de cache en V2 | Un navigateur ne peut ni stocker ni vérifier 20 Go |
| 15 | Pas de supervision | `/metrics` et journaux JSON | Prometheus, Grafana et Loki existent déjà |

---

## 12. Questions encore ouvertes

1. ~~Débit montant~~ → 760 Mb/s.
2. ~~Domaine~~ → `du-cray.eu`. ~~Reverse proxy~~ → sur le réseau local.
3. Faut-il des bibliothèques restreintes (par exemple des contenus visibles seulement par certains utilisateurs) ? Non prévu en V1.
4. Combien d'emplacements de transcodage prévoir sur le serveur de Louis, sachant que Tdarr tourne déjà dessus ?
