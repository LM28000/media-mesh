"""Démon agent Media Mesh : enrôlement, heartbeat, scan + synchronisation, API interne."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel

from .client import GatewayClient, GatewayError, GatewayUnavailable, signature
from .config import Settings, get_settings
from .hls import NAME_RE, HlsManager, SlotsFull, UnknownSession
from .scanner import EXTERNAL_SUB_IDX_BASE, ScanAborted, external_subtitle_files, scan
from .sources import sha256_file
from .state import State

__version__ = "0.7.0"
SYNC_BATCH_SIZE = 500
MAX_HEARTBEAT_BACKOFF_SEC = 20  # court : la gateway doit retrouver ses agents vite après un redémarrage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("mesh.agent")
logging.getLogger("httpx").setLevel(logging.WARNING)


class Agent:
    def __init__(self, settings: Settings):
        self.cfg = settings
        self.state = State(settings.state_dir)
        self.client = GatewayClient(settings.gateway_urls)
        self.resync = asyncio.Event()
        self.scan_state = "starting"
        self.syncing = False
        self.hash_jobs: dict[str, asyncio.Task] = {}
        self.hash_lock = asyncio.Semaphore(1)  # un seul calcul à la fois : ne pas saturer les disques
        self.hls = HlsManager(
            settings.hls_tmp_dir, settings.max_transcode_slots, settings.max_remux_sessions, settings.transcode_threads
        )

    # --- Enrôlement -----------------------------------------------------------------------

    async def ensure_enrolled(self) -> None:
        node_id, secret = self.state.get("node_id"), self.state.get("node_secret")
        if node_id and secret:
            self.client.set_credentials(node_id, secret)
            return
        if not self.cfg.join_token:
            raise RuntimeError("agent non enrôlé et MESH_JOIN_TOKEN absent")
        delay = 5
        while True:
            try:
                r = await self.client.post(
                    "/agent/v1/enroll", {"join_token": self.cfg.join_token, "name": self.cfg.node_name}, signed=False
                )
                break
            except GatewayUnavailable as exc:
                log.warning("enrôlement impossible, nouvel essai dans %ds : %s", delay, exc)
            except GatewayError as exc:
                log.error("enrôlement refusé : %s", exc)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
        self.state.set("node_id", r["node_id"])
        self.state.set("node_secret", r["node_secret"])
        self.client.set_credentials(r["node_id"], r["node_secret"])
        log.info("agent enrôlé : node_id=%s", r["node_id"])

    # --- Heartbeat ------------------------------------------------------------------------

    def _heartbeat_payload(self) -> dict:
        try:
            load = os.getloadavg()[0] / (os.cpu_count() or 1)
        except OSError:
            load = None
        return {
            "name": self.cfg.node_name,
            "agent_version": __version__,
            "api_port": self.cfg.api_port,
            "active_transcodes": self.hls.active_transcodes,
            "max_transcode_slots": self.cfg.max_transcode_slots,
            "cpu_load": round(load, 3) if load is not None else None,
            "scan_state": self.scan_state,
            "advertise_host": self.cfg.advertise_host,
        }

    async def heartbeat_loop(self) -> None:
        delay = self.cfg.heartbeat_sec
        announced = False
        while True:
            try:
                r = await self.client.post("/agent/v1/heartbeat", self._heartbeat_payload())
                if not announced:
                    # Repère lu par la mise à jour automatique (rejoindre.sh) : la nouvelle version est acceptée.
                    log.info("connecté à la gateway (agent %s)", __version__)
                    announced = True
                elif delay != self.cfg.heartbeat_sec:
                    log.info("gateway de nouveau joignable")
                delay = self.cfg.heartbeat_sec
                local = int(self.state.get("committed_generation") or 0)
                if not self.syncing and r["committed_generation"] != local:
                    # Gateway reconstruite ou synchronisation perdue : on renvoie l'inventaire complet.
                    log.info("génération gateway=%s locale=%s : resynchronisation", r["committed_generation"], local)
                    self.resync.set()
            except (GatewayUnavailable, GatewayError) as exc:
                delay = min(delay * 2, MAX_HEARTBEAT_BACKOFF_SEC)
                log.warning("heartbeat en échec (prochain essai dans %ds) : %s", delay, exc)
            await asyncio.sleep(delay)

    # --- Scan & synchronisation -----------------------------------------------------------

    async def sync(self, records: list[dict]) -> None:
        self.syncing = True
        try:
            generation = (await self.client.post("/agent/v1/sync/begin", {}))["generation"]
            for start in range(0, len(records), SYNC_BATCH_SIZE):
                await self.client.post(
                    "/agent/v1/sync/batch", {"generation": generation, "files": records[start : start + SYNC_BATCH_SIZE]}
                )
            r = await self.client.post("/agent/v1/sync/commit", {"generation": generation, "total_files": len(records)})
            self.state.set("committed_generation", str(generation))
            log.info("synchronisation %d validée : %d fichiers, %d retirés", generation, r["files"], r["marked_absent"])
        finally:
            self.syncing = False

    async def scan_loop(self) -> None:
        while True:
            wait = self.cfg.scan_interval_sec
            self.resync.clear()
            try:
                self.scan_state = "scanning"
                records = await asyncio.to_thread(
                    scan, self.cfg.libraries, self.state, self.client.node_id, self.cfg.probe_workers
                )
                self.scan_state = "syncing"
                await self.sync(records)
                self.scan_state = "idle"
            except ScanAborted as exc:
                self.scan_state = "aborted"
                log.error("scan annulé, inventaire précédent conservé : %s", exc)
                wait = 300
            except (GatewayUnavailable, GatewayError) as exc:
                self.scan_state = "sync_failed"
                log.warning("synchronisation interrompue, nouvel essai dans 60s : %s", exc)
                wait = 60
            except Exception:
                self.scan_state = "error"
                log.exception("erreur inattendue pendant le scan")
                wait = 300
            with suppress(TimeoutError):
                await asyncio.wait_for(self.resync.wait(), timeout=wait)

    # --- SHA-256 à la demande --------------------------------------------------------------

    def sha256_status(self, source_id: str) -> dict:
        row = self.state.by_source_id(source_id)
        if row is None:
            raise HTTPException(404, "source inconnue")
        if row["sha256"]:
            return {"status": "done", "sha256": row["sha256"]}
        job = self.hash_jobs.get(source_id)
        if job is None or job.done():
            self.hash_jobs[source_id] = asyncio.create_task(self._hash(source_id))
        return {"status": "pending"}

    async def _hash(self, source_id: str) -> None:
        async with self.hash_lock:
            row = self.state.by_source_id(source_id)
            if row is None or row["sha256"]:
                return
            started = time.monotonic()
            try:
                digest = await asyncio.to_thread(sha256_file, row["abs_path"])
            except OSError as exc:
                log.warning("SHA-256 impossible pour %s : %s", row["rel_path"], exc)
                return
            if self.state.set_sha256(source_id, row["size_bytes"], row["mtime"], digest):
                log.info("SHA-256 calculé pour %s en %.1fs", row["rel_path"], time.monotonic() - started)

    async def run(self) -> None:
        await self.ensure_enrolled()
        await asyncio.gather(self.heartbeat_loop(), self.scan_loop(), self.hls.reap_loop())


@asynccontextmanager
async def lifespan(app: FastAPI):
    agent = Agent(get_settings())
    app.state.agent = agent
    task = asyncio.create_task(agent.run())

    def _on_done(t: asyncio.Task) -> None:
        if not t.cancelled() and t.exception():
            log.error("agent arrêté sur erreur : %r", t.exception())
            agent.scan_state = "crashed"

    task.add_done_callback(_on_done)
    yield
    task.cancel()
    await agent.hls.shutdown()
    await agent.client.close()


app = FastAPI(title="Media Mesh Agent", version=__version__, lifespan=lifespan)


MEDIA_TYPES = {"mp4": "video/mp4", "mkv": "video/x-matroska", "webm": "video/webm", "mov": "video/quicktime",
               "avi": "video/x-msvideo", "mpegts": "video/mp2t", "mpeg": "video/mpeg", "asf": "video/x-ms-wmv"}


async def require_gateway(request: Request) -> None:
    """Seule la gateway (qui connaît le secret de ce nœud) peut appeler l'API interne."""
    agent: Agent = request.app.state.agent
    secret = agent.client.node_secret
    ts_raw, sig = request.headers.get("x-mesh-ts"), request.headers.get("x-mesh-signature")
    if not (secret and ts_raw and sig):
        raise HTTPException(401, "signature gateway manquante")
    try:
        ts = int(ts_raw)
    except ValueError:
        raise HTTPException(401, "horodatage invalide") from None
    if abs(time.time() - ts) > 60:
        raise HTTPException(401, "horodatage hors tolérance")
    expected = signature(secret, request.method, request.url.path, ts, await request.body())
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(401, "signature gateway invalide")


@app.get("/internal/v1/whoami", dependencies=[Depends(require_gateway)])
def whoami():
    """Preuve d'identité pour la sonde de la gateway : seule la signature de CE nœud est acceptée."""
    return {"node_id": app.state.agent.client.node_id}


def _library_roots() -> list[Path]:
    return [Path(lib.path).resolve() for lib in get_settings().libraries]


@app.api_route("/internal/v1/sources/{source_id}/file", methods=["GET", "HEAD"], dependencies=[Depends(require_gateway)])
async def serve_file(source_id: str):
    agent: Agent = app.state.agent
    row = agent.state.by_source_id(source_id)
    if row is None:
        raise HTTPException(404, "source inconnue")
    path = Path(row["abs_path"]).resolve()
    # Défense en profondeur : ne jamais servir un fichier hors des bibliothèques déclarées.
    if not any(path.is_relative_to(root) for root in _library_roots()):
        raise HTTPException(403, "chemin hors bibliothèque")
    try:
        st = path.stat()
    except OSError:
        raise HTTPException(404, "fichier disparu depuis le dernier scan") from None
    if st.st_size != row["size_bytes"] or int(st.st_mtime) != row["mtime"]:
        agent.resync.set()
        raise HTTPException(409, "fichier modifié depuis le dernier scan, resynchronisation lancée")
    container = json.loads(row["summary"]).get("container")
    return FileResponse(path, media_type=MEDIA_TYPES.get(container, "application/octet-stream"), stat_result=st)


SUB_MAX_BYTES = 10 * 1024 * 1024
SUB_MEDIA_TYPES = {".srt": "application/x-subrip", ".ass": "text/x-ssa", ".ssa": "text/x-ssa", ".vtt": "text/vtt"}


@app.get("/internal/v1/sources/{source_id}/subtitles/{idx}", dependencies=[Depends(require_gateway)])
async def serve_subtitle(source_id: str, idx: int):
    """Sous-titres externes d'une vidéo : seulement les fichiers voisins qui portent son nom (« Film.fr.srt »)."""
    agent: Agent = app.state.agent
    row = agent.state.by_source_id(source_id)
    if row is None:
        raise HTTPException(404, "source inconnue (sous-titres)")
    video = Path(row["abs_path"]).resolve()
    if not any(video.is_relative_to(root) for root in _library_roots()):
        raise HTTPException(403, "chemin hors bibliothèque")
    try:
        names = external_subtitle_files(video.stem, os.listdir(video.parent))
    except OSError:
        raise HTTPException(404, "dossier disparu (sous-titres)") from None
    n = idx - EXTERNAL_SUB_IDX_BASE
    if not 0 <= n < len(names):
        raise HTTPException(404, "sous-titres inconnus")
    sub = (video.parent / names[n]).resolve()
    if sub.parent != video.parent or not sub.is_file() or sub.stat().st_size > SUB_MAX_BYTES:
        raise HTTPException(404, "sous-titres inconnus")
    return FileResponse(sub, media_type=SUB_MEDIA_TYPES.get(sub.suffix.lower(), "text/plain"))


@app.post("/internal/v1/sources/{source_id}/sha256", dependencies=[Depends(require_gateway)])
async def request_sha256(source_id: str) -> dict:
    return app.state.agent.sha256_status(source_id)


class HlsIn(BaseModel):
    source_id: str
    mode: str  # remux | transcode
    profile: str
    audio_index: int | None = None  # piste choisie par l'utilisateur (gateway ≥ 0.7)


HLS_MEDIA_TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".m4s": "video/iso.segment", ".mp4": "video/mp4"}


@app.post("/internal/v1/hls/{session_id}", dependencies=[Depends(require_gateway)])
async def hls_create(session_id: str, body: HlsIn) -> dict:
    agent: Agent = app.state.agent
    if body.mode not in ("remux", "transcode"):
        raise HTTPException(422, "mode inconnu")
    row = agent.state.by_source_id(body.source_id)
    if row is None:
        raise HTTPException(404, "source inconnue")
    try:
        await agent.hls.create(
            session_id, body.source_id, row["abs_path"], json.loads(row["summary"]), body.mode, body.profile, body.audio_index
        )
    except SlotsFull as exc:
        raise HTTPException(503, f"plus d'emplacement libre : {exc}") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"status": "ok", "active_transcodes": agent.hls.active_transcodes}


@app.get("/internal/v1/hls/{session_id}/{name}", dependencies=[Depends(require_gateway)])
async def hls_file(session_id: str, name: str):
    agent: Agent = app.state.agent
    if not NAME_RE.match(name):
        raise HTTPException(404, "fichier HLS inconnu")
    try:
        if name == "index.m3u8":
            text = await agent.hls.playlist(session_id)
            return PlainTextResponse(text, media_type=HLS_MEDIA_TYPES[".m3u8"], headers={"cache-control": "no-cache"})
        path = await agent.hls.segment(session_id, name)
    except UnknownSession:
        return JSONResponse({"detail": "session inconnue", "code": "unknown_session"}, status_code=404)
    except (TimeoutError, FileNotFoundError) as exc:
        raise HTTPException(504, f"segment non produit à temps : {exc}") from None
    return FileResponse(path, media_type=HLS_MEDIA_TYPES.get(path.suffix, "application/octet-stream"))


@app.delete("/internal/v1/hls/{session_id}", status_code=204, dependencies=[Depends(require_gateway)])
async def hls_close(session_id: str) -> None:
    await app.state.agent.hls.close(session_id)


@app.get("/internal/v1/health")
def health():
    agent: Agent = app.state.agent
    body = {"status": "ok", "version": __version__, "scan_state": agent.scan_state}
    if agent.scan_state == "crashed":
        return JSONResponse({**body, "status": "crashed"}, status_code=503)
    return body
