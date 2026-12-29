/* Media Mesh — interface web (sans framework).
 * Tout le contenu dynamique passe par h() : aucun innerHTML, aucun texte interprété comme du HTML. */
"use strict";

// --- Utilitaires -------------------------------------------------------------------------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

const $view = () => document.getElementById("view");
const show = (...nodes) => { $view().replaceChildren(...nodes); $view().focus({ preventScroll: true }); };

function toast(message, isError = false) {
  const t = document.getElementById("toast");
  t.textContent = message;
  t.classList.toggle("error", isError);
  t.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.remove("show"), 4000);
}

class ApiError extends Error {
  constructor(status, detail) { super(typeof detail === "string" ? detail : (detail && detail.message) || `Erreur ${status}`); this.status = status; }
}

// Serveur injoignable (gateway arrêtée, tunnel coupé, réseau) : à distinguer d'un 503 de la gateway
// elle-même (« aucune source en ligne »), qui porte un détail JSON.
const UNAVAILABLE_MSG = "Serveur momentanément indisponible.";
function unavailable(status) {
  const e = new ApiError(status, UNAVAILABLE_MSG);
  e.unavailable = true;
  return e;
}

async function api(path, { method = "GET", body, keepalive = false } = {}) {
  const headers = { "x-mesh-client": "web" };
  if (body !== undefined) headers["content-type"] = "application/json";
  let r;
  try {
    r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), keepalive, credentials: "same-origin" });
  } catch {
    throw unavailable(0);
  }
  if (r.status === 401) {
    location.href = `/auth/login?next=${encodeURIComponent(location.pathname + location.hash)}`;
    throw new ApiError(401, "connexion requise");
  }
  if (r.status === 204) return null;
  const data = await r.json().catch(() => null);
  if (!r.ok) {
    if ([502, 504].includes(r.status) || (r.status >= 520 && r.status <= 530) || (r.status === 503 && !(data && data.detail))) throw unavailable(r.status);
    throw new ApiError(r.status, data && data.detail);
  }
  return data ?? {};
}

function fmtDuration(sec) {
  if (!sec && sec !== 0) return "";
  if (sec < 60) return `${Math.round(sec)} s`;
  const m = Math.round(sec / 60);
  return m >= 60 ? `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, "0")}` : `${m} min`;
}
function fmtClock(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const hh = Math.floor(sec / 3600), mm = Math.floor((sec % 3600) / 60), ss = sec % 60;
  return (hh ? `${hh}:${String(mm).padStart(2, "0")}` : `${mm}`) + `:${String(ss).padStart(2, "0")}`;
}
function fmtSize(bytes) {
  if (!bytes) return "";
  const units = ["o", "Ko", "Mo", "Go", "To"];
  let i = 0; while (bytes >= 1000 && i < units.length - 1) { bytes /= 1000; i++; }
  return `${bytes.toFixed(bytes < 10 && i ? 1 : 0)} ${units[i]}`;
}
function fmtAgo(ts) {
  if (!ts) return "jamais";
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 60) return `il y a ${s} s`;
  if (s < 3600) return `il y a ${Math.round(s / 60)} min`;
  if (s < 86400) return `il y a ${Math.round(s / 3600)} h`;
  return `il y a ${Math.round(s / 86400)} j`;
}
const epCode = (s, e) => `S${String(s).padStart(2, "0")}E${String(e).padStart(2, "0")}`;

function posterNode(t, { progress } = {}) {
  const box = h("div", { class: "poster" + (t.available === false ? " unavailable" : "") });
  if (t.poster_url) {
    box.append(h("img", { src: t.poster_url, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }));
  } else {
    box.append(h("div", { class: "initials" }, t.title));
  }
  if (t.available === false) box.append(h("span", { class: "badge off" }, "Indisponible"));
  else if (t.kind === "series") box.append(h("span", { class: "badge" }, "Série"));
  if (progress) {
    const bar = h("span");
    bar.style.width = `${Math.min(100, Math.round(progress * 100))}%`;
    box.append(h("div", { class: "progress" }, bar));
  }
  return box;
}

// --- Capacités du navigateur -------------------------------------------------------------

function browserCaps() {
  const v = document.createElement("video");
  const MSE = window.ManagedMediaSource || window.MediaSource;
  const can = (type) => (MSE && MSE.isTypeSupported && MSE.isTypeSupported(type)) || v.canPlayType(type) !== "";
  const video = ["h264"];
  if (can('video/mp4; codecs="hvc1.1.6.L93.B0"')) video.push("hevc");
  if (can('video/webm; codecs="vp9"')) video.push("vp9");
  if (can('video/mp4; codecs="av01.0.05M.08"')) video.push("av1");
  const audio = ["aac", "mp3"];
  if (can('audio/webm; codecs="opus"') || can('audio/mp4; codecs="opus"')) audio.push("opus");
  if (can('audio/mp4; codecs="ac-3"')) audio.push("ac3");
  if (can('audio/mp4; codecs="ec-3"')) audio.push("eac3");
  if (can('audio/mp4; codecs="flac"')) audio.push("flac");
  const containers = ["mp4"];
  if (v.canPlayType("video/webm")) containers.push("webm");
  const caps = { player: "web", video, audio, containers };
  // Mb/s estimés par le navigateur. Chrome plafonne la valeur à 10 : en dessous
  // seulement elle renseigne vraiment sur une connexion lente.
  const downlink = navigator.connection && navigator.connection.downlink;
  if (downlink && downlink < 10) caps.max_kbps = Math.round(downlink * 800);
  return caps;
}

const CAPS = browserCaps();

function expectedMode(src, caps = CAPS) {
  const audio = (src.audio || []).find((a) => a.default) || (src.audio || [])[0];
  const videoOk = caps.video.includes(src.video_codec);
  const audioOk = !audio || caps.audio.includes(audio.codec);
  const containerOk = caps.containers.includes(src.container);
  if (videoOk && audioOk && containerOk) return "direct";
  return videoOk ? "remux" : "transcode";
}
const MODE_LABEL = { direct: "Lecture directe", remux: "Conversion légère", transcode: "Transcodage", download: "Téléchargement" };

// --- Routeur ------------------------------------------------------------------------------

const routes = [
  [/^#?\/?$/, viewCatalog],
  [/^#\/title\/([\w-]+)$/, viewTitle],
  [/^#\/play\/([\w-]+)$/, viewPlayer],
  [/^#\/servers$/, viewServers],
  [/^#\/appareils?$/, viewDevices],
];
let cleanup = null;

let retryTimer = null;
async function route() {
  clearTimeout(retryTimer);
  if (cleanup) { const c = cleanup; cleanup = null; await c(); }
  const hash = location.hash || "#/";
  const [path, query] = hash.split("?");
  const section = path.startsWith("#/servers") ? "servers" : path.startsWith("#/appareil") ? "devices"
    : /^#?\/?$/.test(path) ? "catalog" : "";
  document.querySelectorAll("[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === section));
  for (const [re, view] of routes) {
    const m = path.match(re);
    if (m) {
      try { await view(...m.slice(1), new URLSearchParams(query || "")); }
      catch (e) {
        if (e.unavailable) {
          show(h("div", { class: "empty" }, h("h2", {}, "Media Mesh est momentanément indisponible"),
            h("p", {}, "Le serveur ne répond pas : maintenance ou coupure en cours. Nouvel essai automatique dans 15 secondes."),
            h("p", {}, h("button", { class: "btn primary", type: "button", onclick: () => route() }, "Réessayer maintenant"))));
          retryTimer = setTimeout(route, 15000);
        } else if (e.status !== 401) show(h("div", { class: "empty" }, h("h2", {}, "Oups"), h("p", {}, e.message)));
      }
      return;
    }
  }
  show(h("div", { class: "empty" }, "Page introuvable."));
}

// --- Catalogue -----------------------------------------------------------------------------

const catalogState = { kind: "", available: false, q: "" };

async function viewCatalog() {
  const filters = h("div", { class: "row" },
    h("div", { class: "chips" },
      ...[["", "Tout"], ["movie", "Films"], ["series", "Séries"]].map(([k, label]) =>
        h("button", { class: "chip", type: "button", "aria-pressed": String(catalogState.kind === k), onclick: () => { catalogState.kind = k; viewCatalog(); } }, label))),
    h("span", { class: "spacer" }),
    h("label", { class: "toggle" },
      h("input", { type: "checkbox", checked: catalogState.available, onchange: (e) => { catalogState.available = e.target.checked; viewCatalog(); } }),
      "Disponibles maintenant"));
  const grid = h("div", { class: "grid" }, ...Array.from({ length: 12 }, () => h("div", { class: "card" }, h("div", { class: "poster skeleton" }))));
  const continueBox = h("section");
  show(continueBox, h("h1", {}, catalogState.q ? `Résultats pour « ${catalogState.q} »` : "Catalogue"), filters, grid);

  const params = new URLSearchParams({ page_size: "200" });
  if (catalogState.kind) params.set("kind", catalogState.kind);
  if (catalogState.available) params.set("available", "true");
  if (catalogState.q) params.set("q", catalogState.q);
  const [data, cont] = await Promise.all([api(`/api/v1/titles?${params}`), catalogState.q ? [] : api("/api/v1/me/continue")]);

  if (cont.length) {
    continueBox.append(h("h2", {}, "Reprendre"), h("div", { class: "strip" }, ...cont.map((c) =>
      h("a", { class: "card", href: `#/play/${c.item_id}` },
        posterNode(c, { progress: c.duration_sec ? c.position_sec / c.duration_sec : 0 }),
        h("div", { class: "card-title" }, c.title),
        h("div", { class: "card-sub" }, c.kind === "series" ? `${epCode(c.season_number, c.episode_number)} · reste ${fmtDuration(c.duration_sec - c.position_sec)}` : `reste ${fmtDuration(c.duration_sec - c.position_sec)}`)))));
  }
  if (!data.items.length) {
    grid.replaceWith(h("div", { class: "empty" }, catalogState.q ? "Aucun résultat." : "Le catalogue est vide pour l'instant."));
    return;
  }
  grid.replaceChildren(...data.items.map((t) =>
    h("a", { class: "card", href: `#/title/${t.id}` },
      posterNode(t),
      h("div", { class: "card-title" }, t.title),
      h("div", { class: "card-sub" }, [t.year, t.kind === "series" ? `${t.available_episodes}/${t.episodes} épisodes` : null].filter(Boolean).join(" · ")))));
}

// --- Fiche d'une œuvre -------------------------------------------------------------------------

async function viewTitle(id, params) {
  const t = await api(`/api/v1/titles/${id}`);
  const info = h("div", {},
    h("h1", {}, t.title),
    h("div", { class: "meta" },
      t.year ? h("span", {}, t.year) : null,
      t.original_title && t.original_title !== t.title ? h("span", {}, t.original_title) : null,
      t.kind === "movie" && t.duration_sec ? h("span", {}, fmtDuration(t.duration_sec)) : null,
      h("span", {}, t.kind === "series" ? "Série" : "Film")),
    t.overview ? h("p", { class: "overview" }, t.overview) : h("p", { class: "muted" }, "Pas de résumé disponible."));

  if (t.kind === "movie") {
    info.append(actionsFor(t.item_id, t.sources, t.available), sourcesTable(t.sources));
  } else {
    info.append(seasonsBlock(t, params));
  }
  show(h("div", { class: "detail" }, posterNode(t), info));
}

function actionsFor(itemId, sources, available) {
  const external = h("div");
  return h("div", {},
    h("div", { class: "actions" },
      h("a", { class: "btn primary", href: `#/play/${itemId}`, "aria-disabled": String(!available), onclick: (e) => { if (!available) { e.preventDefault(); toast("Aucun serveur ne propose ce titre en ce moment.", true); } } }, "▶ Lire"),
      h("button", { class: "btn", type: "button", disabled: !available, onclick: () => openExternal(itemId, external) }, "Ouvrir dans VLC"),
      h("button", { class: "btn", type: "button", disabled: !available, onclick: () => startDownload(itemId, external) }, "Télécharger")),
    external);
}

function sourcesTable(sources) {
  if (!sources.length) return h("p", { class: "muted" }, "Aucune copie connue.");
  return h("div", {},
    h("h2", {}, `Copies disponibles (${sources.length})`),
    h("table", {},
      h("thead", {}, h("tr", {}, ...["Serveur", "Qualité", "Vidéo", "Audio", "Taille", "Dans ce navigateur"].map((c) => h("th", {}, c)))),
      h("tbody", {}, ...sources.map((s) => {
        const audio = (s.audio || []).find((a) => a.default) || (s.audio || [])[0];
        const mode = expectedMode(s);
        return h("tr", {},
          h("td", {}, h("span", { class: `dot ${s.available ? "online" : "offline"}` }), s.node_name),
          h("td", {}, [s.resolution, s.hdr ? s.hdr.toUpperCase() : null].filter(Boolean).join(" ") || "?"),
          h("td", {}, `${(s.video_codec || "?").toUpperCase()} · ${(s.container || "").toUpperCase()}`),
          h("td", {}, audio ? `${audio.codec.toUpperCase()}${audio.channels ? ` ${audio.channels > 2 ? `${audio.channels - 1}.1` : "2.0"}` : ""}` : "—"),
          h("td", {}, fmtSize(s.size_bytes)),
          h("td", {}, h("span", { class: `tag ${mode}` }, MODE_LABEL[mode])));
      }))));
}

function seasonsBlock(t, params) {
  const box = h("div");
  if (!t.seasons.length) return h("p", { class: "muted" }, "Aucun épisode disponible.");
  let current = Number(params.get("s")) || t.seasons[0].season;
  if (!t.seasons.some((s) => s.season === current)) current = t.seasons[0].season;
  const render = () => {
    const season = t.seasons.find((s) => s.season === current);
    box.replaceChildren(
      h("h2", {}, "Épisodes"),
      h("div", { class: "seasons" }, ...t.seasons.map((s) =>
        h("button", { class: "chip", type: "button", "aria-pressed": String(s.season === current), onclick: () => { current = s.season; render(); } },
          s.season === 0 ? "Spéciaux" : `Saison ${s.season}`))),
      h("div", { class: "episodes" }, ...season.episodes.map((e) => {
        const external = h("div");
        return h("div", { class: "episode" + (e.available ? "" : " unavailable") },
          h("div", { class: "num" }, epCode(season.season, e.episode)),
          h("div", {},
            h("div", {}, e.title || `Épisode ${e.episode}`),
            h("div", { class: "card-sub" }, [fmtDuration(e.duration_sec), e.sources.map((s) => s.node_name).filter((v, i, a) => a.indexOf(v) === i).join(", ")].filter(Boolean).join(" · ")),
            external),
          h("div", { class: "row" },
            h("a", { class: "btn small primary", href: `#/play/${e.id}`, onclick: (ev) => { if (!e.available) { ev.preventDefault(); toast("Épisode indisponible pour l'instant.", true); } } }, "▶ Lire"),
            h("button", { class: "btn small ghost", type: "button", title: "Ouvrir dans VLC", disabled: !e.available, onclick: () => openExternal(e.id, external) }, "VLC"),
            h("button", { class: "btn small ghost", type: "button", title: "Télécharger", disabled: !e.available, onclick: () => startDownload(e.id, external) }, "⤓")));
      })));
  };
  render();
  return box;
}

async function openExternal(itemId, box) {
  try {
    const p = await api(`/api/v1/items/${itemId}/play`, { method: "POST", body: { player: "external" } });
    const m3u = new Blob([`#EXTM3U\n${p.direct_url}\n`], { type: "audio/x-mpegurl" });
    const href = URL.createObjectURL(m3u);
    box.replaceChildren(h("div", { class: "panel" },
      h("p", {}, `Lien valable 12 h, servi par ${p.node_name}. Dans VLC : Fichier → Ouvrir un flux réseau.`),
      h("p", { class: "mono" }, p.direct_url),
      h("div", { class: "row" },
        h("button", { class: "btn small", type: "button", onclick: async () => { await navigator.clipboard.writeText(p.direct_url); toast("Lien copié."); } }, "Copier le lien"),
        h("a", { class: "btn small", href, download: "media-mesh.m3u" }, "Fichier .m3u pour VLC"))));
  } catch (e) { toast(e.message, true); }
}

async function startDownload(itemId, box) {
  try {
    const p = await api(`/api/v1/items/${itemId}/play`, { method: "POST", body: { download: true } });
    const status = h("p", { class: "muted" }, "Calcul de l'empreinte SHA-256…");
    box.replaceChildren(h("div", { class: "panel" },
      h("p", {}, `Téléchargement lancé depuis ${p.node_name}. S'il est interrompu, relance-le : il reprend là où il s'est arrêté.`),
      status));
    const a = h("a", { href: p.download_url, download: "" });
    document.body.append(a); a.click(); a.remove();
    for (let i = 0; i < 120; i++) {
      const integ = await api(`/api/v1/sources/${p.source_id}/integrity`).catch(() => null);
      if (integ && integ.status === "done") {
        status.replaceChildren("Pour vérifier le fichier reçu : ", h("code", {}, "shasum -a 256 <fichier>"), " doit afficher ", h("code", {}, integ.sha256));
        return;
      }
      await new Promise((r) => setTimeout(r, 3000));
    }
    status.textContent = "Empreinte pas encore calculée (gros fichier) : réessaie plus tard depuis cette page.";
  } catch (e) { toast(e.message, true); }
}

// --- Lecteur ----------------------------------------------------------------------------------

async function viewPlayer(itemId, params) {
  const video = h("video", { controls: true, autoplay: true, playsinline: true });
  const title = h("div", { class: "player-title" }, "Chargement…");
  const info = h("span", { class: "muted" });
  const msg = h("div", { class: "player-msg" }, h("div", {}, h("div", { class: "spinner" }), "Recherche du meilleur serveur…"));
  const back = h("button", { class: "btn small", type: "button", onclick: () => history.length > 1 ? history.back() : (location.hash = "#/") }, "← Retour");
  const restart = h("button", { class: "btn small ghost", type: "button", hidden: true, onclick: () => { video.currentTime = 0; restart.hidden = true; } }, "Reprendre au début");
  const root = h("div", { class: "player" }, h("div", { class: "player-bar" }, back, title, info, h("span", { class: "spacer" }), restart), msg, video);
  show(root);

  // Reprise automatique (spec §6.4) : coupure réseau, redémarrage de la gateway, serveur qui disparaît…
  // On redemande une session (éventuellement sur un autre serveur) à la position atteinte, pendant 5 min.
  const RECOVER_FOR_MS = 5 * 60 * 1000, STALL_MS = 25000;
  let session = null, hls = null, pingTimer = null, idleTimer = null, stallTimer = null;
  let alive = true, recovering = false, everPlayed = false, lastPos = 0;
  // Remux en cours (playlist EVENT, « live » pour hls.js) : la durée connue grandit au fil de ffmpeg.
  // holdFor = position visée tant que la playlist ne la couvre pas encore ; edgeWait = rattrapé ffmpeg.
  let live = false, holdFor = null, edgeWait = false;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const position = () => holdFor ?? Math.floor(video.currentTime || lastPos);
  const waitMsg = (text) => msg.replaceChildren(h("div", {}, h("div", { class: "spinner" }), h("p", {}, text)));
  const ping = () => session && api(`/api/v1/sessions/${session.session_id}/ping`, { method: "POST", body: { position_sec: position() } }).catch(() => {});
  const wake = () => { root.classList.remove("idle"); clearTimeout(idleTimer); idleTimer = setTimeout(() => !video.paused && root.classList.add("idle"), 2500); };
  root.addEventListener("mousemove", wake);
  const onKey = (e) => { if (e.key === "Escape" && !document.fullscreenElement) back.click(); };
  document.addEventListener("keydown", onKey);

  const detach = () => {
    clearTimeout(stallTimer);
    live = false; edgeWait = false;
    if (hls) { hls.destroy(); hls = null; }
    const old = session;
    session = null;
    if (old) api(`/api/v1/sessions/${old.session_id}`, { method: "DELETE", keepalive: true }).catch(() => {});
    video.removeAttribute("src"); video.load();
  };

  cleanup = async () => {
    alive = false;
    clearInterval(pingTimer); clearTimeout(idleTimer); clearTimeout(stallTimer);
    document.title = "Media Mesh";
    document.removeEventListener("keydown", onKey);
    if (session) await ping();
    detach();
  };
  window.addEventListener("pagehide", () => cleanup && cleanup(), { once: true });

  const seekWhenReady = (pos) => { if (pos) video.addEventListener("loadedmetadata", () => { video.currentTime = pos; }, { once: true }); };

  // start = null au premier lancement : position demandée (?from=) ou reprise enregistrée.
  async function attach(start) {
    session = await api(`/api/v1/items/${itemId}/play`, { method: "POST", body: CAPS });
    if (start === null) start = Number(params.get("from")) || session.resume_position_sec || 0;
    title.textContent = session.title || "Lecture";
    document.title = `${session.title} — Media Mesh`;
    info.textContent = `${MODE_LABEL[session.mode]}${session.profile && session.mode === "transcode" ? ` ${session.profile.replace("h264-", "")}` : ""} · ${session.node_name}`;
    if (session.hls_url && window.Hls && window.Hls.isSupported()) {
      hls = new window.Hls({ startPosition: start, maxBufferLength: 30 });
      hls.loadSource(session.hls_url);
      hls.attachMedia(video);
      holdFor = start || null;
      hls.on(window.Hls.Events.LEVEL_LOADED, (_, data) => {
        live = data.details.live;
        if (holdFor === null) return;
        if (live && data.details.totalduration < holdFor + 8) { waitMsg(`Préparation de la reprise à ${fmtClock(holdFor)}…`); return; }
        const target = holdFor;
        holdFor = null;
        if (Math.abs(video.currentTime - target) > 2) video.currentTime = target;  // hls.js s'est calé ailleurs
        msg.replaceChildren();
        video.play().catch(() => {});
      });
      hls.on(window.Hls.Events.ERROR, (_, data) => {
        if (!data.fatal) return;
        // hls.js a déjà réessayé plusieurs fois avant de déclarer l'erreur fatale.
        if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR) hls.recoverMediaError();
        else recover();
      });
    } else if (session.hls_url) {
      video.src = session.hls_url;  // Safari : HLS natif
      seekWhenReady(start);
    } else {
      video.src = session.direct_url;
      seekWhenReady(start);
    }
    return start;
  }

  async function recover() {
    if (recovering || !alive) return;
    recovering = true;
    const pos = position();
    detach();
    const until = Date.now() + RECOVER_FOR_MS;
    let delay = 2000, why = "";
    while (alive && Date.now() < until) {
      msg.replaceChildren(h("div", {}, h("div", { class: "spinner" }),
        h("p", {}, `Connexion perdue. Reprise à ${fmtClock(pos)}…`), why && h("p", { class: "muted" }, why)));
      await sleep(delay);
      if (!alive) return;
      try {
        await attach(pos);
        recovering = false;
        video.play().catch(() => {});
        return;
      } catch (e) {
        why = e.status ? e.message : "Serveur injoignable, nouvel essai automatique.";
        // 401/403/404 : session ou titre perdus, inutile d'insister. 429/5xx/réseau : on réessaie.
        if (e.status && e.status < 500 && e.status !== 408 && e.status !== 429) break;
        delay = Math.min(delay * 2, 30000);
      }
    }
    recovering = false;
    if (!alive) return;
    msg.replaceChildren(h("div", {}, h("h2", {}, "La lecture s'est interrompue"), why && h("p", {}, why),
      h("p", {}, h("button", { class: "btn primary", type: "button", onclick: () => { lastPos = pos; recover(); } }, `Réessayer à ${fmtClock(pos)}`))));
  }

  try {
    const start = await attach(null);
    lastPos = start;
    if (start > 30) { restart.hidden = false; toast(`Reprise à ${fmtClock(start)}`); }
  } catch (e) {
    msg.replaceChildren(h("div", {}, h("h2", {}, "Lecture impossible"), h("p", {}, e.message), h("p", {}, h("a", { class: "btn", href: "#/" }, "Retour au catalogue"))));
    return;
  }

  video.addEventListener("playing", () => {
    if (holdFor !== null) { video.pause(); return; }  // pas encore à la bonne position
    everPlayed = true; clearTimeout(stallTimer); msg.replaceChildren(); wake(); });
  video.addEventListener("timeupdate", () => { if (video.currentTime && holdFor === null) lastPos = video.currentTime; });
  const atEdge = () => live && video.duration - video.currentTime < 1;
  const buffered = () => { const b = video.buffered, t = video.currentTime; for (let i = 0; i < b.length; i++) if (b.start(i) <= t && t < b.end(i) - 0.5) return true; return false; };
  const edgeHold = () => {
    if (holdFor !== null || recovering) return;
    if (atEdge()) { edgeWait = true; waitMsg("Préparation de la suite…"); }
    else if (everPlayed && !buffered()) waitMsg("Connexion au serveur…");  // arrêt faute de données, pas un clic
  };
  video.addEventListener("ended", edgeHold);
  video.addEventListener("durationchange", () => {
    if (edgeWait && video.duration - video.currentTime > 2) { edgeWait = false; msg.replaceChildren(); video.play().catch(() => {}); }
  });
  video.addEventListener("waiting", () => {
    msg.replaceChildren(h("div", {}, h("div", { class: "spinner" })));
    clearTimeout(stallTimer);
    // Au bout de ce que ffmpeg a produit, relancer la session recommencerait le remux : on patiente plus.
    stallTimer = setTimeout(() => { if (!video.paused) recover(); }, atEdge() ? 120000 : STALL_MS);
  });
  video.addEventListener("pause", () => { clearTimeout(stallTimer); edgeHold(); ping(); });
  video.addEventListener("error", () => {
    if (hls || recovering || !alive || !video.error) return;
    if (everPlayed || video.error.code === video.error.MEDIA_ERR_NETWORK) recover();
    else msg.replaceChildren(h("div", {}, h("h2", {}, "Ce navigateur ne lit pas ce fichier"), h("p", {}, "Essaie « Ouvrir dans VLC » depuis la fiche.")));
  });
  pingTimer = setInterval(ping, 30000);
  video.play().catch(() => msg.replaceChildren(h("div", {}, h("button", { class: "btn primary", type: "button", onclick: () => video.play() }, "▶ Lancer la lecture"))));
}

// --- Serveurs ----------------------------------------------------------------------------------

async function viewServers() {
  const nodes = await api("/api/v1/nodes");
  const STATUS = { online: "En ligne", degraded: "Dégradé", offline: "Hors ligne" };
  show(h("h1", {}, "Serveurs"),
    h("p", { class: "muted" }, "Chaque membre héberge une partie du catalogue. Un film reste lisible tant qu'au moins un serveur qui le possède est en ligne."),
    h("div", { class: "servers" }, ...nodes.map((n) =>
      h("div", { class: "server" },
        h("h3", {}, h("span", { class: `dot ${n.status}` }), n.name),
        h("dl", { class: "kv" },
          h("dt", {}, "État"), h("dd", {}, STATUS[n.status] || n.status),
          h("dt", {}, "Dernier signal"), h("dd", {}, fmtAgo(n.last_heartbeat)),
          h("dt", {}, "Fichiers"), h("dd", {}, n.sources),
          h("dt", {}, "Transcodages"), h("dd", {}, `${n.active_transcodes} / ${n.max_transcode_slots}`),
          h("dt", {}, "Dernière synchro"), h("dd", {}, fmtAgo(n.last_sync_at)),
          h("dt", {}, "Version"), h("dd", {}, n.agent_version || "?"))))));
}

// --- Appareils : applications connectées, connexion d'une TV par code ---------------------------

const PLATFORMS = { android: "Android", androidtv: "Android TV", windows: "Windows", macos: "macOS", linux: "Linux", ios: "iOS" };

async function viewDevices(params) {
  const devices = await api("/api/v1/me/devices");
  const code = h("input", { id: "tv-code", class: "input", autocomplete: "off", autocapitalize: "characters", spellcheck: "false",
    placeholder: "ABCD-EFGH", maxlength: "9", value: params.get("code") || "" });
  const form = h("form", { class: "tv-form" },
    h("label", { for: "tv-code" }, "Code affiché sur la TV"), code,
    h("button", { class: "btn primary", type: "submit" }, "Connecter la TV"));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const tv = await api("/api/v1/devices/approve", { method: "POST", body: { user_code: code.value } });
      toast(`« ${tv.name} » est connectée à ton compte.`);
      code.value = "";
      setTimeout(() => viewDevices(new URLSearchParams()), 6000);  // la TV récupère son jeton en quelques secondes
    } catch (err) { toast(err.message, true); }
  });
  const list = devices.length ? h("div", { class: "servers" }, ...devices.map((d) =>
    h("div", { class: "server" },
      h("h3", {}, d.name),
      h("dl", { class: "kv" },
        h("dt", {}, "Type"), h("dd", {}, PLATFORMS[d.platform] || d.platform),
        h("dt", {}, "Version"), h("dd", {}, d.app_version || "?"),
        h("dt", {}, "Dernière utilisation"), h("dd", {}, fmtAgo(d.last_seen))),
      h("button", { class: "btn small", type: "button", onclick: async () => {
        if (!confirm(`Déconnecter « ${d.name} » ? Il faudra s'y reconnecter.`)) return;
        try { await api(`/api/v1/me/devices/${d.id}`, { method: "DELETE" }); viewDevices(new URLSearchParams()); }
        catch (err) { toast(err.message, true); }
      } }, "Déconnecter"))))
    : h("p", { class: "muted" }, "Aucune application connectée pour l'instant.");
  show(h("h1", {}, "Appareils"),
    h("h2", {}, "Connecter une TV"),
    h("p", { class: "muted" }, "Ouvre Media Mesh sur la TV : elle affiche un code. Saisis-le ici pour la connecter à ton compte."),
    form,
    h("h2", {}, "Applications connectées"),
    list);
  if (params.get("code")) code.focus();
}

// --- Démarrage -----------------------------------------------------------------------------------

async function boot() {
  // Page d'état hors ligne (sw.js). En HTTP hors localhost, le navigateur refuse : sans conséquence.
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  try {
    const me = await api("/api/v1/me");
    document.getElementById("user").replaceChildren(
      h("span", {}, me.name),
      h("button", { class: "btn small ghost", type: "button", onclick: async () => { const r = await api("/auth/logout", { method: "POST" }).catch(() => null); location.href = (r && r.redirect) || "/"; } }, "Déconnexion"));
  } catch (e) { if (e.status === 401) return; }
  const input = document.getElementById("search");
  let timer = null;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { catalogState.q = input.value.trim(); if (location.hash && location.hash !== "#/") location.hash = "#/"; else viewCatalog(); }, 250);
  });
  document.getElementById("search-form").addEventListener("submit", (e) => e.preventDefault());
  window.addEventListener("hashchange", route);
  route();
}

boot();
