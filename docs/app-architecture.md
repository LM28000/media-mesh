# Application de lecture Media Mesh — proposition d'architecture

> Statut : **validée** le 2026-12-29 (décisions en fin de document). **A0 fait** (gateway prête pour les apps, non déployée) ; A1 à venir.

## En bref

- **Une seule base de code Flutter** pour Android, iOS, Windows, macOS et web (Linux et Android TV en prime).
- **Lecteur natif basé sur FFmpeg** (libmpv via `media_kit`, ou libmdk via `fvp` : départagés par un prototype). Il lit
  presque tout tel quel : MKV, HEVC, AC3/DTS, sous-titres intégrés. Aujourd'hui le navigateur ne lit que H.264/AAC en
  MP4, donc la gateway **remuxe ou transcode** beaucoup. Avec l'app, la plupart des lectures passent en **lecture
  directe** : c'est le gain principal, puisque le processeur des serveurs (sans GPU) est la vraie limite du réseau.
- **La gateway reste le seul point d'entrée.** L'app ne parle jamais aux agents ni à Authentik directement. Elle
  utilise l'API existante (`/api/v1`) et les URL de flux signées de `stream.` (déjà lisibles par n'importe quel lecteur).
- Côté gateway, il faut : une **connexion par appareil** (jeton révocable obtenu via Authentik), des **capacités de
  lecture étendues** (pistes audio et sous-titres au choix), un **proxy d'images**, la **progression hors ligne** et une
  **API décrite et versionnée** (OpenAPI → client Dart généré).
- Six jalons, d'abord Android et desktop, puis les téléchargements hors ligne, iOS signé, le web, la TV et le Cast.

## 1. Ce qu'on a déjà, et ce qui manque

| Existant (gateway 0.6) | Utilisation par l'app |
|---|---|
| `POST /api/v1/items/{id}/play` avec profil client (`video`, `audio`, `containers`, `max_kbps`, `download`) qui choisit direct / remux / transcodage | Cœur de la lecture : l'app annonce ses vrais codecs |
| URL signées `stream.…/s/{jeton}/file` (Range) et `/hls/…` | Lues directement par le lecteur natif, sans cookie |
| `ping` (position + renouvellement du jeton), `DELETE` session, `/me/continue` | Reprise de lecture et « Continuer à regarder » |
| `/sources/{id}/integrity` (SHA-256) | Vérification des fichiers téléchargés (prévue en V2 de la spec) |
| Sessions serveur révocables, OIDC Authentik (Plex inclus) | Base de la connexion par appareil |

| Manque | Pourquoi |
|---|---|
| Authentification **par jeton** (aujourd'hui : cookie web + en-tête CSRF) | Une app native ne doit pas dépendre d'un cookie de navigateur |
| Choix de la **piste audio** et des **sous-titres** (aujourd'hui : piste audio par défaut, sous-titres seulement listés) | Indispensable pour une vraie app (VF/VO, sous-titres) |
| Sous-titres externes (`.srt` à côté du film) servis par la gateway | Le lecteur ne voit que le fichier vidéo |
| Images servies par la gateway (aujourd'hui : chemins TMDB) | Ne pas exposer l'IP des utilisateurs à TMDB ; cache, hors ligne |
| Synchronisation du catalogue sans tout retélécharger (ETag) | Catalogue hors ligne sans tout retélécharger |
| Progression envoyée **après coup** (lecture hors ligne) | Reprise juste après un trajet en avion |
| Contrat d'API publié et version minimale d'app | Mêmes garanties que l'agent (N-1), mais côté clients |

## 2. Choix technique : Flutter

| Option | Pour | Contre | Verdict |
|---|---|---|---|
| **Flutter + lecteur FFmpeg** | Une base de code pour les 5 plateformes ; rendu identique partout ; lecteurs libmpv / libmdk qui lisent MKV, HEVC, AC3, ASS | Web plus lourd (bundle de quelques Mo) ; pas d'Apple TV ; AirPlay et PiP iOS délicats avec un lecteur non-AVPlayer | **Recommandé** |
| React Native (+ react-native-video) | Écosystème JS, partage possible avec le web | Windows/macOS peu mûrs ; ExoPlayer/AVPlayer ne lisent pas le MKV sur iOS → beaucoup plus de remux | Non |
| Kotlin Multiplatform + Compose | Très bon sur Android | Lecture iOS/desktop à intégrer à la main ; web encore jeune | Non |
| Une app native par plateforme | La meilleure intégration possible | 4 à 5 bases de code pour une seule personne | Non |
| PWA améliorée (le web actuel) | Déjà là | Codecs du navigateur, téléchargements hors ligne très limités sur iOS | Garder comme filet, pas comme app |

**Le lecteur est le vrai pari.** Deux moteurs Flutter basés sur FFmpeg sont crédibles :

- **`media_kit` (libmpv)** : le plus utilisé, lit tout (pistes, ASS, HDR). Mais il n'a qu'un mainteneur actif et
  ses bibliothèques Windows embarquent un mpv de 2023.
- **`fvp` (libmdk)** : s'intègre à l'API officielle `video_player`, décodage matériel partout, mis à jour activement.
  La **licence du SDK libmdk est à vérifier** pour la diffusion sur les stores.

→ L'app définit **sa propre interface `MeshPlayer`** (ouvrir, pistes, sous-titres, position, événements). Le jalon A1
commence par un **prototype de 2 jours** qui lit les mêmes fichiers de test sur Android, Windows, macOS et iOS avec les
deux moteurs, puis on choisit. Changer de moteur plus tard ne touche qu'un module.

Sur le **web**, le moteur est la balise `<video>` + hls.js (comme aujourd'hui), derrière la même interface `MeshPlayer`.
Le web annonce donc des capacités réduites, et la gateway remuxe pour lui comme maintenant.

## 3. Vue d'ensemble

```mermaid
flowchart LR
  subgraph App["App Flutter (Android · iOS · Windows · macOS · web)"]
    UI[Écrans adaptatifs<br/>téléphone · tablette · bureau · TV]
    Core[mesh_core<br/>état, catalogue hors ligne, file de progression]
    Player[mesh_player<br/>MeshPlayer : media_kit / fvp / video web]
    DL[mesh_downloads<br/>téléchargements + SHA-256]
    API[mesh_api<br/>client généré OpenAPI + jeton appareil]
    UI --> Core --> API
    UI --> Player
    Core --> DL
  end
  API -- "HTTPS app.du-cray.eu (Cloudflare)<br/>JSON + Bearer" --> GW[Gateway]
  Player -- "HTTPS stream.du-cray.eu<br/>URL signées, Range / HLS" --> GW
  DL -- "stream.… ?dl=1" --> GW
  GW -- "réseau privé, requêtes signées" --> A1[Agents des membres]
  GW -- OIDC --> AK[Authentik / Plex]
```

Les règles de l'existant restent valables : la vidéo ne passe **jamais** par Cloudflare (seulement `stream.`), et le
JSON passe par `app.`. L'app n'a aucune adresse d'agent et aucun secret de la gateway.

## 4. Connexion et appareils

**Connexion d'un téléphone ou d'un ordinateur** (OAuth « app native », PKCE, navigateur système) :

1. L'app génère un vérificateur PKCE, puis ouvre dans le navigateur du système
   `https://app.…/auth/app/start?challenge=…&device=Pixel%208`.
2. La gateway enchaîne sur son flux Authentik **existant**, sans nouveau client OIDC : Plex et les groupes marchent
   pareil.
3. À la fin, la gateway redirige vers un lien de l'app (`https://app.…/app/retour?code=…`, lien universel iOS /
   App Link Android ; `meshapp://` en secours sur desktop) avec un **code à usage unique (60 s)**.
4. L'app échange code + vérificateur contre un **jeton d'appareil** opaque (`POST /auth/app/token`).
   La gateway ne stocke que son empreinte, comme les sessions web.

**TV et appareils sans clavier** : flux « code d'appareil ». La TV affiche `ABCD-EFGH`, l'utilisateur le valide sur
`app.…/appareil` depuis son téléphone.

**Propriétés du jeton d'appareil** :
- durée glissante de 90 jours ;
- rangé dans le Keychain / Keystore (`flutter_secure_storage`) ;
- envoyé en `Authorization: Bearer` (pas de CSRF à gérer, puisque ce n'est pas un cookie) ;
- listé dans une page **« Mes appareils »**, et révocable par l'utilisateur ou par l'admin ;
- un compte désactivé coupe aussitôt tous ses appareils.

Le **web Flutter** garde la **session cookie actuelle**, pour ne pas mettre de jeton dans `localStorage`.

## 5. Lecture

**Profil de l'appareil.** Au démarrage, l'app construit son profil réel : codecs décodés en matériel (HEVC, AV1 selon
l'appareil), audio (AC3/EAC3/DTS en logiciel si besoin), conteneurs (MKV, MP4), définition max, HDR. Elle choisit
aussi `max_kbps` selon le réseau : Wi-Fi, données mobiles (réglage « économie de données »), ou estimation du débit
mesuré.

**Évolutions de `/play`** :
- `audio_track` et `subtitle` choisis (index des pistes déjà connues de l'agent). Si la piste choisie n'est pas
  lisible, la gateway transcode seulement l'audio (moins coûteux qu'une vidéo) ;
- `player: "app"` avec ses capacités. La décision reste **côté gateway** (une seule source de vérité, déjà testée) ;
- sous-titres :
  - intégrés → lus par le lecteur en lecture directe ;
  - externes (`.srt`, `.ass`) → nouvelle route `stream.…/s/{jeton}/sub/{n}` ;
  - en HLS → WebVTT.

**Comportements de l'app** :
- reprise à la position enregistrée ;
- passage automatique à l'épisode suivant ;
- « marquer comme vu » ;
- reprise sur coupure : l'app relance `/play`, et la gateway peut **basculer sur une autre source** du même titre si
  un serveur membre tombe (c'est déjà le principe de la déduplication) ;
- ping toutes les 30 s pour la position et le renouvellement du jeton.

**Limites connues, à vérifier dans le prototype** :
- PiP et AirPlay sur iOS sont naturels avec AVPlayer, pas avec libmpv/libmdk. Repli possible sur iOS : AVPlayer en
  HLS (remux, peu coûteux) quand l'utilisateur lance PiP/AirPlay ;
- Chromecast : le récepteur par défaut de Google lit une URL signée HLS/MP4, ce qui suffit (jalon A5).

## 6. Hors ligne

- **Catalogue** : copie locale en SQLite (Drift), rechargée seulement quand elle a changé (ETag : `If-None-Match` → 304)
  et affiches mises en cache. Navigation complète sans réseau.
- **Téléchargements** :
  - mode `download` existant, transfert en arrière-plan reprenable (Range) via `background_downloader` ;
  - **SHA-256 vérifié** par l'app à la fin (route `integrity` existante) : c'est la « vérification automatique »
    prévue en V2 de la spec ;
  - stockage privé de l'app ; quota réglable ; suppression auto après « vu » (option) ;
  - choix de qualité : original (direct) ou « compact » (transcodage 720p fait par le serveur, file d'attente côté
    gateway pour ne pas saturer les processeurs).
- **Progression hors ligne** : file locale envoyée au retour du réseau (`POST /api/v1/me/progress`, lot horodaté ;
  la position la plus récente gagne).
- **Droit de télécharger** : réglage **par serveur membre** (le membre décide si ses fichiers peuvent quitter son
  serveur, cohérent avec la charte) et par rôle. Pas de DRM : c'est une règle de groupe, pas une protection technique.

## 7. Organisation du code (dossier `app/` du dépôt)

```
app/
  lib/main.dart                  # point d'entrée, saveurs dev / prod
  packages/
    mesh_api/                    # client Dart généré depuis l'OpenAPI de la gateway + auth (jeton, renouvellement)
    mesh_core/                   # Riverpod (état), dépôts, base Drift (catalogue, progression, téléchargements)
    mesh_player/                 # interface MeshPlayer + moteurs (media_kit ou fvp, web <video>/hls.js) + profil
    mesh_downloads/              # file de téléchargement, SHA-256, quotas
  lib/ui/                        # écrans : accueil, catalogue, fiche, lecteur, téléchargements, appareils, réglages
                                 # mise en page adaptative + navigation au focus (TV / télécommande / clavier)
```

- **Navigation** : `go_router`, liens profonds (`/titre/{id}`), partage de liens qui ouvrent l'app ou le web.
- **Langue** : français d'abord (fichiers ARB), anglais ensuite.
- **Vie privée** : aucun traceur ni SDK tiers d'analyse. Rapports d'erreur envoyés à la gateway, en option et
  anonymisés.
- **Version minimale** : `/healthz` annonce `min_app_version`. L'app trop ancienne demande une mise à jour. La gateway
  N accepte l'app N-1, avec un test de contrat comme pour l'agent.

## 8. Tests et livraison

- **Tests** : unitaires (décision de profil, file hors ligne), widgets et captures de référence (écrans clés), et
  tests d'intégration contre la **gateway de dev** (`compose.dev.yml`, contenus synthétiques) en CI.
- **CI GitHub Actions** (dépôt LM28000) :
  - APK/AAB Android, MSIX Windows, `.app` macOS et web à chaque push ;
  - iOS/macOS signés sur un runner macOS ;
  - le web Flutter est servi par la gateway (remplace `web/` quand il fait jeu égal).
- **Distribution, pour une vingtaine de personnes** :

| Plateforme | Recommandé | Remarque |
|---|---|---|
| Android | Google Play en **test fermé** (les ~20 membres) ; APK direct en secours | Un compte développeur personnel récent doit faire tester l'app par **12 testeurs pendant 14 jours** avant toute mise en production ; le test fermé, lui, suffit au groupe |
| iOS | **TestFlight** (builds valables 90 jours, renouvelés par la CI), puis « app non listée » si on veut | Compte Apple Developer payant ; Apple demande un compte de démonstration avec des contenus libres |
| macOS | Signée + notarisée (même compte Apple), DMG en téléchargement | Sans notarisation, macOS bloque l'ouverture |
| Windows | MSIX ou installateur, éventuellement winget | Sans certificat de signature, avertissement SmartScreen au début |
| Web | `app.du-cray.eu` | Rien à installer |

## 9. Jalons

| Jalon | Contenu | Terminé quand |
|---|---|---|
| **A0 — Gateway prête** | Jeton d'appareil + `/auth/app/*` + code d'appareil ; « Mes appareils » ; `/play` avec pistes et sous-titres ; sous-titres externes ; proxy d'images ; ETag du catalogue ; `me/progress` ; OpenAPI publiée et test de contrat app N-1 | Tests verts, déployé, le web actuel inchangé |
| **A1 — Prototype puis squelette** | Prototype des 2 moteurs (2 jours) → choix ; connexion, catalogue, fiche, lecture directe, reprise sur **Android + Windows + macOS** | Un film MKV/HEVC/AC3 de test lu **sans transcodage** sur les trois |
| **A2 — Lecture complète** | Pistes, sous-titres, adaptation au débit (repli remux/transcodage), épisode suivant, « Continuer à regarder », bascule de source | Coupure d'un agent pendant la lecture → reprise sur l'autre source |
| **A3 — Hors ligne** | Téléchargements, SHA-256, catalogue hors ligne, progression différée, droit de télécharger par serveur | Mode avion : lecture d'un film téléchargé, progression remontée au retour |
| **A4 — iOS et distribution** | iOS (et repli AVPlayer pour PiP/AirPlay si le prototype l'impose), signatures, TestFlight, test fermé Play, MSIX, DMG | Les membres installent depuis les canaux officiels |
| **A5 — Web, TV, Cast** | Web Flutter à parité puis remplace `web/` ; Android TV (navigation au focus) ; Chromecast | Le lecteur web actuel retiré |

A0 et A1 peuvent avancer en parallèle (le prototype n'a pas besoin de la nouvelle auth).

## 10. Risques

| Risque | Parade |
|---|---|
| Moteur de lecture mal maintenu ou licence incompatible avec les stores | Interface `MeshPlayer`, prototype comparatif, vérification de la licence libmdk avant le choix |
| Refus de l'App Store (contenu, comptes) | TestFlight suffit au groupe ; compte de démonstration avec du contenu libre |
| Transcodage saturé si beaucoup de téléchargements « compacts » | File d'attente côté gateway + quotas ; par défaut : original |
| iOS : PiP / AirPlay / arrière-plan | Repli AVPlayer en HLS, validé dès le prototype |
| Charge de maintenance pour une personne | Une seule base de code, client d'API généré, CI qui construit tout |

## 11. Décisions (2026-12-29)

| Sujet | Décision |
|---|---|
| Technologie | **Flutter** pour toutes les plateformes ; le web actuel reste en place jusqu'au jalon A5 |
| Premières plateformes | **Android, Windows, macOS** (jalons A1 à A3) |
| Apple | **Pas de compte Apple Developer** pour l'instant : iOS reporté (jalon A4 limité à Android/Windows). L'app macOS est construite et utilisée sans notarisation : la première ouverture se fait par clic droit › Ouvrir (à documenter pour les membres) |
| Google | Compte Google Play Developer disponible : test fermé pour le groupe |
| TV | **Android TV oui** (navigation au focus dès A1 dans la mise en page) ; Apple TV non |
| Visuel | Organisation de la piste A (Salle obscure) préférée, à creuser avant les écrans de A1 |
| Téléchargements hors ligne | Pas encore tranché : par défaut, réglage par serveur membre (proposé) |

## 12. Prototype A1 : media_kit ou fvp (2026-12-29)

Banc : `app/banc_lecteur` (app de mesure), `app/packages/mesh_player` (interface `MeshPlayer` et ses deux moteurs),
médias synthétiques générés par `testdata/banc-lecteur.sh` et servis en HTTP sur le réseau local (requêtes `Range`).
Six cas : MP4 H.264/AAC, MKV multipistes (AC3 5.1 + AAC, SRT + ASS intégrés, SRT externe), HEVC 10 bits/EAC3,
HEVC 10 bits 2160p à 20 Mb/s, AV1, HLS fMP4. Pour chacun : première image, lecture d'une seconde, saut à 60 %,
changement de piste audio et de sous-titres, captures d'écran.

**Mesures** (première image / saut, en ms ; « ✗ » = saut non abouti en 15 s) :

| Cas | macOS media_kit | macOS fvp | Android* media_kit | Android* fvp |
|---|---|---|---|---|
| MP4 H.264 | 780 / 1783 | 1001 / 358 | 851 / 723 | 1200 / 869 |
| MKV multipistes | 297 / 2288 | 602 / 759 | 394 / 1498 | 1001 / 1481 |
| HEVC 10 bits | 222 / 1714 | 258 / 517 | 663 / 2267 | 1200 / 1482 |
| HEVC 10 bits 4K | 560 / 11025 | 802 / 10985 | 2376 / 5347 | 1400 / 6389 |
| AV1 | 388 / 2546 | 1001 / 744 | 785 / 307 | **bloqué** (voir plus bas) |
| HLS fMP4 | 1787 / **✗** | 1601 / 1987 | 3024 / **✗** | 2153 / 3285 |

\* Émulateur Android 16 (arm64) : décodage logiciel pour les deux moteurs, chiffres indicatifs seulement. Le saut 4K
lent vient surtout du fichier (une image clé toutes les 10 s).

**Constats** :
- **Sauts** : fvp saute 2 à 5 fois plus vite sur macOS. media_kit échoue à sauter en HLS sur les deux plateformes
  (la position change, l'image reste figée) : bloquant, car le repli remux/transcodage de la gateway est en HLS.
- **Décodage matériel** : les deux utilisent VideoToolbox sur macOS ; fvp décode aussi l'AV1 en matériel sur Apple
  M4, media_kit en logiciel (dav1d). Avec l'API bas niveau de fvp, il faut donner soi-même la liste des décodeurs
  (fait dans `FvpMeshPlayer`).
- **Pistes et sous-titres** : équivalents. Changement de piste audio, SRT et ASS intégrés, SRT externe affichés par
  les deux, styles ASS identiques (libass des deux côtés). Sur Android, libass de fvp trouve une police sans rien
  ajouter.
- **Affichage sur émulateur Android** : media_kit passe en rendu logiciel et n'affiche **aucune image** (sortie
  vidéo vide, alors que la position avance) ; fvp affiche l'image. À revérifier sur un vrai téléphone.
- **Versions embarquées** : media_kit livre **mpv 0.36.0 et FFmpeg 6.0** (2023) sur toutes les plateformes ; fvp
  livre libmdk 1.4.96, compilé le jour du test. media_kit n'a plus que des corrections ponctuelles depuis l'été 2026.
- **Poids** (Android arm64) : environ 12 Mo pour chacun (libmpv seul / libmdk + FFmpeg + libass). APK de mesure avec
  les deux : 41 Mo.
- **Licence** : media_kit MIT, libmpv LGPL. libmdk est **fermé** mais gratuit pour les apps fvp, commerciales
  comprises (clé incluse) : acceptable, à surveiller si l'auteur change ses conditions.

**Pièges de fvp trouvés, et parades dans `FvpMeshPlayer`** :
- certains appels natifs bloquent le thread principal (aucun délai Dart ne peut alors se déclencher) :
  - `setMedia('', subtitle)` sans sous-titre externe chargé → blocage à la libération : appel évité ;
  - saut avec le décodeur matériel de l'émulateur (goldfish) → décodeurs matériels désactivés sur émulateur, comme
    le fait fvp lui-même, et saut borné à 10 s ;
- **AV1 sur Android** : fvp n'embarque pas `libdav1d.so` (exclu par son CMake). Sans décodeur AV1 matériel, la
  lecture bloque au lieu d'échouer. Parade pour A1 : embarquer `libdav1d.so` (fourni dans le SDK, environ 1 Mo) dans
  `jniLibs`, et déclarer l'AV1 au profil de l'appareil seulement si un décodeur existe, pour que la gateway transcode
  sinon.

**Recommandation : fvp.** Il est le seul à sauter correctement en HLS, il saute plus vite, il est activement
maintenu et embarque des bibliothèques à jour. Ses points faibles (moteur fermé, blocages natifs) sont contenus par
l'interface `MeshPlayer` : media_kit reste branchable si besoin.

**Reste à faire avant de clore A1** :
- Windows : construction et lecture (CI GitHub Actions, puis un vrai PC) ;
- un vrai téléphone Android (décodage matériel, AV1, affichage media_kit) ;
- un fichier 4K avec des images clés toutes les 2 s, pour mesurer le saut sans l'effet du fichier.
