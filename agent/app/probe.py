"""ffprobe, empreinte rapide et résumé technique d'un fichier vidéo."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess

QUICK_HASH_CHUNK = 64 * 1024

CONTAINERS = {".mkv": "mkv", ".mp4": "mp4", ".m4v": "mp4", ".avi": "avi", ".mov": "mov", ".ts": "mpegts",
              ".m2ts": "mpegts", ".webm": "webm", ".wmv": "asf", ".mpg": "mpeg", ".mpeg": "mpeg"}


class ProbeError(Exception):
    pass


def quick_hash(path: str, size: int) -> str:
    """BLAKE2b(taille + 64 premiers Kio + 64 derniers Kio) : instantané, même sur des disques lents."""
    h = hashlib.blake2b(digest_size=16)
    h.update(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(QUICK_HASH_CHUNK))
        if size > QUICK_HASH_CHUNK:
            f.seek(max(size - QUICK_HASH_CHUNK, QUICK_HASH_CHUNK))
            h.update(f.read(QUICK_HASH_CHUNK))
    return h.hexdigest()


def ffprobe(path: str, timeout: int = 60) -> dict:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True,
            timeout=timeout,
            check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ProbeError(f"ffprobe a échoué sur {path}: {exc}") from exc
    return json.loads(out.stdout)


def _int(value) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _hdr(stream: dict) -> str | None:
    if any(sd.get("side_data_type", "").startswith("DOVI") for sd in stream.get("side_data_list", [])):
        return "dv"
    transfer = stream.get("color_transfer")
    if transfer == "smpte2084":
        return "hdr10"
    if transfer == "arib-std-b67":
        return "hlg"
    return None


def _bit_depth(stream: dict) -> int | None:
    raw = _int(stream.get("bits_per_raw_sample"))
    if raw:
        return raw
    pix = stream.get("pix_fmt") or ""
    if "12" in pix:
        return 12
    if "10" in pix:
        return 10
    return 8 if pix else None


def summarize(probe: dict, ext: str) -> dict:
    """Résumé technique + pistes internes, au format attendu par la gateway."""
    fmt = probe.get("format", {})
    streams = probe.get("streams", [])
    video = next(
        (s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")),
        None,
    )
    tracks = []
    for s in streams:
        kind = s.get("codec_type")
        if kind not in ("audio", "subtitle"):
            continue
        disp = s.get("disposition", {})
        tracks.append(
            {
                "kind": kind,
                "idx": s.get("index"),
                "codec": s.get("codec_name"),
                "language": (s.get("tags") or {}).get("language"),
                "channels": s.get("channels") if kind == "audio" else None,
                "is_default": bool(disp.get("default")),
                "is_forced": bool(disp.get("forced")),
            }
        )
    bitrate = _int(fmt.get("bit_rate"))
    return {
        "container": CONTAINERS.get(ext.lower(), ext.lower().lstrip(".")),
        "video_codec": video.get("codec_name") if video else None,
        "video_profile": video.get("profile") if video else None,
        "bit_depth": _bit_depth(video) if video else None,
        "width": video.get("width") if video else None,
        "height": video.get("height") if video else None,
        "hdr": _hdr(video) if video else None,
        "bitrate_kbps": bitrate // 1000 if bitrate else None,
        "duration_sec": _int(fmt.get("duration")),
        "tracks": tracks,
    }


def file_signature(path: str) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_size, int(st.st_mtime)
