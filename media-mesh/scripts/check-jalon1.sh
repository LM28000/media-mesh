#!/usr/bin/env bash
# Vérifie les critères de succès du Jalon 1 sur l'environnement de dev.
set -euo pipefail
GW="${GW:-http://127.0.0.1:18788}"
python3 - "$GW" <<'PY'
import json, sys, time, urllib.request
gw = sys.argv[1]
get = lambda p: json.load(urllib.request.urlopen(gw + p, timeout=5))
ok = True
def check(label, cond):
    global ok
    ok &= bool(cond)
    print(("  ✅ " if cond else "  ❌ ") + label)

for _ in range(60):  # attendre la première synchronisation des deux agents
    nodes = get("/api/v1/nodes")
    if len(nodes) == 2 and all(n["sync_generation"] > 0 for n in nodes):
        break
    time.sleep(2)

print("Nœuds :")
for n in nodes:
    print(f"   - {n['name']}: {n['status']}, {n['sources']} fichiers, génération {n['sync_generation']}")
check("2 agents enregistrés et online", len(nodes) == 2 and all(n["status"] == "online" for n in nodes))
check("les 2 agents ont synchronisé leur inventaire", all(n["sync_generation"] > 0 and n["sources"] > 0 for n in nodes))

titles = {t["title"]: t for t in get("/api/v1/titles")["items"]}
print("Catalogue :")
for t in titles.values():
    extra = f", {t['episodes']} épisodes" if t["kind"] == "series" else ""
    print(f"   - [{t['kind']}] {t['title']} ({t['year']}) : {t['total_sources']} source(s){extra}")
movies = [t for t in titles.values() if t["kind"] == "movie"]
series = [t for t in titles.values() if t["kind"] == "series"]
check("films ET séries présents", movies and series)
bbb = titles.get("Big Buck Bunny")
check("Big Buck Bunny dédupliqué : 1 fiche, 2 sources (2 fichiers différents)", bbb and bbb["total_sources"] == 2)
po = titles.get("Pioneer One")
check("Pioneer One : 1 série, 3 épisodes, S01E02 sur les deux agents", po and po["episodes"] == 3 and po["total_sources"] == 4)
if po:
    d = get(f"/api/v1/titles/{po['id']}")
    e2 = next(e for e in d["seasons"][0]["episodes"] if e["episode"] == 2)
    check("S01E02 : 2 sources sur 2 nœuds", len({s["node_id"] for s in e2["sources"]}) == 2)
sin = titles.get("Sintel")
if sin:
    d = get(f"/api/v1/titles/{sin['id']}")
    s = d["sources"][0]
    check("Sintel : audio AC3 5.1 + sous-titre externe fr détectés",
          any(a["codec"] == "ac3" and a["channels"] == 6 for a in s["audio"])
          and any(x["external"] and x["language"] == "fr" for x in s["subtitles"]))
print("\nJALON 1 :", "VALIDÉ ✅" if ok else "ÉCHEC ❌")
sys.exit(0 if ok else 1)
PY
