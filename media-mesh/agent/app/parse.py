"""Extraction titre / année / saison / épisode à partir des chemins de fichiers.

Conventions reconnues :
  Films  : « Titre (Année)/Titre (Année).mkv », « Titre.Année.1080p.x264.mkv »
  Séries : « Série (Année)/Season 01/Série - S01E02.mkv », « Série.S01E02.mkv », « Série 1x02.mkv »
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg"}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt"}

EPISODE_RE = re.compile(r"(?<![a-z0-9])s(\d{1,2})[ ._-]?e(\d{1,3})", re.IGNORECASE)
EPISODE_ALT_RE = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?!\d)", re.IGNORECASE)
SEASON_DIR_RE = re.compile(r"^(season|saison|s)\s*\d{1,2}$", re.IGNORECASE)
PAREN_YEAR_RE = re.compile(r"[\(\[]((?:19|20)\d{2})[\)\]]")
YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
QUALITY_RE = re.compile(
    r"(?<![a-z0-9])(2160p|1080p|1080i|720p|576p|480p|4k|uhd|bluray|blu-ray|bdrip|brrip|web-?dl|webrip|hdtv|dvdrip|"
    r"remux|x26[45]|h\.?26[45]|hevc|avc|10bit|hdr10?|multi|vff|vfq|vostfr|truefrench|french|proper|repack)(?![a-z0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Parsed:
    kind: str  # 'movie' | 'episode'
    title: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    tmdb_id: int | None = None

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def _spaces(text: str) -> str:
    # Noms « scène » (Titre.De.Film.2008) : les points et soulignés servent de séparateurs.
    if " " not in text.strip():
        text = re.sub(r"[._]", " ", text)
    return text.replace("_", " ")


def clean_title(text: str) -> str:
    text = re.sub(r"\s+", " ", text)
    return text.strip(" -._[](){}")


def split_title_year(name: str) -> tuple[str, int | None]:
    """« Blade Runner 2049 (2017) » -> (« Blade Runner 2049 », 2017) ; « 1917 » -> (« 1917 », None)."""
    work = _spaces(name)
    m = PAREN_YEAR_RE.search(work)
    if m and m.start() > 0:
        return clean_title(work[: m.start()]), int(m.group(1))
    # Sinon : la dernière année qui n'est pas en tête (le titre peut contenir une année : « 2001 », « 1917 »).
    candidates = [m for m in YEAR_RE.finditer(work) if m.start() > 0]
    if candidates:
        m = candidates[-1]
        return clean_title(work[: m.start()]), int(m.group(1))
    q = QUALITY_RE.search(work)
    if q and q.start() > 0:
        work = work[: q.start()]
    return clean_title(work), None


def is_sample(filename: str, size_bytes: int) -> bool:
    return "sample" in filename.lower() and size_bytes < 300 * 1024 * 1024


def parse_path(rel_parts: list[str] | tuple[str, ...], library_kind: str) -> Parsed | None:
    """rel_parts : chemin relatif à la racine de la bibliothèque, découpé. library_kind : movie | series | auto."""
    if not rel_parts:
        return None
    stem = PurePosixPath(rel_parts[-1]).stem

    if library_kind in ("series", "auto"):
        m = EPISODE_RE.search(stem) or EPISODE_ALT_RE.search(stem)
        if m:
            show_source = rel_parts[0] if len(rel_parts) >= 2 and not SEASON_DIR_RE.match(rel_parts[0]) else stem[: m.start()]
            title, year = split_title_year(show_source)
            if not title:
                return None
            return Parsed("episode", title, year, int(m.group(1)), int(m.group(2)))
        if library_kind == "series":
            return None

    title, year = split_title_year(stem)
    if year is None and len(rel_parts) >= 2:
        folder_title, folder_year = split_title_year(rel_parts[-2])
        if folder_year:
            title, year = folder_title, folder_year
    if not title:
        return None
    return Parsed("movie", title, year)


NFO_TMDB_RE = re.compile(
    r"<tmdbid>\s*(\d+)\s*</tmdbid>|<uniqueid[^>]*type=\"tmdb\"[^>]*>\s*(\d+)\s*</uniqueid>", re.IGNORECASE
)


def tmdb_id_from_nfo(text: str) -> int | None:
    m = NFO_TMDB_RE.search(text)
    if not m:
        return None
    return int(m.group(1) or m.group(2))


SUB_LANG_RE = re.compile(r"^[a-z]{2,3}(-[a-z]{2})?$", re.IGNORECASE)


def subtitle_language(video_stem: str, sub_filename: str) -> tuple[str | None, bool]:
    """« Film.fr.forced.srt » pour la vidéo « Film » -> ('fr', True)."""
    rest = PurePosixPath(sub_filename).stem[len(video_stem) :].strip(". _-")
    tokens = [t for t in re.split(r"[._ -]+", rest.lower()) if t]
    forced = "forced" in tokens
    lang = next((t for t in tokens if SUB_LANG_RE.match(t) and t not in {"forced", "sdh", "cc"}), None)
    return lang, forced
