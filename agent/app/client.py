"""Client HTTP vers la gateway : signature HMAC et bascule entre plusieurs gateways."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

import httpx

from . import netwatch

log = logging.getLogger("mesh.client")


class GatewayUnavailable(Exception):
    pass


class GatewayError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status


def signature(secret: str, method: str, path: str, ts: int, body: bytes) -> str:
    message = f"{method.upper()}\n{path}\n{ts}\n{hashlib.sha256(body).hexdigest()}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class GatewayClient:
    def __init__(self, urls: tuple[str, ...]):
        self.urls = urls
        self.preferred = 0
        self.node_id: str | None = None
        self.node_secret: str | None = None
        # Pas de requête vers une gateway du réseau privé tant que le Tailscale de l'agent n'est pas connecté.
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5), event_hooks={"request": [netwatch.guard]})

    def set_credentials(self, node_id: str, node_secret: str) -> None:
        self.node_id, self.node_secret = node_id, node_secret

    async def close(self) -> None:
        await self.http.aclose()

    async def post(self, path: str, payload: dict, signed: bool = True) -> dict:
        body = json.dumps(payload, separators=(",", ":")).encode()
        last_exc: Exception | None = None
        for k in range(len(self.urls)):
            i = (self.preferred + k) % len(self.urls)
            headers = {"content-type": "application/json"}
            if signed:
                if not (self.node_id and self.node_secret):
                    raise RuntimeError("agent non enrôlé")
                ts = int(time.time())
                headers |= {
                    "x-mesh-node": self.node_id,
                    "x-mesh-ts": str(ts),
                    "x-mesh-signature": signature(self.node_secret, "POST", path, ts, body),
                }
            try:
                r = await self.http.post(self.urls[i] + path, content=body, headers=headers)
            except httpx.TransportError as exc:
                last_exc = exc
                log.debug("gateway %s injoignable : %s", self.urls[i], exc)
                continue
            if r.status_code in (502, 503, 504):
                last_exc = GatewayError(r.status_code, r.text[:200])
                continue
            if i != self.preferred:
                log.info("bascule vers la gateway %s", self.urls[i])
                self.preferred = i
            if r.status_code >= 400:
                raise GatewayError(r.status_code, r.text[:500])
            return r.json()
        raise GatewayUnavailable(f"aucune gateway joignable ({last_exc})")
