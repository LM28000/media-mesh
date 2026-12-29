"""Démon agent Media Mesh : enrôlement, heartbeat, scan + synchronisation, API interne."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .client import GatewayClient, GatewayError, GatewayUnavailable
from .config import Settings, get_settings
from .scanner import ScanAborted, scan
from .state import State

__version__ = "0.2.0"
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
            "active_transcodes": 0,
            "max_transcode_slots": self.cfg.max_transcode_slots,
            "cpu_load": round(load, 3) if load is not None else None,
            "scan_state": self.scan_state,
        }

    async def heartbeat_loop(self) -> None:
        delay = self.cfg.heartbeat_sec
        while True:
            try:
                r = await self.client.post("/agent/v1/heartbeat", self._heartbeat_payload())
                if delay != self.cfg.heartbeat_sec:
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
                records = await asyncio.to_thread(scan, self.cfg.libraries, self.state, self.cfg.probe_workers)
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

    async def run(self) -> None:
        await self.ensure_enrolled()
        await asyncio.gather(self.heartbeat_loop(), self.scan_loop())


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
    await agent.client.close()


app = FastAPI(title="Media Mesh Agent", version=__version__, lifespan=lifespan)


@app.get("/internal/v1/health")
def health():
    agent: Agent = app.state.agent
    body = {"status": "ok", "version": __version__, "scan_state": agent.scan_state}
    if agent.scan_state == "crashed":
        return JSONResponse({**body, "status": "crashed"}, status_code=503)
    return body
