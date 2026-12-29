#!/usr/bin/env python3
"""Jalon 2 : présence, bascule et résilience de la gateway (scénario réel sur docker compose).

1. Les deux agents sont online (sonde gateway -> agent comprise).
2. Arrêt d'agent-1 : offline en moins de 60 s ; les œuvres présentes sur les deux agents restent
   disponibles, celles présentes seulement sur agent-1 deviennent indisponibles.
3. Redémarrage d'agent-1 : de nouveau online, catalogue complet.
4. Coupure de la gateway (40 s) : les agents patientent puis se reconnectent seuls.
5. Perte totale de la base de la gateway : le catalogue est reconstruit à partir des agents.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

GW = os.environ.get("GW", "http://127.0.0.1:18788")
COMPOSE = ["docker", "compose", "-f", os.path.join(os.path.dirname(__file__), "..", "docker-compose.dev.yml")]
results: list[bool] = []


def get(path: str):
    with urllib.request.urlopen(GW + path, timeout=5) as r:
        return json.load(r)


def compose(*args: str) -> None:
    subprocess.run([*COMPOSE, *args], check=True, capture_output=True)


def check(label: str, cond: bool) -> None:
    results.append(bool(cond))
    print(("  ✅ " if cond else "  ❌ ") + label, flush=True)


def wait_for(predicate, timeout: float, step: float = 1.0):
    """Renvoie le temps écoulé quand predicate() est vrai, ou None si le délai expire."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            if predicate():
                return time.monotonic() - start
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        time.sleep(step)
    return None


def nodes() -> dict[str, dict]:
    return {n["name"]: n for n in get("/api/v1/nodes")}


def titles() -> dict[str, dict]:
    return {t["title"]: t for t in get("/api/v1/titles")["items"]}


def episodes(title_id: str) -> dict[int, dict]:
    d = get(f"/api/v1/titles/{title_id}")
    return {e["episode"]: e for s in d["seasons"] for e in s["episodes"]}


def all_online() -> bool:
    n = nodes()
    return len(n) == 2 and all(x["status"] == "online" for x in n.values())


def catalog_complete() -> bool:
    t = titles()
    return len(t) == 4 and t.get("Big Buck Bunny", {}).get("total_sources") == 2


print("1. État initial")
check("2 agents online (heartbeat + sonde)", wait_for(all_online, 60) is not None)
check("catalogue complet (4 œuvres)", wait_for(catalog_complete, 30) is not None)

print("2. Arrêt d'agent-1")
compose("stop", "agent-1")
elapsed = wait_for(lambda: nodes()["Agent Un"]["status"] == "offline", 90)
check(f"Agent Un offline en moins de 60 s ({elapsed:.0f} s)" if elapsed else "Agent Un offline", elapsed is not None and elapsed < 60)
t = titles()
check("Big Buck Bunny (sur les 2 agents) reste disponible", t["Big Buck Bunny"]["available"] and t["Big Buck Bunny"]["available_sources"] == 1)
check("Tears of Steel (agent-2 seul) reste disponible", t["Tears of Steel"]["available"])
check("Sintel (agent-1 seul) est indisponible", not t["Sintel"]["available"])
eps = episodes(t["Pioneer One"]["id"])
check("Pioneer One : E01 indisponible, E02 (2 agents) et E03 disponibles",
      not eps[1]["available"] and eps[2]["available"] and eps[3]["available"])
check("filtre available=true : Sintel exclu",
      "Sintel" not in {x["title"] for x in get("/api/v1/titles?available=true")["items"]})

print("3. Redémarrage d'agent-1")
compose("start", "agent-1")
elapsed = wait_for(all_online, 60)
check(f"Agent Un de nouveau online ({elapsed:.0f} s)" if elapsed else "Agent Un de nouveau online", elapsed is not None)
check("Sintel de nouveau disponible", titles()["Sintel"]["available"])

print("4. Coupure de la gateway pendant 40 s")
compose("stop", "gateway")
time.sleep(40)
compose("start", "gateway")
elapsed = wait_for(all_online, 120)
check(f"les agents se reconnectent seuls ({elapsed:.0f} s après le retour)" if elapsed else "reconnexion des agents", elapsed is not None)
check("catalogue intact", catalog_complete())

print("5. Perte totale de la base de la gateway")
compose("rm", "-sf", "gateway")
subprocess.run(["docker", "volume", "rm", "media-mesh-dev_gateway-data"], check=True, capture_output=True)
compose("up", "-d", "gateway")
elapsed = wait_for(lambda: all_online() and catalog_complete(), 180)
check(f"catalogue reconstruit depuis les agents ({elapsed:.0f} s)" if elapsed else "catalogue reconstruit", elapsed is not None)
if elapsed:
    n = nodes()
    check("les nœuds gardent leur identité et leur nom", set(n) == {"Agent Un", "Agent Deux"})

print("\nJALON 2 :", "VALIDÉ ✅" if all(results) else "ÉCHEC ❌")
sys.exit(0 if all(results) else 1)
