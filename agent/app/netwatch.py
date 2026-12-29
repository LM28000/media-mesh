"""Garde du réseau privé : aucune requête vers une adresse du réseau privé si elle risque de sortir hors de lui.

Le Tailscale de ce service tourne dans un conteneur à part, dans la même pile réseau. Tant qu'il n'est pas connecté
(démarrage, redémarrage), une requête vers 100.64.x.y partirait par la route par défaut, vers le réseau de la
machine hôte, où cette adresse peut être une tout autre machine (le Tailscale personnel du membre, par exemple),
avec le jeton d'enrôlement ou une requête signée. On demande au noyau comment il joindrait l'adresse (une socket UDP
« connectée » n'envoie rien) :

- MESH_TAILNET_GUARD=route (Tailscale avec interface tailscale0) : la source choisie doit être dans le réseau privé ;
- MESH_TAILNET_GUARD=proxy (Tailscale en « espace utilisateur », requêtes par son proxy HTTP) : le noyau doit
  répondre « injoignable », preuve que la route bloquante posée par le conteneur Tailscale est en place, et que
  le proxy ne peut pas, faute de connexion, laisser sortir la requête par la route par défaut.

Sinon, la requête échoue comme une erreur de connexion et l'appelant réessaie plus tard.
Même fichier dans la gateway et dans l'agent.
"""

from __future__ import annotations

import ipaddress
import os
import socket

import httpx

TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def in_tailnet(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return any(ip in net for net in TAILNET_NETS)


def source_for(host: str) -> str:
    """Adresse source que le noyau choisirait pour joindre host (aucun paquet envoyé)."""
    host = host.strip("[]")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.connect((host, 9))
        return s.getsockname()[0]


def blocked(host: str, route=source_for) -> str | None:
    """Raison du refus, ou None si la requête peut partir."""
    mode = os.environ.get("MESH_TAILNET_GUARD", "")
    if mode not in ("route", "proxy") or not in_tailnet(host):
        return None
    try:
        src = route(host)
    except OSError:
        src = None
    if mode == "route" and src and in_tailnet(src):
        return None
    if mode == "proxy" and src is None:
        return None
    return f"réseau privé pas prêt : {host} risque de sortir hors de Tailscale (source {src or 'aucune route'}), requête retenue"


async def guard(request: httpx.Request) -> None:
    """Crochet « request » d'un httpx.AsyncClient."""
    reason = blocked(request.url.host)
    if reason:
        raise httpx.ConnectError(reason, request=request)
