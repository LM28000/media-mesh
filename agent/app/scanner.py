"""Parcours des bibliothèques : fichiers vidéo, sous-titres externes, NFO, ffprobe (avec cache)."""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from .config import Library
from .parse import (
    SUBTITLE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    Parsed,
    is_sample,
    parse_path,
    subtitle_language,
    tmdb_id_from_nfo,
)
from .probe import ProbeError, ffprobe, quick_hash, summarize
from .sources import source_id
from .state import State

log = logging.getLogger("mesh.scanner")
SKIP_DIRS = {"@eaDir", "#recycle", "$RECYCLE.BIN", "lost+found", "extras", "featurettes", "trailers"}
EXTERNAL_SUB_IDX_BASE = 1000


def external_subtitle_files(stem: str, filenames) -> list[str]:
    """Sous-titres posés à côté d'une vidéo (« Film.fr.srt » pour « Film.mkv »), dans un ordre stable :
    le n-ième reçoit l'index EXTERNAL_SUB_IDX_BASE + n (scan) et se retrouve ainsi (route de l'agent)."""
    subs = [f for f in filenames if PurePosixPath(f).suffix.lower() in SUBTITLE_EXTENSIONS]
    return sorted(s for s in subs if s.startswith(stem + ".") or s == stem + PurePosixPath(s).suffix)


class ScanAborted(Exception):
    """Une bibliothèque est absente ou vide : on ne synchronise pas (disque démonté ?)."""


def _read_nfo_tmdb(path: Path) -> int | None:
    try:
        return tmdb_id_from_nfo(path.read_text(errors="ignore")[:200_000])
    except OSError:
        return None


def _nfo_tmdb_id(lib_root: Path, rel_parts: tuple[str, ...], abs_path: Path, parsed: Parsed) -> int | None:
    if parsed.kind == "movie":
        for candidate in (abs_path.with_suffix(".nfo"), abs_path.parent / "movie.nfo"):
            if candidate.is_file():
                return _read_nfo_tmdb(candidate)
        return None
    if len(rel_parts) >= 2:
        show_nfo = lib_root / rel_parts[0] / "tvshow.nfo"
        if show_nfo.is_file():
            return _read_nfo_tmdb(show_nfo)
    return None


def _check_root(lib: Library) -> Path:
    root = Path(lib.path)
    if not root.is_dir():
        raise ScanAborted(f"bibliothèque {lib.label!r} introuvable : {lib.path}")
    if not any(root.iterdir()):
        raise ScanAborted(f"bibliothèque {lib.label!r} vide : {lib.path} (disque non monté ?)")
    return root


def _probe_one(task: dict) -> dict | None:
    try:
        summary = summarize(ffprobe(task["abs_path"]), Path(task["abs_path"]).suffix)
        return {**task, "summary": summary, "quick_hash": quick_hash(task["abs_path"], task["size_bytes"])}
    except (ProbeError, OSError, json.JSONDecodeError) as exc:
        log.warning("fichier ignoré (analyse impossible) %s : %s", task["rel_path"], exc)
        return None


def scan(libraries: tuple[Library, ...], state: State, node_id: str, probe_workers: int = 4) -> list[dict]:
    """Scan complet. Renvoie les enregistrements prêts à envoyer à la gateway et met à jour l'index local."""
    roots = {lib.label: _check_root(lib) for lib in libraries}
    ready: list[dict] = []
    to_probe: list[dict] = []
    reused = 0

    for lib in libraries:
        root = roots[lib.label]
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d.lower() not in {s.lower() for s in SKIP_DIRS})
            subs = [f for f in filenames if PurePosixPath(f).suffix.lower() in SUBTITLE_EXTENSIONS]
            for fn in sorted(filenames):
                if fn.startswith(".") or PurePosixPath(fn).suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                abs_path = Path(dirpath) / fn
                try:
                    st = abs_path.stat()
                except OSError as exc:
                    log.warning("fichier illisible %s : %s", abs_path, exc)
                    continue
                if is_sample(fn, st.st_size):
                    continue
                rel_parts = abs_path.relative_to(root).parts
                parsed = parse_path(rel_parts, lib.kind)
                if parsed is None:
                    log.warning("nom non reconnu, fichier ignoré : %s/%s", lib.label, "/".join(rel_parts))
                    continue
                tmdb_id = _nfo_tmdb_id(root, rel_parts, abs_path, parsed)
                if tmdb_id:
                    parsed = Parsed(parsed.kind, parsed.title, parsed.year, parsed.season, parsed.episode, tmdb_id)
                rel_path = f"{lib.label}/{'/'.join(rel_parts)}"
                stem = abs_path.stem
                external = []
                for n, sub in enumerate(external_subtitle_files(stem, subs)):
                    lang, forced = subtitle_language(stem, sub)
                    sub_rel = str(PurePosixPath(rel_path).parent / sub)
                    external.append(
                        {
                            "kind": "subtitle",
                            "idx": EXTERNAL_SUB_IDX_BASE + n,
                            "codec": PurePosixPath(sub).suffix.lower().lstrip(".").replace("srt", "subrip"),
                            "language": lang,
                            "is_forced": forced,
                            "external_rel_path": sub_rel,
                        }
                    )
                task = {
                    "rel_path": rel_path,
                    "source_id": source_id(node_id, rel_path),
                    "abs_path": str(abs_path),
                    "size_bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                    "parsed": parsed,
                    "external": external,
                }
                cached = state.cached_file(rel_path)
                if cached and cached["size_bytes"] == st.st_size and cached["mtime"] == int(st.st_mtime):
                    ready.append(
                        {
                            **task,
                            "summary": json.loads(cached["summary"]),
                            "quick_hash": cached["quick_hash"],
                            "sha256": cached["sha256"],
                        }
                    )
                    reused += 1
                else:
                    to_probe.append(task)

    if to_probe:
        with ThreadPoolExecutor(max_workers=max(1, probe_workers)) as pool:
            ready.extend(r for r in pool.map(_probe_one, to_probe) if r is not None)

    state.replace_index(ready)
    log.info("scan terminé : %d fichiers (%d analysés, %d depuis le cache)", len(ready), len(ready) - reused, reused)
    return [to_gateway_record(r) for r in ready]


def to_gateway_record(r: dict) -> dict:
    summary = dict(r["summary"])
    tracks = summary.pop("tracks", []) + r["external"]
    return {
        "rel_path": r["rel_path"],
        "size_bytes": r["size_bytes"],
        "mtime": r["mtime"],
        "quick_hash": r["quick_hash"],
        "sha256": r.get("sha256"),
        **summary,
        "tracks": tracks,
        "parsed": r["parsed"].as_dict(),
    }
