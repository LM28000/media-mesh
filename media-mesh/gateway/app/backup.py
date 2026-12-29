"""Copie cohérente de la base de la gateway, écrite sur la sortie standard.

    docker exec media-mesh-gateway-1 python -m app.backup | gzip > gateway_<date>.sqlite.gz

Utilise l'API de sauvegarde SQLite : la copie est cohérente même si la gateway écrit en même temps
(mode WAL), contrairement à une copie du fichier. Elle est faite en mémoire (pas de fichier
temporaire dans le conteneur), vérifiée (integrity_check), puis écrite d'un bloc : en cas d'échec,
rien n'est écrit et le code de sortie est non nul.

Restauration : gunzip, arrêter la gateway, remplacer /data/gateway.db (et supprimer -wal/-shm).
"""

from __future__ import annotations

import os
import sqlite3
import sys


def snapshot(db_path: str) -> bytes:
    if not os.path.exists(db_path):
        raise FileNotFoundError(db_path)
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
        ok = mem.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"copie incohérente : {ok}")
        return mem.serialize()
    finally:
        src.close()
        mem.close()


def main() -> int:
    if sys.stdout.isatty():
        print("Redirige la sortie vers un fichier (… | gzip > sauvegarde.sqlite.gz).", file=sys.stderr)
        return 2
    try:
        data = snapshot(os.environ.get("MESH_DB_PATH", "/data/gateway.db"))
    except Exception as e:  # message court pour le journal de la sauvegarde nocturne
        print(f"sauvegarde impossible : {e}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
