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

Le script :
1. vérifie Docker ;
2. demande le dossier de tes films, puis de tes séries (montés **en lecture seule**) ;
3. connecte l'agent au réseau privé du groupe : il propose d'installer Tailscale s'il manque ; si ta machine est
   **déjà** sur un autre réseau Tailscale, il n'y touche pas et donne à l'agent son propre Tailscale, dans un conteneur ;
4. installe l'agent dans `/opt/media-mesh` et le démarre.

Il se termine par « ✅ … fait partie du réseau ». Tes titres arrivent dans le catalogue au fil de l'analyse.

## Charte

Tu restes **responsable de ce que tu partages**. N'indique que des dossiers dont tu as le droit de partager le
contenu avec les membres : créations personnelles, œuvres libres de droits ou sous licence ouverte, contenus dont
tu détiens les droits de diffusion.

## Au quotidien

```bash
sudo bash rejoindre.sh --mettre-a-jour      # nouvelle version de l'agent (et de son Tailscale)
sudo bash rejoindre.sh --desinstaller       # tout retirer (tes fichiers ne sont pas touchés)
cd /opt/media-mesh && docker compose logs agent
```

## Cas particuliers

- **Même réseau local que la gateway** (deux serveurs dans la même maison) : l'administrateur génère une
  invitation `--local` ; pas de réseau privé à installer.
- **Machine déjà connectée à un autre réseau Tailscale** (le tien, celui du travail…) : rien à faire de spécial.
  Le Tailscale de ta machine n'est pas modifié ; l'agent rejoint le réseau du groupe avec un Tailscale séparé, dans un
  conteneur, et partage sa pile réseau : il n'ouvre aucun port sur ta machine et n'est joignable que par la gateway.
  Si `/dev/net/tun` est absent (certains conteneurs LXC, NAS), ce Tailscale tourne en « espace utilisateur ».
  `--mettre-a-jour` met aussi ce Tailscale à jour ; `--desinstaller` supprime les deux conteneurs.
- **NAS (Synology, Unraid…) ou Mac** : pas de script ; l'administrateur te donne les réglages pour lancer
  l'image `ghcr.io/<compte>/media-mesh-agent` à la main.
