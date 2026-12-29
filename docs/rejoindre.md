# Rejoindre un réseau Media Mesh (serveur membre)

Pour **un membre** qui veut partager ses films et séries. Tes fichiers restent chez toi.
La même page est en ligne sur le réseau : `https://app.<domaine>/rejoindre/`.

## Il te faut

- un serveur ou PC **Linux** allumé en permanence, avec **Docker** ;
- le **message d'invitation** de l'administrateur (code `mm1.…`, valable 72 h, utilisable une fois) ;
- les dossiers de tes films et de tes séries.

## Installation

Colle sur ton serveur les deux commandes du message :

```bash
curl -fsSL https://app.<domaine>/rejoindre/installer.sh -o rejoindre.sh
sudo bash rejoindre.sh mm1.…
```

Pour ne pas répondre aux questions : `sudo bash rejoindre.sh mm1.… --films /chemin/films --series /chemin/series`.
Sans mise à jour automatique : ajoute `--sans-maj-auto`.

Le script :
1. vérifie Docker ;
2. demande le dossier de tes films, puis de tes séries (montés **en lecture seule**) ;
3. connecte l'agent au réseau privé du groupe avec **son propre Tailscale, dans un conteneur** : rien n'est installé
   sur ta machine, et son éventuel Tailscale n'est pas touché ;
4. installe l'agent dans `/opt/media-mesh` et le démarre ;
5. installe la mise à jour automatique (ci-dessous).

Il se termine par « ✅ … fait partie du réseau ». Tes titres arrivent dans le catalogue au fil de l'analyse.

## Charte

Tu restes **responsable de ce que tu partages**. N'indique que des dossiers dont tu as le droit de partager le
contenu avec les membres : créations personnelles, œuvres libres de droits ou sous licence ouverte, contenus dont
tu détiens les droits de diffusion.

## Mises à jour : automatiques

Rien à faire. Chaque nuit, à une heure tirée au hasard entre 2 h et 6 h, une minuterie systemd
(`media-mesh-agent-maj.timer`) télécharge la dernière version **stable** de l'agent et le redémarre. Si l'agent
mis à jour ne se reconnecte pas à la gateway dans les 3 minutes, elle **remet l'ancienne version** et n'essaie plus
celle-là (elle prendra la suivante). Si la gateway est injoignable ce soir-là, elle remet la mise à jour au lendemain.
Le journal est dans `/opt/media-mesh/maj.log`.

La minuterie lance une copie du script gardée dans `/opt/media-mesh/rejoindre.sh` ; elle ne télécharge jamais de
script, seulement l'image de l'agent publiée par le projet (`ghcr.io/…/media-mesh-agent:stable`).

## Au quotidien

```bash
sudo bash /opt/media-mesh/rejoindre.sh --mettre-a-jour                  # mise à jour tout de suite
sudo bash /opt/media-mesh/rejoindre.sh --mettre-a-jour --sans-maj-auto  # … et couper l'automatique (--maj-auto la remet)
sudo bash /opt/media-mesh/rejoindre.sh --desinstaller                   # tout retirer (tes fichiers ne sont pas touchés)
cd /opt/media-mesh && docker compose logs agent
systemctl list-timers media-mesh-agent-maj.timer                        # prochaine mise à jour
```

Installé avant la mise à jour automatique ? Télécharge le nouveau script et lance-le une fois avec `--mettre-a-jour` :
il installe la minuterie.

## Cas particuliers

- **Même réseau local que la gateway** (deux serveurs dans la même maison) : l'administrateur génère une
  invitation `--local` ; pas de réseau privé à installer.
- **Tailscale sur ta machine** (le tien, celui du travail…), aujourd'hui ou plus tard : aucun conflit. L'agent a son
  propre Tailscale, dans un conteneur qui partage la pile réseau de l'agent : seul ce conteneur rejoint le réseau du
  groupe, il n'ouvre aucun port sur ta machine, et l'agent n'est joignable que par la gateway. Tant que ce Tailscale
  n'est pas connecté, l'agent n'envoie rien vers le réseau privé (sinon une adresse 100.64.x.y pourrait désigner une
  machine de *ton* réseau). S'il redémarre, il se reconnecte seul.
  Si `/dev/net/tun` est absent (certains conteneurs LXC, NAS), ce Tailscale tourne en « espace utilisateur ».
  La mise à jour (automatique ou non) met aussi ce Tailscale à jour ; `--desinstaller` supprime les deux conteneurs.
- **NAS (Synology, Unraid…) ou Mac** : pas de script ; l'administrateur te donne les réglages pour lancer
  l'image `ghcr.io/<compte>/media-mesh-agent:stable` à la main (et pas de mise à jour automatique : Watchtower
  ou équivalent, ou à la main).
- **Sans systemd ou sans sudo** : le script installe l'agent mais pas la minuterie, et le dit. Lance
  `--mettre-a-jour` de temps en temps (même retour arrière en cas d'échec).
