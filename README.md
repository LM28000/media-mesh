# Media Mesh

Un seul catalogue, sans doublons, pour les films et séries de plusieurs serveurs personnels.
Chacun garde ses fichiers chez lui ; les membres regardent tout depuis un navigateur (ou VLC),
avec une seule connexion.

```
            ┌──────────── Gateway (serveur hôte) ────────────┐
Navigateur ─┤ catalogue · comptes · choix de la source · flux ├─ réseau privé ─┬─ Agent (toi)
            └─────────────────────────────────────────────────┘                ├─ Agent (Paul)
                                                                               └─ Agent (Marie)
```

## Qui fait quoi

| Tu es… | Guide | En résumé |
|---|---|---|
| **Membre** : tu ajoutes ton serveur | [`docs/rejoindre.md`](docs/rejoindre.md) | 2 commandes reçues de l'administrateur |
| **Hôte** : tu installes la gateway | [`docs/heberger.md`](docs/heberger.md) | réseau privé, adresses, connexion, puis `./mesh configurer && ./mesh demarrer` |
| **Administrateur** au quotidien | [`docs/exploitation.md`](docs/exploitation.md) | `./mesh etat`, `inviter`, `retirer`, `sauvegarder` |
| **Développeur** | [`docs/developpement.md`](docs/developpement.md) | stack de dev, tests, API |

Spécification et feuille de route : [`docs/specification.md`](docs/specification.md). Application de lecture (proposition) : [`docs/app-architecture.md`](docs/app-architecture.md).

## Charte

Chaque membre reste responsable de ce qu'il partage. Seuls des contenus que l'on a le droit de diffuser aux
membres sont indexés : créations personnelles, œuvres libres de droits ou sous licence ouverte, contenus dont on
détient les droits de diffusion. Media Mesh ne s'intègre à aucun outil d'acquisition de contenu.
