"""Point d'entrée de la gateway Media Mesh."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from pydantic import BaseModel, Field

from . import agents, catalog, metadata, playback, presence, stream, sync
from .auth import hash_token, require_admin
from .db import connect, init_db, now

__version__ = "0.4.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


class MaskStreamTokens(logging.Filter):
    """Les jetons de lecture sont dans le chemin des URL : on les masque dans les journaux d'accès."""

    PATTERN = re.compile(r"/s/[^/\s]+/")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self.PATTERN.sub("/s/***/", a) if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(MaskStreamTokens())


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    sync.bootstrap_join_tokens()
    agents.start()
    tasks = [
        asyncio.create_task(presence.presence_loop()),
        asyncio.create_task(presence.probe_loop()),
        asyncio.create_task(metadata.enrichment_loop()),
        asyncio.create_task(playback.session_reaper_loop()),
    ]
    yield
    for t in tasks:
        t.cancel()
    await agents.stop()


app = FastAPI(title="Media Mesh Gateway", version=__version__, lifespan=lifespan)
app.include_router(sync.router)
app.include_router(catalog.router)
app.include_router(playback.router)
app.include_router(stream.router)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    return {"status": "ok", "version": __version__}


class JoinTokenIn(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    ttl_hours: int = Field(default=72, ge=1, le=24 * 30)


@app.post("/api/v1/admin/join-tokens", dependencies=[Depends(require_admin)], tags=["admin"])
def create_join_token(body: JoinTokenIn) -> dict:
    """Crée un jeton d'enrôlement à usage unique, à transmettre au membre qui installe un agent."""
    token = secrets.token_urlsafe(24)
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO join_tokens(token_hash, label, max_uses, expires_at, created_at) VALUES (?, ?, 1, ?, ?)",
            (hash_token(token), body.label, now() + body.ttl_hours * 3600, now()),
        )
    finally:
        conn.close()
    return {"join_token": token, "expires_in_hours": body.ttl_hours}
