// Page d'état quand le serveur ne répond pas (spec §6.4).
//
// L'offre gratuite de Cloudflare ne permet pas de personnaliser ses pages d'erreur 5xx : sans ceci,
// une gateway arrêtée donne « 502 Bad gateway » et un serveur éteint « 1033 / 530 ». Ici, toute
// navigation passe d'abord par le réseau (jamais de version périmée) ; seulement si le réseau échoue
// ou si la réponse est une erreur de passerelle, on sert offline.html gardée en cache.
// Ne concerne que les personnes ayant déjà ouvert l'application une fois (le service worker s'installe
// à la première visite).

const CACHE = "mesh-offline-v2";  // à incrémenter quand offline.html/offline.js changent
const SHELL = ["/offline.html", "/offline.js", "/app.css"];
const UNAVAILABLE = (status) => status === 502 || status === 503 || status === 504 || (status >= 520 && status <= 530);

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

async function offlinePage() {
  const cached = await caches.match("/offline.html");
  const body = cached ? await cached.text() : "<!doctype html><title>Media Mesh</title><p>Serveur indisponible, réessaie dans un instant.</p>";
  return new Response(body, { status: 503, headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" } });
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== self.location.origin) return;

  if (req.mode === "navigate") {
    // /auth/* a ses propres pages d'erreur (fournisseur d'identité indisponible, etc.).
    if (url.pathname.startsWith("/auth/")) return;
    event.respondWith(
      fetch(req).then((r) => (UNAVAILABLE(r.status) ? offlinePage() : r)).catch(offlinePage),
    );
    return;
  }

  if (url.pathname === "/offline.js") {
    event.respondWith(caches.match("/offline.js").then((r) => r || fetch(req)));
    return;
  }

  if (url.pathname === "/app.css") {
    // Réseau d'abord (styles à jour) ; le cache sert seulement à habiller la page hors ligne.
    event.respondWith(
      fetch(req)
        .then((r) => {
          if (r.ok) { const copy = r.clone(); caches.open(CACHE).then((c) => c.put("/app.css", copy)); }
          return r;
        })
        .catch(() => caches.match("/app.css").then((r) => r || Response.error())),
    );
  }
});
