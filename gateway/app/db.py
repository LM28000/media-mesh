"""SQLite (WAL) : schéma, connexions et transactions."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager

from .config import get_settings

SCHEMA_VERSION = 6

# Migrations appliquées dans l'ordre au-dessus du schéma de base (version 1).
MIGRATIONS: dict[int, str] = {
    2: """
    ALTER TABLE nodes ADD COLUMN probe_failures INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE nodes ADD COLUMN last_probe_at INTEGER;
    """,
    3: """
    ALTER TABLE playback_sessions ADD COLUMN player TEXT NOT NULL DEFAULT 'web';
    ALTER TABLE playback_sessions ADD COLUMN item_id TEXT;
    -- Titres d'épisodes génériques (« Épisode 3 ») récupérés avant le repli sur l'anglais : à refaire.
    UPDATE items SET episode_title = NULL WHERE episode_title LIKE 'Épisode %' OR episode_title LIKE 'Episode %';
    UPDATE titles SET tmdb_checked_at = NULL WHERE kind = 'series' AND tmdb_id IS NOT NULL;
    """,
    4: """
    ALTER TABLE playback_sessions ADD COLUMN profile TEXT;
    CREATE INDEX ix_sessions_active ON playback_sessions(last_activity) WHERE ended_at IS NULL;
    """,
    5: """
    CREATE TABLE web_sessions (
        id_hash     TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at  INTEGER NOT NULL,
        expires_at  INTEGER NOT NULL,
        last_seen   INTEGER NOT NULL
    );
    CREATE INDEX ix_web_sessions_user ON web_sessions(user_id);
    ALTER TABLE users ADD COLUMN email TEXT;
    ALTER TABLE users ADD COLUMN last_login_at INTEGER;
    """,
    6: """
    -- Applications (téléphone, ordinateur, TV) : un jeton opaque par appareil, révocable.
    CREATE TABLE devices (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash  TEXT UNIQUE NOT NULL,
        name        TEXT NOT NULL,
        platform    TEXT NOT NULL,
        app_version TEXT,
        created_at  INTEGER NOT NULL,
        last_seen   INTEGER NOT NULL,
        expires_at  INTEGER NOT NULL
    );
    CREATE INDEX ix_devices_user ON devices(user_id);
    -- Code à usage unique rendu à l'app après la connexion Authentik (échangé avec le vérificateur PKCE).
    CREATE TABLE app_auth_codes (
        code_hash   TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        challenge   TEXT NOT NULL,
        name        TEXT NOT NULL,
        platform    TEXT NOT NULL,
        expires_at  INTEGER NOT NULL
    );
    -- Connexion d'une TV par code affiché (validé depuis un appareil déjà connecté).
    CREATE TABLE device_codes (
        device_code_hash TEXT PRIMARY KEY,
        user_code        TEXT UNIQUE NOT NULL,
        name             TEXT NOT NULL,
        platform         TEXT NOT NULL,
        user_id          TEXT REFERENCES users(id) ON DELETE CASCADE,
        expires_at       INTEGER NOT NULL,
        last_poll        INTEGER NOT NULL DEFAULT 0
    );
    -- Piste audio choisie (remux / transcodage), pour recréer la session HLS à l'identique.
    ALTER TABLE playback_sessions ADD COLUMN audio_index INTEGER;
    -- Image de fond (TMDB) pour l'en-tête des apps : on repasse sur les œuvres déjà reconnues pour la récupérer.
    ALTER TABLE titles ADD COLUMN backdrop_path TEXT;
    UPDATE titles SET tmdb_checked_at = NULL WHERE tmdb_id IS NOT NULL;
    """,
}

SCHEMA = """
CREATE TABLE users (
    id            TEXT PRIMARY KEY,
    oidc_sub      TEXT UNIQUE NOT NULL,
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
    disabled      INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL
);

-- Le secret d'un nœud n'est PAS stocké : il est dérivé de la clé maître (auth.node_secret).
CREATE TABLE nodes (
    id                    TEXT PRIMARY KEY,
    name                  TEXT NOT NULL,
    owner_user_id         TEXT REFERENCES users(id),
    overlay_host          TEXT,
    api_port              INTEGER NOT NULL DEFAULT 8787,
    status                TEXT NOT NULL DEFAULT 'offline' CHECK (status IN ('online', 'degraded', 'offline')),
    last_heartbeat        INTEGER,
    agent_version         TEXT,
    max_transcode_slots   INTEGER NOT NULL DEFAULT 1,
    active_transcodes     INTEGER NOT NULL DEFAULT 0,
    cpu_load              REAL,
    scan_state            TEXT,
    upload_mbps           INTEGER,
    enabled               INTEGER NOT NULL DEFAULT 1,
    sync_generation       INTEGER NOT NULL DEFAULT 0,
    sync_open_generation  INTEGER,
    last_sync_at          INTEGER,
    created_at            INTEGER NOT NULL
);
CREATE INDEX ix_nodes_status ON nodes(status);

CREATE TABLE join_tokens (
    token_hash  TEXT PRIMARY KEY,
    label       TEXT,
    max_uses    INTEGER,
    uses        INTEGER NOT NULL DEFAULT 0,
    expires_at  INTEGER,
    created_at  INTEGER NOT NULL
);

CREATE TABLE titles (
    id               TEXT PRIMARY KEY,
    kind             TEXT NOT NULL CHECK (kind IN ('movie', 'series')),
    tmdb_id          INTEGER,
    title            TEXT NOT NULL,
    original_title   TEXT,
    year             INTEGER,
    overview         TEXT,
    poster_path      TEXT,
    search_text      TEXT NOT NULL,
    tmdb_checked_at  INTEGER,
    created_at       INTEGER NOT NULL
);
CREATE UNIQUE INDEX ux_titles_tmdb ON titles(kind, tmdb_id) WHERE tmdb_id IS NOT NULL;

-- Clés de rapprochement (kind|titre normalisé|année) -> œuvre. Une œuvre peut en avoir plusieurs.
CREATE TABLE title_aliases (
    match_key  TEXT PRIMARY KEY,
    title_id   TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE
);
CREATE INDEX ix_aliases_title ON title_aliases(title_id);

CREATE TABLE items (
    id              TEXT PRIMARY KEY,
    title_id        TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    season_number   INTEGER,
    episode_number  INTEGER,
    episode_title   TEXT,
    duration_sec    INTEGER
);
CREATE UNIQUE INDEX ux_items ON items(title_id, IFNULL(season_number, -1), IFNULL(episode_number, -1));

CREATE TABLE sources (
    id             TEXT PRIMARY KEY,
    item_id        TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    node_id        TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    rel_path       TEXT NOT NULL,
    size_bytes     INTEGER NOT NULL,
    mtime          INTEGER NOT NULL,
    quick_hash     TEXT NOT NULL,
    sha256         TEXT,
    container      TEXT,
    video_codec    TEXT,
    video_profile  TEXT,
    bit_depth      INTEGER,
    width          INTEGER,
    height         INTEGER,
    hdr            TEXT,
    bitrate_kbps   INTEGER,
    duration_sec   INTEGER,
    present        INTEGER NOT NULL DEFAULT 1,
    last_seen_gen  INTEGER NOT NULL,
    UNIQUE (node_id, rel_path)
);
CREATE INDEX ix_sources_item ON sources(item_id) WHERE present = 1;

CREATE TABLE source_tracks (
    source_id          TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind               TEXT NOT NULL CHECK (kind IN ('audio', 'subtitle')),
    idx                INTEGER NOT NULL,
    codec              TEXT,
    language           TEXT,
    channels           INTEGER,
    is_default         INTEGER NOT NULL DEFAULT 0,
    is_forced          INTEGER NOT NULL DEFAULT 0,
    external_rel_path  TEXT,
    PRIMARY KEY (source_id, kind, idx)
);

CREATE TABLE playback_sessions (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    source_id      TEXT NOT NULL REFERENCES sources(id),
    mode           TEXT NOT NULL CHECK (mode IN ('direct', 'remux', 'transcode', 'download')),
    est_kbps       INTEGER NOT NULL,
    started_at     INTEGER NOT NULL,
    last_activity  INTEGER NOT NULL,
    ended_at       INTEGER
);

CREATE TABLE watch_progress (
    user_id       TEXT NOT NULL REFERENCES users(id),
    item_id       TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    position_sec  INTEGER NOT NULL,
    completed     INTEGER NOT NULL DEFAULT 0,
    updated_at    INTEGER NOT NULL,
    PRIMARY KEY (user_id, item_id)
);
"""


def now() -> int:
    return int(time.time())


def connect(path: str | None = None) -> sqlite3.Connection:
    # isolation_level=None : autocommit, les transactions sont explicites (voir transaction()).
    conn = sqlite3.connect(path or get_settings().db_path, timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def init_db(path: str | None = None) -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"Base en version {version}, plus récente que le code ({SCHEMA_VERSION})")
        if version == 0:
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA user_version = 1")
            version = 1
        for target in range(version + 1, SCHEMA_VERSION + 1):
            conn.executescript(f"BEGIN; {MIGRATIONS[target]} PRAGMA user_version = {target}; COMMIT;")
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """Dépendance FastAPI : une connexion par requête."""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
