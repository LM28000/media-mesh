"""Garde du réseau privé (app/netwatch.py, identique dans l'agent)."""

import asyncio
import filecmp
from pathlib import Path

import httpx
import pytest

from app import netwatch


def via_tailscale(host):
    return "100.64.0.7"


def via_host_lan(host):
    return "172.18.0.3"  # Tailscale pas encore connecté : la route par défaut (Docker, puis la machine hôte)


def no_route(host):
    raise OSError("Network is unreachable")


def test_private_address_only_through_tailscale(monkeypatch):
    monkeypatch.setenv("MESH_TAILNET_GUARD", "route")
    assert netwatch.blocked("100.64.0.1", route=via_tailscale) is None
    assert netwatch.blocked("100.64.0.1", route=via_host_lan)
    assert netwatch.blocked("[fd7a:115c:a1e0::1]", route=via_host_lan)
    assert netwatch.blocked("100.64.0.1", route=no_route)
    # Hors réseau privé (agent local par le réseau Docker, LAN, nom d'hôte) : jamais retenu.
    for host in ("agent", "172.18.0.3", "192.168.0.75", "gateway.example"):
        assert netwatch.blocked(host, route=no_route) is None


def test_proxy_mode_needs_the_blocking_route(monkeypatch):
    """Tailscale en « espace utilisateur » : on passe par son proxy, à condition que le noyau ne sache pas sortir."""
    monkeypatch.setenv("MESH_TAILNET_GUARD", "proxy")
    assert netwatch.blocked("100.64.0.1", route=no_route) is None  # route « injoignable » posée par le conteneur
    assert netwatch.blocked("100.64.0.1", route=via_host_lan)  # route bloquante absente (agent redémarré)


def test_off_without_the_setting(monkeypatch):
    monkeypatch.delenv("MESH_TAILNET_GUARD", raising=False)
    assert netwatch.blocked("100.64.0.1", route=via_host_lan) is None


def test_guard_raises_a_connection_error(monkeypatch):
    monkeypatch.setenv("MESH_TAILNET_GUARD", "route")
    monkeypatch.setattr(netwatch, "source_for", via_host_lan)
    monkeypatch.setattr(netwatch.blocked, "__defaults__", (via_host_lan,))
    with pytest.raises(httpx.ConnectError):
        asyncio.run(netwatch.guard(httpx.Request("POST", "http://100.64.0.1:8788/agent/v1/enroll")))


def test_source_for_asks_the_kernel():
    assert netwatch.source_for("127.0.0.1") == "127.0.0.1"


def test_same_file_in_agent():
    root = Path(__file__).resolve().parents[2]
    assert filecmp.cmp(root / "gateway/app/netwatch.py", root / "agent/app/netwatch.py", shallow=False)
