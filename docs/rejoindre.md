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

Le script :
1. vérifie Docker ;
2. demande le dossier de tes films, puis de tes séries (montés **en lecture seule**) ;
3. connecte la machine au réseau privé du groupe (il propose d'installer Tailscale s'il manque) ;
4. installe l'agent dans `/opt/media-mesh` et le démarre.

Il se termine par « ✅ … fait partie du réseau ». Tes titres arrivent dans le catalogue au fil de l'analyse.

## Charte

Tu restes **responsable de ce que tu partages**. N'indique que des dossiers dont tu as le droit de partager le
contenu avec les membres : créations personnelles, œuvres libres de droits ou sous licence ouverte, contenus dont
tu détiens les droits de diffusion.

## Au quotidien

```bash
sudo bash rejoindre.sh --mettre-a-jour      # nouvelle version de l'agent
sudo bash rejoindre.sh --desinstaller       # tout retirer (tes fichiers ne sont pas touchés)
cd /opt/media-mesh && docker compose logs agent
```

## Cas particuliers

- **Même réseau local que la gateway** (deux serveurs dans la même maison) : l'administrateur génère une
  invitation `--local` ; pas de réseau privé à installer.
- **Machine déjà connectée à un autre réseau Tailscale** : le script s'arrête sans rien changer (une machine ne
  rejoint qu'un réseau Tailscale à la fois). Voir avec l'administrateur.
- **NAS (Synology, Unraid…) ou Mac** : pas de script ; l'administrateur te donne les réglages pour lancer
  l'image `ghcr.io/<compte>/media-mesh-agent` à la main.
