"use strict";

/* Câmeras: home, mosaic (several cameras live at once), live view with the
   camera's controls, and a mini player for floating windows. Video comes
   over WebRTC through the app's /api/webrtc proxy; controls go to the Baseus
   cloud through /api/cameras. Inside the Windows app (WebView2) the page
   also talks to the host through window.chrome.webview. */

const $ = (sel, root = document) => root.querySelector(sel);
const view = $("#view");
const host = window.chrome && window.chrome.webview ? window.chrome.webview : null;

const SIREN_HOLD_MS = 1200;
const TALK_HOLD_MS = 450;            // pressed longer than this: talk while held, release stops
const TALK_MAX_MS = 10 * 60 * 1000;  // the server closes a forgotten microphone too
const POLL_MS = 15000;
const HIDDEN_GRACE_MS = 15000; // a hidden page keeps its video this long (tab drags, quick switches)
const IDLE_MS = 5 * 60 * 1000; // live video nobody touches for this long pauses, so the cameras sleep
const STALL_MS = 12000;        // no new frame for this long: reconnect
const FIRST_FRAME_MS = 45000;  // waking a camera takes 5 to 15 s; give up after this
const MAX_FAILURES = 4;
const BOTH = 2;                // "lens" value for both lenses side by side
const BOTH_LABEL = "Lado a lado";

let data = null;   // last /api/cameras
let page = null;   // current page: { leave(), refresh?(), key?(e) }
const seenEvents = new Set();
let firstLoad = true;
let zoneEditor = null; // the live page's detection zone editor, while it is open

const prefs = {
  get(key, fallback) {
    try { const v = JSON.parse(localStorage.getItem(`cameras.${key}`)); return v ?? fallback; } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(`cameras.${key}`, JSON.stringify(value)); } catch { /* private mode */ }
  },
};

/* ---------- appearance: automatic, light or dark ---------- */

const THEMES = [["auto", "Automático"], ["light", "Claro"], ["dark", "Escuro"]];
const darkQuery = window.matchMedia("(prefers-color-scheme: dark)");
let hostDark = null;
function pageIsDark() {
  const t = prefs.get("theme", "auto");
  return document.body.classList.contains("dark-page") || t === "dark" || (t === "auto" && darkQuery.matches);
}
/* The desktop app paints its title bar to match the page. */
function syncHostTheme() {
  if (!host) return;
  const dark = pageIsDark();
  if (dark !== hostDark) { hostDark = dark; host.postMessage({ type: "theme", dark }); }
}
function applyTheme() {
  const t = prefs.get("theme", "auto");
  if (t === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = t;
  syncHostTheme();
}
darkQuery.addEventListener("change", syncHostTheme);
applyTheme();

/* ---------- helpers ---------- */

async function api(url, options = {}) {
  const r = await fetch(url, options);
  if (!r.ok) {
    let msg = "";
    let body = null;
    try { body = await r.clone().json(); msg = body.error; } catch { msg = await r.text(); }
    const err = new Error(msg || `HTTP ${r.status}`);
    err.body = body;
    throw err;
  }
  if (r.status === 204) return null;
  return (r.headers.get("content-type") || "").includes("json") ? r.json() : r.text();
}

function tpl(id) {
  return $(`#${id}`).content.cloneNode(true);
}

function toast(text, { bad = false, action = null } = {}) {
  const el = document.createElement("div");
  el.className = "toast" + (bad ? " bad" : "");
  const span = document.createElement("span");
  span.textContent = text;
  el.append(span);
  if (action) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = action.label;
    b.onclick = () => { action.run(); el.remove(); };
    el.append(b);
  }
  $("#toasts").append(el);
  setTimeout(() => el.remove(), bad || action ? 7000 : 3500);
}

function camera(slug) {
  return data?.cameras.find((c) => c.slug === slug);
}

/* Every view the system publishes: one per camera lens. */
function views() {
  return (data?.cameras || []).flatMap((c) => c.lenses.map((l) => ({
    slug: c.slug,
    name: c.name,
    lens: l.lens,
    path: l.path,
    lensLabel: l.label,
    title: l.lens ? `${c.name} zoom` : c.name,
    hash: `#/cam/${encodeURIComponent(c.slug)}${l.lens ? "/zoom" : ""}`,
  })));
}

/* The live page of a camera, on one lens or both side by side. */
function liveHash(slug, lens) {
  return `#/cam/${encodeURIComponent(slug)}${lens === BOTH ? "/lado-a-lado" : lens ? "/zoom" : ""}`;
}

function findView(path) {
  return views().find((v) => v.path === path);
}

function when(ts) {
  const d = new Date(ts * 1000);
  const time = d.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? `hoje ${time}` : `${d.toLocaleDateString("pt-BR")} ${time}`;
}

function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "agora";
  if (s < 3600) return `há ${Math.floor(s / 60)} min`;
  if (s < 6 * 3600) return `há ${Math.floor(s / 3600)} h`;
  return when(ts);
}

function stamp() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
}


const CHARGE_TEXT = {
  solar: "Carregando pelo painel solar",
  cable: "Carregando pelo cabo",
  constant: "Ligada na tomada",
  other: "Carregando",
};
const CHARGE_SHORT = { solar: "carregando pelo painel", cable: "carregando pelo cabo", constant: "na tomada", other: "carregando" };

function chargeNote(cam) {
  const src = cam.battery?.source;
  if (src) return CHARGE_SHORT[src] || "carregando";
  return cam.telemetry?.charging ? "carregando" : "";
}

function spanText(hours) {
  if (hours < 1) return `${Math.max(1, Math.round(hours * 60))} min`;
  if (hours < 48) return `${Math.round(hours)} h`;
  return `${Math.round(hours / 24)} dias`;
}

function pct(n) {
  return `${String(Math.round(n * 10) / 10).replace(".", ",")}%`;
}

function batteryBox(cam) {
  const b = cam.battery;
  if (!b || b.level == null) return null;
  const box = el("section", "battery");
  box.setAttribute("aria-label", "Bateria");
  const head = el("div", "bat-head");
  head.append(el("span", "bat-label", "Bateria"));
  const lvl = el("span", "bat-level");
  lvl.append(el("b", "", String(b.level)), "%");
  head.append(lvl);
  const bar = el("div", "bat-bar" + (b.source ? " charging" : b.level <= 20 ? " low" : ""));
  bar.setAttribute("role", "meter");
  bar.setAttribute("aria-label", "Nível da bateria");
  bar.setAttribute("aria-valuemin", "0");
  bar.setAttribute("aria-valuemax", "100");
  bar.setAttribute("aria-valuenow", String(b.level));
  const fill = el("span");
  fill.style.width = `${Math.max(2, Math.min(100, b.level))}%`;
  bar.append(fill);
  box.append(head, bar);

  // where the charge comes from, and since when
  let src = b.source ? CHARGE_TEXT[b.source] || "Carregando" : "Na bateria, sem carregar";
  if (b.source && b.since) src += ` há ${spanText((Date.now() - b.since) / 3600000)}`;
  box.append(el("p", "bat-source" + (b.source ? " on" : ""), src));

  // how fast it charges now (worked out from the levels this PC kept)
  if (b.source && b.source !== "constant") {
    const solar = b.source === "solar";
    const r = b.rate;
    let text;
    if (b.level >= 100) text = "Cheia.";
    else if (!r) text = "Calculando o ritmo da carga: precisa de uns 45 minutos de leituras.";
    else if (r.per_hour >= 0.25) {
      text = `Subindo ${pct(r.per_hour)} por hora. Nesse ritmo, cheia em cerca de ${spanText((100 - b.level) / r.per_hour)}`;
      text += solar ? ", enquanto houver sol." : ".";
    } else if (r.per_hour > -0.25) {
      text = `Estável nas últimas ${spanText(r.hours)}: ${solar ? "o painel está segurando a carga, sem subir" : "a carga não está subindo"}.`;
    } else {
      text = `Caindo ${pct(-r.per_hour)} por hora mesmo assim: ${solar ? "o painel não está dando conta do gasto agora" : "o carregador não está dando conta do gasto"}.`;
    }
    box.append(el("p", "bat-rate", text));
  }

  // battery used per day (from the cloud, the number the official app uses)
  const days = [["Hoje", b.today], ["Ontem", b.yesterday]];
  if (b.average != null) days.push([`Média de ${b.days} dia${b.days === 1 ? "" : "s"}`, b.average]);
  if (days.some(([, v]) => v != null)) {
    box.append(el("p", "bat-sub", "Gasto de bateria por dia"));
    const dl = el("dl", "bat-use");
    for (const [label, v] of days) {
      if (v == null) continue;
      const row = el("div");
      const dd = el("dd", v < 0 ? "gain" : "", v < 0 ? `+${pct(-v)}` : pct(v));
      if (v < 0) dd.title = "O painel ou o cabo puseram de volta mais do que a câmera gastou";
      row.append(el("dt", "", label), dd);
      dl.append(row);
    }
    box.append(dl);
    if (!b.source && b.average > 0.5) {
      box.append(el("p", "bat-rate", `Nesse ritmo, dura uns ${Math.max(1, Math.round(b.level / b.average))} dias.`));
    }
    const high = b.high_use ?? 10;
    let warn = "";
    if (b.today > high) warn = `Hoje já gastou ${b.today}%, acima do normal.`;
    else if (b.yesterday > high) warn = `Ontem gastou ${b.yesterday}%, acima do normal.`;
    if (warn) {
      box.append(el("p", "bat-warn", `${warn} O app oficial avisa quando passa de ${high}% num dia. Muito tempo ao vivo e muitas gravações gastam mais.`));
    }
  } else if (b.use_error) {
    box.append(el("p", "bat-foot", `Sem o gasto por dia agora: ${b.use_error}.`));
  }
  box.append(el("p", "bat-foot", "Potência e tensão a câmera não informa. Ritmo e previsões são calculados neste PC."));
  return box;
}

function vitals(cam, { battery = true } = {}) {
  const t = cam.telemetry || {};
  const parts = [];
  if (battery && t.battery != null) parts.push({ label: "Bateria", value: `${t.battery}%`, extra: chargeNote(cam) });
  if (t.wifi_signal != null) parts.push({ label: "Wi-Fi", value: `${t.wifi_signal}%` });
  if (t.temperature != null) parts.push({ label: "Temperatura", value: `${t.temperature} °C` });
  return parts.map((p) => {
    const s = document.createElement("span");
    s.append(`${p.label} `);
    const b = document.createElement("b");
    b.textContent = p.value;
    s.append(b);
    if (p.extra) {
      const e = document.createElement("span");
      e.className = "charging";
      e.textContent = ` ${p.extra}`;
      s.append(e);
    }
    return s;
  });
}

function saveBlob(blob, filename, kind) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
  // The Windows app saves into Imagens/Vídeos and answers with a "saved" message.
  if (!host) toast(kind === "clip" ? "Vídeo salvo na pasta de downloads" : "Foto salva na pasta de downloads");
}

function toggleFullscreen(el, video) {
  if (document.fullscreenElement) document.exitFullscreen();
  else if (el.requestFullscreen) el.requestFullscreen();
  else video?.webkitEnterFullscreen?.();
}

async function load() {
  data = await api("/api/cameras");
  const link = data.link || {};
  const el = $("#link-state");
  el.classList.toggle("bad", link.control_session === "error");
  el.textContent = link.control_session === "connected" ? ""
    : link.control_session === "error" ? "Sem conexão com a nuvem Baseus: os controles não funcionam agora"
    : "Conectando à nuvem Baseus";
  const acc = data.account || {};
  const accLink = $("#account-link");
  accLink.classList.toggle("bad", acc.session === "ended");
  accLink.title = acc.email
    ? `Conta Baseus em uso: ${acc.email}${acc.session === "ended" ? ". A nuvem encerrou a sessão deste PC." : ""}`
    : "Conta Baseus";
  checkEvents();
  return data;
}

function checkEvents() {
  for (const cam of data.cameras) {
    for (const ev of cam.events || []) {
      if (seenEvents.has(ev.id)) continue;
      seenEvents.add(ev.id);
      if (firstLoad) continue;
      toast(`Movimento em ${cam.name}`, { action: { label: "Ver", run: () => { location.hash = `#/cam/${encodeURIComponent(cam.slug)}`; } } });
      // The Windows app shows its own notifications, even with the window closed.
      if (!host && "Notification" in window && Notification.permission === "granted") {
        new Notification(`Movimento em ${cam.name}`, {
          body: when(ev.at),
          icon: ev.has_image ? `/api/cameras/${cam.slug}/events/${ev.id}.jpg` : "icon-192.png",
          tag: ev.id,
        });
      }
    }
  }
  firstLoad = false;
}

/* ---------- video: one WebRTC (WHEP) connection ---------- */

class Peer {
  constructor(path) {
    this.path = path;
    this.pc = null;
    this.location = null;
    this.closed = false;
    this.abort = new AbortController();
    this.downTimer = null;
    this.onstream = null;
    this.ondead = null;
  }

  async start() {
    const pc = this.pc = new RTCPeerConnection();
    pc.addTransceiver("video", { direction: "recvonly" });
    pc.addTransceiver("audio", { direction: "recvonly" });
    const stream = new MediaStream();
    pc.ontrack = (e) => {
      stream.addTrack(e.track);
      this.onstream?.(stream);
    };
    pc.onconnectionstatechange = () => {
      if (this.closed) return;
      clearTimeout(this.downTimer);
      if (pc.connectionState === "failed") this.die("a conexão caiu");
      // "disconnected" often heals by itself (network blip, window moved): wait first.
      else if (pc.connectionState === "disconnected") this.downTimer = setTimeout(() => this.die("a conexão caiu"), 6000);
    };
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise((resolve) => {
      if (pc.iceGatheringState === "complete") return resolve();
      const t = setTimeout(resolve, 2500);
      pc.addEventListener("icegatheringstatechange", () => {
        if (pc.iceGatheringState === "complete") { clearTimeout(t); resolve(); }
      });
    });
    if (this.closed) return;
    const r = await fetch(`/api/webrtc/${encodeURIComponent(this.path)}`, {
      method: "POST",
      headers: { "Content-Type": "application/sdp" },
      body: pc.localDescription.sdp,
      signal: this.abort.signal,
    });
    if (r.status !== 201) throw new Error((await r.text()).trim() || `HTTP ${r.status}`);
    this.location = r.headers.get("Location");
    if (this.closed) { this.close(); return; }
    await pc.setRemoteDescription({ type: "answer", sdp: await r.text() });
  }

  die(why) {
    if (!this.closed) this.ondead?.(why);
  }

  async framesDecoded() {
    if (!this.pc) return 0;
    let n = 0;
    (await this.pc.getStats()).forEach((s) => {
      if (s.type === "inbound-rtp" && s.kind === "video") n = s.framesDecoded || 0;
    });
    return n;
  }

  close() {
    this.closed = true;
    clearTimeout(this.downTimer);
    this.abort.abort();
    if (this.pc) this.pc.close();
    if (this.location) fetch(this.location, { method: "DELETE", keepalive: true }).catch(() => {});
    this.location = null;
  }
}

/* ---------- video: a surface that stays connected ---------- */

const feeds = new Set();
let suspended = false; // page hidden for longer than HIDDEN_GRACE_MS
let idle = false;      // nobody used the page for IDLE_MS: video paused until they do
const talkers = new Set(); // talk sessions in progress (they keep the video on)

class Feed {
  constructor(root, path, opts = {}) {
    this.root = root;
    this.video = $("video", root);
    this.video.poster = posterOf(path);
    this.stateEl = $(".state", root);
    this.veil = $(".veil", root);
    this.veilText = $(".veil p", root);
    this.retryBtn = $(".retry", root);
    this.opts = opts;
    this.path = path;
    this.peer = null;
    this.live = false;
    this.everLive = false;
    this.failures = 0;
    this.retryTimer = null;
    this.stopped = false;
    this.video.addEventListener("playing", () => this.markLive());
    if (this.retryBtn) this.retryBtn.onclick = () => {
      if (idle) { wakeFromIdle(); return; }
      if (this.peer) return;
      this.failures = 0;
      this.connect();
    };
    this.watchdog = setInterval(() => this.check(), 3000);
    feeds.add(this);
    this.connect();
  }

  setPath(path) {
    this.path = path;
    this.video.poster = posterOf(path);
    this.everLive = false;
    this.failures = 0;
    this.video.srcObject = null;
    this.connect();
  }

  connect() {
    clearTimeout(this.retryTimer);
    if (this.peer) this.peer.close();
    this.peer = null;
    this.live = false;
    if (this.stopped || suspended) return;
    if (idle) { this.show("paused"); return; }
    const peer = this.peer = new Peer(this.path);
    this.startedAt = performance.now();
    this.lastFrames = -1;
    this.lastProgress = performance.now();
    this.show(this.everLive ? "reconnecting" : "connecting");
    peer.onstream = (stream) => {
      if (peer !== this.peer) return;
      if (this.video.srcObject !== stream) { this.video.srcObject = stream; this.play(); }
    };
    peer.ondead = (why) => { if (peer === this.peer) this.fail(why); };
    peer.start().catch((err) => {
      if (peer === this.peer && !peer.closed) this.fail(err.message);
    });
  }

  play() {
    this.video.play().catch(() => {
      // Browsers block sound until the person has clicked on the page.
      if (!this.video.muted) {
        this.video.muted = true;
        this.video.play().catch(() => {});
        toast("Clique em Som para ouvir");
      }
    });
  }

  markLive() {
    if (!this.peer) return;
    this.live = true;
    this.everLive = true;
    this.failures = 0;
    this.show("live");
    this.opts.onLive?.(this);
  }

  async check() {
    if (!this.peer || this.stopped) return;
    const now = performance.now();
    if (!this.live) {
      if (now - this.startedAt > FIRST_FRAME_MS) this.fail("a câmera não mandou imagem");
      return;
    }
    let frames;
    try { frames = await this.peer.framesDecoded(); } catch { return; }
    if (frames !== this.lastFrames) { this.lastFrames = frames; this.lastProgress = now; }
    else if (now - this.lastProgress > STALL_MS) this.fail("a imagem parou");
  }

  fail(why) {
    if (this.peer) { this.peer.close(); this.peer = null; }
    this.live = false;
    this.failures += 1;
    if (this.failures > MAX_FAILURES) {
      this.show("error", `Sem imagem: ${why}. A câmera pode estar sem bateria ou sem Wi-Fi.`);
      return;
    }
    this.show(this.everLive ? "reconnecting" : "connecting");
    this.retryTimer = setTimeout(() => this.connect(), Math.min(1500 * 2 ** (this.failures - 1), 12000));
  }

  show(kind, text = "") {
    this.kind = kind;
    if (this.stateEl) {
      this.stateEl.classList.toggle("live-now", kind === "live");
      this.stateEl.classList.toggle("warn", kind === "reconnecting");
      this.stateEl.textContent = { live: "Ao vivo", connecting: "Conectando", reconnecting: "Reconectando", error: "Parado", paused: "Pausado" }[kind];
    }
    // While reconnecting, keep the last frame on screen instead of covering it.
    const hasFrame = !!this.video.srcObject && this.video.videoWidth > 0;
    const veilOn = kind === "error" || kind === "connecting" || kind === "paused" || (kind === "reconnecting" && !hasFrame);
    if (this.veil) {
      this.veil.hidden = !veilOn;
      this.veil.classList.toggle("error", kind === "error");
    }
    if (this.veilText) {
      this.veilText.textContent = kind === "error" ? text
        : kind === "paused" ? "Pausado para a câmera voltar a dormir e poupar bateria."
        : (this.opts.wakeText || "Acordando a câmera. Leva de 5 a 15 segundos.");
    }
    if (this.retryBtn) {
      this.retryBtn.hidden = kind !== "error" && kind !== "paused";
      this.retryBtn.textContent = kind === "paused" ? "Continuar ao vivo" : "Tentar de novo";
    }
    this.opts.onState?.(kind);
  }

  suspend() {
    clearTimeout(this.retryTimer);
    if (this.peer) { this.peer.close(); this.peer = null; }
    this.live = false;
  }

  resume() {
    if (!this.stopped && !this.peer && this.kind !== "error") this.connect();
  }

  pause() {
    this.suspend();
    this.show("paused");
  }

  snapshot(width) {
    const v = this.video;
    if (!v.videoWidth) return null;
    const w = width || v.videoWidth;
    const h = Math.round(w * v.videoHeight / v.videoWidth);
    const c = document.createElement("canvas");
    c.width = w;
    c.height = h;
    c.getContext("2d").drawImage(v, 0, 0, w, h);
    return c;
  }

  destroy() {
    this.stopped = true;
    clearInterval(this.watchdog);
    clearTimeout(this.retryTimer);
    if (this.peer) this.peer.close();
    this.peer = null;
    feeds.delete(this);
    if (soundFeed === this) soundFeed = null;
    this.video.srcObject = null;
  }
}

/* Only one video plays sound at a time. */
let soundFeed = null;
function setSound(feed, on) {
  if (on) {
    feeds.forEach((f) => { if (f !== feed) f.video.muted = true; });
    soundFeed = feed;
    feed.video.muted = false;
    feed.play();
  } else {
    feed.video.muted = true;
    if (soundFeed === feed) soundFeed = null;
  }
}

function bindSoundButton(feed, button, onChange) {
  const sync = () => {
    const on = !feed.video.muted;
    button.setAttribute("aria-pressed", String(on));
    $("use", button).setAttribute("href", on ? "#i-sound-on" : "#i-sound-off");
    onChange?.(on);
  };
  feed.video.addEventListener("volumechange", sync);
  sync();
}

function saveThumb(feed) {
  const v = findView(feed.path);
  const c = v && feed.snapshot(960);
  if (!c) return;
  c.toBlob((blob) => {
    if (!blob) return;
    // No keepalive: it caps the body at 64 KB, and a frame is bigger than that.
    fetch(`/api/cameras/${v.slug}/thumb.jpg?lens=${v.lens}`, { method: "PUT", body: blob }).then((r) => {
      const cam = r.ok && camera(v.slug);
      if (!cam) return;
      const at = Math.floor(Date.now() / 1000);
      const lens = cam.lenses.find((l) => l.lens === v.lens);
      if (lens) lens.thumb_at = at;
      if (v.lens === 0) { cam.has_thumb = true; cam.thumb_at = at; }
    }).catch(() => {});
  }, "image/jpeg", 0.8);
}

/* The last frame shown of a lens, kept on screen while the camera wakes up. */
function posterOf(path) {
  const v = findView(path);
  const lens = v && camera(v.slug)?.lenses.find((l) => l.lens === v.lens);
  return lens?.thumb_at ? `/api/cameras/${v.slug}/thumb.jpg?lens=${v.lens}&v=${lens.thumb_at}` : "";
}

/* Save the frame a few seconds after the picture comes in (the first frames can be grey). */
const saveThumbSoon = (feed) => setTimeout(() => { if (feed.live) saveThumb(feed); }, 4000);

/* The lens buttons of a camera: each lens, then both side by side. */
function lensChoices(cam) {
  const list = cam.lenses.map((l) => ({ lens: l.lens, label: l.label, icon: l.lens ? "fov-zoom" : "fov-wide" }));
  if (cam.lenses.length > 1) list.push({ lens: BOTH, label: BOTH_LABEL, icon: "fov-both" });
  return list;
}

/* Two lens pictures in one, the second scaled to the height of the first. */
function sideBySide(a, b) {
  if (!a || !b) return null;
  const bw = Math.round(b.width * a.height / b.height);
  const c = document.createElement("canvas");
  c.width = a.width + bw;
  c.height = a.height;
  const g = c.getContext("2d");
  g.drawImage(a, 0, 0);
  g.drawImage(b, a.width, 0, bw, a.height);
  return c;
}

function openFloat(feed, v) {
  if (host) {
    host.postMessage({ type: "float", path: v.path, title: v.title });
  } else if (document.pictureInPictureEnabled && feed.video.readyState >= 2) {
    feed.video.requestPictureInPicture().catch((err) => toast(`Não deu para abrir a janela flutuante: ${err.message}`, { bad: true }));
  } else {
    window.open(`#/mini/${encodeURIComponent(v.path)}`, `mini-${v.path}`, "popup,width=640,height=360");
  }
}

/* Hidden pages keep their video for a while: dragging a tab to another
   window or screen hides it for a moment, and that must not reconnect. */
let hideTimer = null;
function armHideTimer() {
  clearTimeout(hideTimer);
  hideTimer = setTimeout(() => {
    if (!document.hidden || document.pictureInPictureElement || recording) return;
    suspended = true;
    feeds.forEach((f) => f.suspend());
  }, HIDDEN_GRACE_MS);
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    armHideTimer();
    return;
  }
  clearTimeout(hideTimer);
  if (suspended) {
    suspended = false;
    feeds.forEach((f) => f.resume());
  } else {
    feeds.forEach((f) => { if (f.video.paused && f.video.srcObject) f.play(); });
  }
  if (data) poll();
});
document.addEventListener("leavepictureinpicture", () => { if (document.hidden) armHideTimer(); }, true);
window.addEventListener("pagehide", () => feeds.forEach((f) => f.peer?.close()));

/* Live video left open with nobody using the page (a window behind others,
   a tablet on the wall) keeps the cameras awake and drains their batteries.
   After IDLE_MS without a touch, click or key, the video pauses; the next
   touch, click or key brings it back. Moving the mouse only keeps it going. */
let idleTimer = null;
function armIdle() {
  clearTimeout(idleTimer);
  idleTimer = setTimeout(goIdle, IDLE_MS);
}
function goIdle() {
  const busy = recording || talkers.size > 0 || document.pictureInPictureElement;
  if (busy || ![...feeds].some((f) => f.peer)) { armIdle(); return; }
  idle = true;
  feeds.forEach((f) => f.pause());
}
function wakeFromIdle() {
  armIdle();
  if (!idle) return;
  idle = false;
  if (!suspended) feeds.forEach((f) => { f.failures = 0; f.resume(); });
}
let lastMove = 0;
window.addEventListener("pointermove", () => {
  const now = performance.now();
  if (!idle && now - lastMove > 5000) { lastMove = now; armIdle(); }
}, { passive: true });
for (const type of ["pointerdown", "keydown", "wheel", "hashchange"]) {
  window.addEventListener(type, wakeFromIdle, { capture: true, passive: true });
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) wakeFromIdle(); }, true);
armIdle();

/* ---------- talking through the camera ---------- */

/* Microphone -> WebSocket (16 kHz PCM) -> the app -> the camera's speaker. */
class Talker {
  constructor(slug, { onState, onLevel }) {
    this.slug = slug;
    this.onState = onState;
    this.onLevel = onLevel;
    this.state = "idle"; // idle | opening | talking
  }

  get active() { return this.state !== "idle"; }

  set(state, error = null) {
    this.state = state;
    if (state === "idle") talkers.delete(this); else talkers.add(this);
    this.onState(state, error);
  }

  async start() {
    if (this.active) return;
    this.set("opening");
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        const secure = secureAddress();
        throw new Error(window.isSecureContext ? "este navegador não dá acesso ao microfone"
          : secure ? `por este endereço o navegador não libera o microfone. Abra ${secure}`
          : "o navegador só libera o microfone no próprio PC ou num endereço https");
      }
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      });
      this.stream = stream;
      if (this.state !== "opening") { this.cleanup(); return; } // stopped while the browser asked
      this.ctx = new AudioContext();
      await this.ctx.audioWorklet.addModule("mic-worklet.js");
      await this.ctx.resume();
      if (this.state !== "opening") { this.cleanup(); return; }
      this.node = new AudioWorkletNode(this.ctx, "mic-pcm", { numberOfInputs: 1, numberOfOutputs: 0 });
      this.ctx.createMediaStreamSource(stream).connect(this.node);
      this.node.port.onmessage = (e) => {
        if (this.state !== "talking") return;
        this.onLevel(e.data.level);
        const ws = this.ws;
        if (ws?.readyState === WebSocket.OPEN && ws.bufferedAmount < 64000) ws.send(e.data.pcm);
      };
      const proto = location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${proto}://${location.host}/api/cameras/${encodeURIComponent(this.slug)}/talk`);
      ws.binaryType = "arraybuffer";
      ws.onmessage = (e) => {
        let msg = {};
        try { msg = JSON.parse(e.data); } catch { return; }
        if (msg.state === "talking" && this.state === "opening") {
          this.set("talking");
          this.timer = setTimeout(() => this.stop(), TALK_MAX_MS);
        } else if (msg.state === "error") {
          this.fail(msg.error);
        }
      };
      ws.onclose = () => { if (this.ws === ws && this.active) this.fail("a conexão com o sistema caiu"); };
      this.ws = ws;
    } catch (err) {
      this.fail(micError(err));
    }
  }

  stop() {
    if (!this.active) return;
    this.cleanup();
    this.set("idle");
  }

  fail(error) {
    if (!this.active) return;
    this.cleanup();
    this.set("idle", error);
  }

  cleanup() {
    clearTimeout(this.timer);
    const ws = this.ws;
    this.ws = null;
    if (ws && ws.readyState <= WebSocket.OPEN) ws.close();
    this.node?.port && (this.node.port.onmessage = null);
    this.node?.disconnect();
    this.node = null;
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
    this.ctx?.close().catch(() => {});
    this.ctx = null;
    this.onLevel(0);
  }
}

/* The same page on the app's https address, where phones allow the microphone. */
function secureAddress() {
  if (window.isSecureContext || !data?.https_port) return null;
  return `https://${location.hostname}:${data.https_port}/${location.hash}`;
}

function micError(err) {
  const name = err?.name || "";
  if (name === "NotAllowedError" || name === "SecurityError") {
    return "o microfone foi bloqueado. Libere o microfone para este app nas permissões do navegador "
      + "e em Configurações do Windows → Privacidade e segurança → Microfone";
  }
  if (name === "NotFoundError" || name === "OverconstrainedError") return "nenhum microfone encontrado neste aparelho";
  if (name === "NotReadableError") return "o microfone está em uso por outro programa";
  return err?.message || String(err);
}

/* The talk button: tap to start and tap to stop, or hold while talking. */
function attachTalk(slug) {
  const btn = $("#talk");
  const label = $("#talk-label");
  const level = $("#talk-level");
  const hint = $("#talk-hint");
  let downAt = null;
  let wasActive = false;
  let held = false;

  const talker = new Talker(slug, {
    onState(state, error) {
      btn.setAttribute("aria-pressed", String(state === "talking"));
      btn.setAttribute("aria-busy", String(state === "opening"));
      label.textContent = state === "opening" ? "Abrindo o alto-falante da câmera"
        : state === "talking" ? (held ? "Falando. Solte para parar" : "Falando. Toque para parar")
        : "Falar pela câmera";
      if (error) toast(`Não deu para falar pela câmera: ${error}`, { bad: true });
    },
    onLevel(v) { level.style.transform = `scaleX(${Math.min(1, Math.sqrt(v) * 1.4)})`; },
  });

  btn.onpointerdown = (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    try { btn.setPointerCapture(e.pointerId); } catch { /* keeps working without capture */ }
    wasActive = talker.active;
    downAt = performance.now();
    held = false;
    if (!wasActive) {
      talker.start();
      setTimeout(() => {
        if (downAt !== null && talker.active) {
          held = true;
          talker.onState(talker.state); // relabel: "Solte para parar"
        }
      }, TALK_HOLD_MS);
    }
  };
  const release = () => {
    if (downAt === null) return;
    const long = performance.now() - downAt > TALK_HOLD_MS;
    downAt = null;
    if (wasActive || long) talker.stop();
    held = false;
  };
  btn.onpointerup = release;
  btn.onpointercancel = release;
  btn.onclick = (e) => { // keyboard (Enter, Space): toggle
    if (e.detail !== 0) return;
    if (talker.active) talker.stop(); else talker.start();
  };
  if (!navigator.mediaDevices?.getUserMedia && !window.isSecureContext) {
    const secure = secureAddress();
    if (secure) {
      const a = document.createElement("a");
      a.href = secure;
      a.textContent = "o endereço seguro";
      hint.replaceChildren("Por este endereço o navegador não libera o microfone. Para falar, abra ", a,
        " (na primeira vez, toque em Avançado e depois em Continuar).");
    } else {
      hint.textContent = "Por este endereço o navegador não libera o microfone (só no próprio PC ou em https). Para falar, use o app no PC.";
    }
  }
  return talker;
}

/* ---------- recording ---------- */

let recording = false;

function makeRecorder(feed, filename, onChange) {
  const types = ["video/mp4;codecs=avc1.640028,opus", "video/mp4", "video/webm;codecs=h264,opus", "video/webm;codecs=vp8,opus", "video/webm"];
  const mime = window.MediaRecorder ? types.find((t) => MediaRecorder.isTypeSupported(t)) : null;
  let rec = null;
  let chunks = [];
  let started = 0;
  let tick = null;
  return {
    get active() { return !!rec; },
    start() {
      const stream = feed.video.srcObject;
      if (!stream || !feed.live) return toast("Espere a imagem aparecer para gravar", { bad: true });
      if (!mime) return toast("Este navegador não grava vídeo", { bad: true });
      try {
        rec = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 8000000, audioBitsPerSecond: 64000 });
      } catch (err) {
        rec = null;
        return toast(`Não deu para gravar: ${err.message}`, { bad: true });
      }
      chunks = [];
      started = Date.now();
      rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
      rec.onstop = () => {
        const type = rec.mimeType || mime;
        saveBlob(new Blob(chunks, { type }), `${filename()}.${type.includes("mp4") ? "mp4" : "webm"}`, "clip");
        rec = null;
        recording = false;
        clearInterval(tick);
        onChange(false, 0);
      };
      rec.start(1000);
      recording = true;
      tick = setInterval(() => onChange(true, Date.now() - started), 500);
      onChange(true, 0);
    },
    stop() {
      if (rec && rec.state !== "inactive") rec.stop();
    },
  };
}

/* ---------- digital zoom (wheel, drag, pinch, double click) ---------- */

function attachZoom(screen, target, chip) {
  let s = 1, tx = 0, ty = 0;
  const pointers = new Map();
  let pinch = null, drag = null, lastTap = 0, lastTapAt = null;
  const box = () => screen.getBoundingClientRect();
  const fromCenter = (x, y) => { const r = box(); return [x - r.left - r.width / 2, y - r.top - r.height / 2]; };
  const blocked = (e) => e.target.closest("button, a, input, .veil:not([hidden])");

  function apply() {
    const r = box();
    const mx = (s - 1) * r.width / 2, my = (s - 1) * r.height / 2;
    tx = Math.max(-mx, Math.min(mx, tx));
    ty = Math.max(-my, Math.min(my, ty));
    target.style.transform = s > 1 ? `translate(${tx}px, ${ty}px) scale(${s})` : "";
    screen.classList.toggle("zoomed", s > 1);
    chip.hidden = s <= 1;
    chip.textContent = `${s.toFixed(1).replace(".", ",")}x`;
  }
  // Zoom to `ns`, keeping the point (cx, cy) (from the center) where it is.
  function zoomAt(ns, cx = 0, cy = 0) {
    ns = Math.max(1, Math.min(6, ns));
    if (ns < 1.03) ns = 1;
    tx = cx - (cx - tx) * ns / s;
    ty = cy - (cy - ty) * ns / s;
    s = ns;
    if (s === 1) { tx = 0; ty = 0; }
    apply();
  }

  screen.addEventListener("wheel", (e) => {
    if (blocked(e)) return;
    e.preventDefault();
    zoomAt(s * Math.exp(-e.deltaY * 0.0015), ...fromCenter(e.clientX, e.clientY));
  }, { passive: false });
  screen.addEventListener("dblclick", (e) => {
    if (blocked(e)) return;
    zoomAt(s > 1 ? 1 : 2.5, ...fromCenter(e.clientX, e.clientY));
  });
  screen.addEventListener("pointerdown", (e) => {
    if (blocked(e)) return;
    pointers.set(e.pointerId, [e.clientX, e.clientY]);
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinch = { d: Math.hypot(a[0] - b[0], a[1] - b[1]) || 1, s };
      drag = null;
    } else if (s > 1) {
      drag = { x: e.clientX, y: e.clientY, tx, ty };
      screen.setPointerCapture(e.pointerId);
    }
    if (e.pointerType === "touch" && pointers.size === 1) {
      const now = Date.now();
      if (now - lastTap < 300 && lastTapAt && Math.hypot(e.clientX - lastTapAt[0], e.clientY - lastTapAt[1]) < 40) {
        zoomAt(s > 1 ? 1 : 2.5, ...fromCenter(e.clientX, e.clientY));
        lastTap = 0;
      } else {
        lastTap = now;
        lastTapAt = [e.clientX, e.clientY];
      }
    }
  });
  screen.addEventListener("pointermove", (e) => {
    if (!pointers.has(e.pointerId)) return;
    pointers.set(e.pointerId, [e.clientX, e.clientY]);
    if (pinch && pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      zoomAt(pinch.s * Math.hypot(a[0] - b[0], a[1] - b[1]) / pinch.d, ...fromCenter((a[0] + b[0]) / 2, (a[1] + b[1]) / 2));
    } else if (drag) {
      tx = drag.tx + e.clientX - drag.x;
      ty = drag.ty + e.clientY - drag.y;
      apply();
    }
  });
  const up = (e) => {
    pointers.delete(e.pointerId);
    if (pointers.size < 2) pinch = null;
    if (!pointers.size) drag = null;
  };
  screen.addEventListener("pointerup", up);
  screen.addEventListener("pointercancel", up);
  window.addEventListener("resize", apply);
  chip.onclick = () => zoomAt(1);
  return {
    reset: () => zoomAt(1),
    by: (f) => zoomAt(s * f),
    detach: () => window.removeEventListener("resize", apply),
  };
}

/* ---------- charts (Gráficos): battery and detections ---------- */

const CHART_PERIODS = [{ days: 7, name: "7 dias" }, { days: 30, name: "30 dias" }];
// Fixed slot order (validated on the page background): a camera keeps its
// color whatever the filter; the detection types use three other slots.
const KINDS = [
  { kind: "person", name: "Pessoas", color: "var(--kind-person)" },
  { kind: "vehicle", name: "Veículos", color: "var(--kind-vehicle)" },
  { kind: "motion", name: "Outros movimentos", color: "var(--kind-motion)" },
];
const DAY_MS = 86400000;
const SVG_NS = "http://www.w3.org/2000/svg";
const numFmt = new Intl.NumberFormat("pt-BR");
const decFmt = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 1 });
const weekdayFmt = new Intl.DateTimeFormat("pt-BR", { weekday: "short" });
const dayMonthFmt = new Intl.DateTimeFormat("pt-BR", { day: "2-digit", month: "2-digit" });
const timeFmt = new Intl.DateTimeFormat("pt-BR", { hour: "2-digit", minute: "2-digit" });

function svgEl(name, attrs = {}, parent = null) {
  const el = document.createElementNS(SVG_NS, name);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  parent?.append(el);
  return el;
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
const camColor = (slug) => `var(--cam-${Math.min(Math.max(0, data.cameras.findIndex((c) => c.slug === slug)), 4) + 1})`;
const dayStart = (t) => { const d = new Date(t); d.setHours(0, 0, 0, 0); return d.getTime(); };
const addDays = (t, n) => { const d = new Date(t); d.setDate(d.getDate() + n); return d.getTime(); };
const weekday = (t) => weekdayFmt.format(t).replace(".", "");
const dayName = (t) => `${weekday(t)}, ${dayMonthFmt.format(t)}`;

/* Round axis top and step for counts: 1, 2 or 5 times a power of ten. */
function niceScale(max, ticks = 4) {
  if (max <= 0) return { top: ticks, step: 1 };
  const raw = max / ticks;
  const p = 10 ** Math.floor(Math.log10(raw));
  const step = Math.max(1, [1, 2, 5, 10].map((m) => m * p).find((s) => s >= raw));
  return { top: Math.ceil(max / step) * step, step };
}

/* Battery dropped per day over the points, leaving out the recharges. */
function drainPerDay(points) {
  if (points.length < 2) return null;
  const span = (points.at(-1)[0] - points[0][0]) / DAY_MS;
  if (span < 1) return null;
  let drop = 0;
  for (let i = 1; i < points.length; i++) drop += Math.max(0, points[i - 1][1] - points[i][1]);
  return drop / span;
}

/* One tooltip per chart block: the value leads, a line key names the series. */
function makeTip(host) {
  const tip = el("div", "chart-tip");
  tip.hidden = true;
  tip.setAttribute("aria-hidden", "true");
  host.append(tip);
  return {
    show(x, y, title, rows) {
      tip.replaceChildren(el("div", "tip-title", title));
      for (const r of rows) {
        const row = el("div", r.total ? "tip-row total" : "tip-row");
        const key = el("span", "key-line");
        if (r.color) key.style.background = r.color;
        else key.style.visibility = "hidden";
        row.append(key, el("b", "", r.value), el("span", "", r.name));
        tip.append(row);
      }
      tip.hidden = false;
      const w = tip.offsetWidth;
      const left = x + 16 + w > host.clientWidth ? x - 16 - w : x + 16;
      tip.style.left = `${Math.max(0, left)}px`;
      tip.style.top = `${Math.max(0, y)}px`;
    },
    hide() { tip.hidden = true; },
  };
}

/* Keyboard twin of the hover: arrows move, Home/End jump, Escape leaves. */
function keyStepper(svg, count, start, show, hide) {
  let at = -1;
  svg.setAttribute("tabindex", "0");
  svg.addEventListener("focus", () => { at = at < 0 ? start : at; show(at); });
  svg.addEventListener("blur", () => hide());
  svg.addEventListener("keydown", (e) => {
    const moves = { ArrowLeft: -1, ArrowRight: 1, Home: -Infinity, End: Infinity };
    if (e.key === "Escape") { hide(); return; }
    if (!(e.key in moves)) return;
    e.preventDefault();
    at = Math.max(0, Math.min(count - 1, at + moves[e.key]));
    show(at);
  });
}

/* ---- battery: one line per camera, 0-100 % ---- */
function drawBattery(box, series, from, to, tip) {
  const W = Math.max(300, box.clientWidth);
  const H = 240;
  const m = { l: 40, r: 12, t: 12, b: 26 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const x = (t) => m.l + (t - from) / (to - from) * pw;
  const y = (v) => m.t + (1 - v / 100) * ph;
  const svg = svgEl("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, width: W, height: H, role: "img" });
  svg.setAttribute("aria-label", `Bateria de ${series.map((s) => s.name).join(" e ")}. Use as setas para ler cada ponto.`);

  for (const v of [0, 25, 50, 75, 100]) {
    svgEl("line", { class: v ? "grid" : "base", x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }, svg);
    svgEl("text", { x: m.l - 8, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = `${v}%`;
  }
  const days = Math.round((to - from) / DAY_MS);
  const every = days <= 8 ? 1 : Math.max(1, Math.ceil(days / Math.max(1, Math.floor(pw / 56))));
  for (let d = dayStart(to), i = 0; d >= from; d = addDays(d, -1), i++) {
    if (i % every) continue;
    svgEl("line", { class: "grid", x1: x(d), x2: x(d), y1: m.t, y2: m.t + ph }, svg);
    svgEl("text", { x: x(d) + 3, y: H - 8 }, svg).textContent = days <= 8 ? weekday(d) : dayMonthFmt.format(d);
  }

  const drawn = series.filter((s) => s.points.length);
  for (const s of drawn) {
    const pts = s.points.map(([t, v]) => [x(t), y(v)]);
    if (drawn.length === 1) {
      svgEl("path", { class: "area", d: `M${pts[0][0]},${y(0)} ${pts.map((p) => `L${p[0]},${p[1]}`).join(" ")} L${pts.at(-1)[0]},${y(0)}Z` }, svg).style.fill = s.color;
    }
    svgEl("path", { class: "line", d: `M${pts.map((p) => `${p[0]},${p[1]}`).join(" L")}` }, svg).style.stroke = s.color;
    svgEl("circle", { class: "dot", cx: pts.at(-1)[0], cy: pts.at(-1)[1], r: 4 }, svg).style.fill = s.color;
  }

  // Crosshair: snaps to the nearest moment any camera has a reading.
  const times = [...new Set(drawn.flatMap((s) => s.points.map((p) => p[0])))].sort((a, b) => a - b);
  const cross = svgEl("g", { class: "cross" }, svg);
  cross.style.display = "none";
  const hair = svgEl("line", { class: "hair", y1: m.t, y2: m.t + ph }, cross);
  const marks = drawn.map((s) => { const c = svgEl("circle", { class: "dot", r: 4 }, cross); c.style.fill = s.color; return c; });
  const valueAt = (s, t) => { let v = null; for (const p of s.points) { if (p[0] <= t) v = p[1]; else break; } return v ?? s.points[0][1]; };
  function show(i) {
    const t = times[i];
    if (t == null) return;
    cross.style.display = "";
    hair.setAttribute("x1", x(t));
    hair.setAttribute("x2", x(t));
    const rows = drawn.map((s, k) => {
      const v = valueAt(s, t);
      marks[k].setAttribute("cx", x(t));
      marks[k].setAttribute("cy", y(v));
      return { color: s.color, value: `${v}%`, name: s.name };
    });
    // The cloud keeps one level per day, placed at the end of that day.
    const d = new Date(t);
    const when = d.getHours() === 23 && d.getMinutes() === 59 ? "fim do dia" : timeFmt.format(t);
    tip.show(x(t) * box.clientWidth / W, m.t, `${dayName(t)}, ${when}`, rows);
  }
  function hide() { cross.style.display = "none"; tip.hide(); }
  if (times.length) {
    const hit = svgEl("rect", { class: "hit", x: m.l, y: m.t, width: pw, height: ph }, svg);
    hit.addEventListener("pointermove", (e) => {
      const r = svg.getBoundingClientRect();
      const t = from + ((e.clientX - r.left) * W / r.width - m.l) / pw * (to - from);
      let best = 0;
      for (let i = 1; i < times.length; i++) if (Math.abs(times[i] - t) < Math.abs(times[best] - t)) best = i;
      show(best);
    });
    hit.addEventListener("pointerleave", hide);
    keyStepper(svg, times.length, times.length - 1, show, hide);
  }
  return svg;
}

/* ---- detections: stacked columns, one per day or per hour ---- */
function drawStacked(box, bands, tip, { labelEvery, valueLabels }) {
  const W = Math.max(300, box.clientWidth);
  const H = 220;
  const m = { l: 36, r: 8, t: 20, b: 26 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const { top, step } = niceScale(Math.max(...bands.map((b) => b.total)));
  const bandW = pw / bands.length;
  const barW = Math.min(24, Math.max(3, bandW * 0.62));
  const y = (v) => m.t + (1 - v / top) * ph;
  const svg = svgEl("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, width: W, height: H, role: "img" });

  for (let v = 0; v <= top; v += step) {
    svgEl("line", { class: v ? "grid" : "base", x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }, svg);
    svgEl("text", { x: m.l - 8, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = numFmt.format(v);
  }
  const every = labelEvery(pw);
  const maxTotal = Math.max(...bands.map((b) => b.total));
  const peak = bands.findIndex((b) => b.total === maxTotal && maxTotal > 0);
  const glow = svgEl("rect", { class: "band-glow", y: m.t, height: ph, width: bandW }, svg);
  glow.style.display = "none";

  bands.forEach((b, i) => {
    const cx = m.l + bandW * (i + 0.5);
    const bx = cx - barW / 2;
    let base = 0;
    const parts = KINDS.map((k) => ({ k, v: b.values[k.kind] || 0 })).filter((p) => p.v > 0);
    parts.forEach((p, j) => {
      const yTop = y(base + p.v), yBottom = y(base);
      const last = j === parts.length - 1;
      // 2px of background between stacked parts; the top part gets the rounded end.
      const h = Math.max(1, yBottom - yTop - (j > 0 ? 2 : 0));
      const yb = yTop + h;
      const r = last ? Math.min(4, h, barW / 2) : 0;
      svgEl("path", { class: "seg", d: `M${bx},${yb} L${bx},${yTop + r} Q${bx},${yTop} ${bx + r},${yTop} L${bx + barW - r},${yTop} Q${bx + barW},${yTop} ${bx + barW},${yTop + r} L${bx + barW},${yb} Z` }, svg).style.fill = p.k.color;
      base += p.v;
    });
    if (b.total && (valueLabels === "all" || i === peak)) {
      svgEl("text", { class: "value", x: cx, y: y(b.total) - 6, "text-anchor": "middle" }, svg).textContent = numFmt.format(b.total);
    }
    if ((bands.length - 1 - i) % every === 0 || every === 1) {
      svgEl("text", { x: cx, y: H - 8, "text-anchor": "middle" }, svg).textContent = b.label;
    }
  });

  function show(i) {
    const b = bands[i];
    glow.style.display = "";
    glow.setAttribute("x", m.l + bandW * i);
    const rows = KINDS.map((k) => ({ color: k.color, value: numFmt.format(b.values[k.kind] || 0), name: k.name }))
      .concat([{ total: true, value: numFmt.format(b.total), name: "no total" }]);
    tip.show((m.l + bandW * (i + 1)) * box.clientWidth / W, m.t, b.title, rows);
  }
  function hide() { glow.style.display = "none"; tip.hide(); }
  const hit = svgEl("rect", { class: "hit", x: m.l, y: m.t, width: pw, height: ph }, svg);
  hit.addEventListener("pointermove", (e) => {
    const r = svg.getBoundingClientRect();
    const i = Math.floor(((e.clientX - r.left) * W / r.width - m.l) / bandW);
    if (i >= 0 && i < bands.length) show(i);
  });
  hit.addEventListener("pointerleave", hide);
  keyStepper(svg, bands.length, peak >= 0 ? peak : bands.length - 1, show, hide);
  return svg;
}

function chartTable(head, rows) {
  const t = el("table");
  const tr = el("tr");
  head.forEach((h) => tr.append(el("th", "", h)));
  t.append(el("thead"));
  t.tHead.append(tr);
  const body = el("tbody");
  for (const r of rows) {
    const row = el("tr");
    r.forEach((c) => row.append(el("td", "", c)));
    body.append(row);
  }
  t.append(body);
  return t;
}

/* A chart block: title, note, the chart and its table twin. */
function chartBlock(title, sub) {
  const block = el("section", "chart-block");
  const head = el("div", "chart-head");
  head.append(el("h2", "", title));
  const toggle = el("button", "ghost small", "Ver tabela");
  toggle.type = "button";
  toggle.setAttribute("aria-pressed", "false");
  head.append(toggle);
  block.append(head);
  if (sub) block.append(el("p", "chart-sub", sub));
  const extra = el("div", "chart-extra");
  const plot = el("div", "chart-plot");
  const table = el("div", "chart-table");
  table.hidden = true;
  block.append(extra, plot, table);
  const tip = makeTip(plot);
  toggle.onclick = () => {
    const on = table.hidden;
    table.hidden = !on;
    plot.hidden = on;
    toggle.textContent = on ? "Ver gráfico" : "Ver tabela";
    toggle.setAttribute("aria-pressed", String(on));
  };
  return { block, extra, plot, table, tip, toggle };
}

function statTile(label, value, note, color) {
  const t = el("div", "stat");
  const l = el("div", "stat-label");
  if (color) { const k = el("span", "key-line"); k.style.background = color; l.append(k); }
  l.append(label);
  t.append(l, el("div", "stat-value", value));
  if (note) t.append(el("div", "stat-note", note));
  return t;
}

function showCharts() {
  document.title = "Gráficos";
  view.replaceChildren(tpl("tpl-charts"));
  const body = $("#ch-body");
  let days = prefs.get("chartDays", 7);
  if (!CHART_PERIODS.some((p) => p.days === days)) days = 7;
  let only = prefs.get("chartCamera", "");
  if (only && !camera(only)) only = "";
  let stats = null;
  let run = 0;
  let width = 0;

  function picks(box, items, current, choose) {
    box.replaceChildren(...items.map((it) => {
      const b = el("button", "pick", it.name);
      b.type = "button";
      b.setAttribute("aria-pressed", String(it.value === current));
      b.onclick = () => { if (it.value !== current) choose(it.value); };
      return b;
    }));
  }
  function renderPicks() {
    picks($("#ch-days"), CHART_PERIODS.map((p) => ({ value: p.days, name: p.name })), days, (v) => {
      days = v;
      prefs.set("chartDays", v);
      renderPicks();
      load();
    });
    picks($("#ch-cams"), [{ value: "", name: "Todas as câmeras" }, ...data.cameras.map((c) => ({ value: c.slug, name: c.name }))], only, (v) => {
      only = v;
      prefs.set("chartCamera", v);
      renderPicks();
      render();
    });
  }

  async function load() {
    const mine = ++run;
    body.classList.add("loading");
    if (!stats) body.replaceChildren(el("p", "chart-sub", "Lendo o histórico na nuvem. Leva alguns segundos."));
    try {
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "America/Sao_Paulo";
      const res = await api(`/api/stats?days=${days}&tz=${encodeURIComponent(tz)}`);
      if (mine !== run) return;
      stats = res;
      render();
    } catch (err) {
      if (mine !== run) return;
      const p = el("p", "chart-note bad", `Não deu para carregar os gráficos: ${err.message}.`);
      const again = el("button", "ghost small", "Tentar de novo");
      again.type = "button";
      again.onclick = load;
      body.replaceChildren(p, again);
      stats = null;
    } finally {
      if (mine === run) body.classList.remove("loading");
    }
  }

  function render() {
    if (!stats) return;
    width = body.clientWidth;
    const to = stats.to;
    const from = addDays(dayStart(to), -(stats.days - 1));
    const cams = data.cameras.filter((c) => !only || c.slug === only);
    body.replaceChildren(batteryBlock(cams, from, to), ...detectionBlocks(cams, from, to));
  }

  function batteryBlock(cams, from, to) {
    const b = chartBlock("Bateria", "Nível de cada câmera no período. A estimativa usa o quanto a bateria caiu por dia, sem contar as recargas.");
    const info = stats.battery;
    const series = cams.map((c) => {
      const all = (info.cameras.find((s) => s.slug === c.slug)?.points || []).slice().sort((p, q) => p[0] - q[0]);
      const before = all.filter((p) => p[0] < from).at(-1);
      const inside = all.filter((p) => p[0] >= from && p[0] <= to);
      const points = before ? [[from, before[1]], ...inside] : inside;
      const now = c.telemetry?.battery ?? points.at(-1)?.[1];
      return { slug: c.slug, name: c.name, color: camColor(c.slug), points, now, charging: !!c.telemetry?.charging };
    });
    if (info.error) {
      const note = el("p", "chart-note", `Sem o histórico da nuvem agora (${info.error}). Mostrando só o que este PC registrou.`);
      sessionLink(note, info.error);
      b.extra.append(note);
    }
    const tiles = el("div", "stat-tiles");
    for (const s of series) {
      const rate = drainPerDay(s.points);
      let note;
      if (s.charging) note = "Carregando agora.";
      else if (rate == null) note = "Ainda sem dados para estimar quanto dura.";
      else if (rate < 0.1) note = "Quase não gastou bateria no período.";
      else {
        const left = (s.now ?? 0) / rate;
        const span = left < 60 ? `uns ${Math.round(left)} dias` : `uns ${Math.round(left / 30)} meses`;
        note = `Gasta cerca de ${decFmt.format(rate)}% por dia. No ritmo atual, dura ${span}.`;
      }
      tiles.append(statTile(s.name, s.now != null ? `${s.now}%` : "—", note, s.color));
    }
    b.extra.append(tiles);
    if (!series.some((s) => s.points.length)) {
      b.plot.append(el("p", "chart-empty", "Ainda sem histórico de bateria nesse período."));
      b.toggle.hidden = true;
      return b.block;
    }
    if (series.length > 1) {
      const legend = el("div", "legend");
      for (const s of series) {
        const item = el("span");
        const k = el("span", "key-line");
        k.style.background = s.color;
        item.append(k, s.name);
        legend.append(item);
      }
      b.extra.append(legend);
    }
    b.plot.append(drawBattery(body, series, from, to, b.tip));
    // Table: the level at the end of each day (now, for today).
    const rows = [];
    for (let d = dayStart(to); d >= from; d = addDays(d, -1)) {
      const end = Math.min(addDays(d, 1) - 1, to);
      rows.push([d === dayStart(to) ? "Hoje" : dayName(d), ...series.map((s) => {
        const p = s.points.filter((q) => q[0] <= end).at(-1);
        return p ? `${p[1]}%` : "—";
      })]);
    }
    b.table.append(chartTable(["Dia (nível no fim do dia)", ...series.map((s) => s.name)], rows));
    return b.block;
  }

  function detectionBlocks(cams, from, to) {
    const info = stats.detections;
    const slugs = new Set(cams.map((c) => c.slug));
    const events = info.events.filter((e) => slugs.has(e[1]) && e[0] >= from && e[0] <= to);
    const dayCount = stats.days;
    const dayBands = [];
    for (let i = 0; i < dayCount; i++) {
      const d = addDays(from, i);
      dayBands.push({ start: d, end: addDays(d, 1), label: dayCount <= 8 ? weekday(d) : dayMonthFmt.format(d),
        title: d === dayStart(to) ? `Hoje, ${dayMonthFmt.format(d)}` : dayName(d), values: {}, total: 0 });
    }
    const hourBands = Array.from({ length: 24 }, (_, h) => ({ label: `${h}h`, title: `Das ${h}h às ${h + 1}h`, values: {}, total: 0 }));
    for (const [t, , kind] of events) {
      const band = dayBands.find((b) => t >= b.start && t < b.end);
      if (band) { band.values[kind] = (band.values[kind] || 0) + 1; band.total++; }
      const hb = hourBands[new Date(t).getHours()];
      hb.values[kind] = (hb.values[kind] || 0) + 1;
      hb.total++;
    }

    const daily = chartBlock("Detecções por dia", "Cada gravação conta uma vez: como pessoa se apareceu alguém, senão como veículo, senão como outro movimento.");
    if (info.source === "local") {
      const note = el("p", "chart-note", `Sem a lista da nuvem agora (${info.error}). Mostrando só os movimentos guardados neste PC, que não dizem o tipo.`);
      sessionLink(note, info.error);
      daily.extra.append(note);
    }
    const total = events.length;
    const busiest = dayBands.reduce((a, b) => (b.total > a.total ? b : a), dayBands[0]);
    const peakHour = hourBands.reduce((a, b) => (b.total > a.total ? b : a), hourBands[0]);
    const tiles = el("div", "stat-tiles");
    tiles.append(
      statTile("Detecções", numFmt.format(total), `Nos últimos ${dayCount} dias.`),
      statTile("Média por dia", decFmt.format(total / dayCount)),
      statTile("Dia com mais", total ? busiest.title : "—", total ? `${numFmt.format(busiest.total)} detecções` : null),
      statTile("Horário com mais", total ? peakHour.title.replace("Das ", "").replace(" às ", " às ") : "—", total ? `${numFmt.format(peakHour.total)} detecções no período` : null),
    );
    daily.extra.append(tiles);
    const hourly = chartBlock("Horário com mais movimento", "Todas as detecções do período, somadas por hora do dia.");
    if (!total) {
      daily.plot.append(el("p", "chart-empty", "Nenhuma detecção nesse período."));
      daily.toggle.hidden = true;
      return [daily.block];
    }
    const legend = el("div", "legend");
    for (const k of KINDS) {
      const item = el("span");
      const sw = el("span", "key-box");
      sw.style.background = k.color;
      item.append(sw, info.source === "local" && k.kind === "motion" ? "Movimentos (sem o tipo)" : k.name);
      legend.append(item);
    }
    daily.extra.append(legend);
    daily.plot.append(drawStacked(body, dayBands, daily.tip, {
      labelEvery: (pw) => (dayCount <= 8 ? 1 : Math.max(1, Math.ceil(dayCount / Math.floor(pw / 52)))),
      valueLabels: dayCount <= 8 ? "all" : "peak",
    }));
    const row = (b) => [...KINDS.map((k) => numFmt.format(b.values[k.kind] || 0)), numFmt.format(b.total)];
    daily.table.append(chartTable(["Dia", ...KINDS.map((k) => k.name), "Total"],
      dayBands.slice().reverse().map((b) => [b.title, ...row(b)])));

    hourly.plot.append(drawStacked(body, hourBands, hourly.tip, {
      labelEvery: (pw) => [1, 2, 3, 4, 6].find((n) => pw / 24 * n >= 30) || 6,
      valueLabels: "peak",
    }));
    hourly.table.append(chartTable(["Hora", ...KINDS.map((k) => k.name), "Total"],
      hourBands.map((b) => [b.title, ...row(b)])));
    return [daily.block, hourly.block];
  }

  renderPicks();
  load();
  let resizeTimer = null;
  const ro = new ResizeObserver(() => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (stats && Math.abs(body.clientWidth - width) > 4) render(); }, 150);
  });
  ro.observe(body);

  return {
    leave() { ro.disconnect(); clearTimeout(resizeTimer); run++; },
    refresh() {
      // The camera list may have changed names or battery; the history is cached
      // by the server for 10 minutes, so ask again only after that.
      if (stats && Date.now() - stats.to > 10 * 60000 && !body.classList.contains("loading")) load();
    },
  };
}

/* ---------- account (Conta): which Baseus account this PC uses ---------- */

const REGION_NAMES = { AUTO: "Automática", US: "Américas", EU: "Europa", AU: "Austrália" };
const SESSION_TEXT = {
  active: "Conectado à nuvem Baseus.",
  ended: "A nuvem encerrou a sessão deste PC: alguém entrou nesta conta em outro aparelho, quase sempre o app Baseus do celular. O ao vivo e os controles continuam funcionando, mas a lista de Eventos e os Gráficos ficam sem os dados da nuvem.",
  error: "A nuvem Baseus não respondeu agora. Abra esta página de novo em instantes.",
};

function postJSON(url, body) {
  return api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

/* "Entrar de novo" next to a message about the ended cloud session. */
function sessionLink(p, message) {
  if (!/sessão/.test(message || "")) return;
  const a = el("a", "", "Abrir a página Conta");
  a.href = "#/conta";
  p.append(" ", a);
}

function showAccount() {
  document.title = "Conta";
  view.replaceChildren(tpl("tpl-account"));
  const body = $("#acc-body");
  const themeBox = $("#theme-choice");
  const renderTheme = () => {
    const now = prefs.get("theme", "auto");
    themeBox.replaceChildren(...THEMES.map(([value, label]) => {
      const b = el("button", "", label);
      b.type = "button";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(value === now));
      b.onclick = () => { prefs.set("theme", value); applyTheme(); renderTheme(); };
      return b;
    }));
  };
  renderTheme();
  let info = null;
  let busy = false;

  async function load() {
    try {
      info = await api("/api/account");
    } catch (err) {
      body.replaceChildren(el("p", "notice", `Não deu para ler a conta: ${err.message}.`));
      return;
    }
    if (info.switching) waitForSwitch(null);
    else render();
  }

  const tag = (text) => el("span", "acc-tag", text);
  function button(cls, text, run) {
    const b = el("button", cls, text);
    b.type = "button";
    b.onclick = () => run(b);
    return b;
  }

  function render() {
    const parts = [];
    if (info.notice) parts.push(el("p", "notice", info.notice));

    const card = el("section", "acc-card");
    const who = el("div", "acc-email", info.active.email);
    if (info.active.main) who.append(tag("principal"));
    const state = SESSION_TEXT[info.session] ? info.session : "error";
    const line = el("p", `acc-session ${state}`);
    const dot = el("span", "acc-dot");
    dot.setAttribute("aria-hidden", "true");
    line.append(dot, SESSION_TEXT[state]);
    card.append(el("h2", "", "Conta em uso"), who, line);
    if (state === "ended") {
      const row = el("div", "acc-actions");
      row.append(button("primary", "Entrar de novo neste PC", relogin),
        el("p", "acc-note", "Isso desconecta o app Baseus do celular, se ele estiver nesta conta."));
      card.append(row);
    }
    parts.push(card);

    if (info.accounts.length > 1) {
      const list = el("section", "acc-list");
      list.append(el("h2", "", "Contas neste PC"));
      for (const a of info.accounts) {
        const row = el("div", "acc-row");
        const name = el("div", "acc-email", a.email);
        if (a.main) name.append(tag("principal"));
        if (a.active) name.append(tag("em uso"));
        const actions = el("div", "acc-row-actions");
        if (!a.active) actions.append(button("ghost small", "Usar esta conta", (b) => useAccount(a, b)));
        if (!a.main && !a.active) actions.append(button("ghost small", "Remover", (b) => removeAccount(a, b)));
        row.append(name, actions);
        list.append(row);
      }
      parts.push(list);
    }
    parts.push(addForm());
    body.replaceChildren(...parts);
  }

  function addForm() {
    const sec = el("section", "acc-add");
    sec.append(el("h2", "", "Entrar com outra conta"),
      el("p", "acc-lead", "Cada conta Baseus fica aberta em um lugar por vez. Para usar o celular e este PC ao mesmo tempo:"));
    const steps = el("ol", "acc-steps");
    for (const s of ["Crie uma segunda conta Baseus, com outro e-mail.",
      "No app Baseus da conta principal, compartilhe a HomeStation com a conta nova.",
      "Entre com a conta nova aqui."]) steps.append(el("li", "", s));
    const form = el("form", "acc-form");
    form.innerHTML = `
      <label class="field"><span>E-mail</span><input name="email" type="email" autocomplete="username" required maxlength="254" spellcheck="false" autocapitalize="off"></label>
      <label class="field"><span>Senha</span><input name="password" type="password" autocomplete="current-password" required maxlength="128"></label>
      <label class="field"><span>Região da conta</span><select name="region"></select></label>
      <div class="acc-actions"><button class="primary" type="submit">Entrar e usar esta conta</button></div>
      <p class="acc-error" role="alert" hidden></p>`;
    const region = form.elements.region;
    for (const [value, name] of Object.entries(REGION_NAMES)) region.append(new Option(name, value));
    region.value = info.active.region in REGION_NAMES ? info.active.region : "AUTO";
    form.oninput = () => { form.querySelector(".acc-error").hidden = true; };
    form.onsubmit = async (e) => {
      e.preventDefault();
      if (busy) return;
      const submit = form.querySelector("button[type=submit]");
      const error = form.querySelector(".acc-error");
      const fields = new FormData(form);
      error.hidden = true;
      busy = true;
      submit.disabled = true;
      submit.textContent = "Entrando na conta";
      try {
        const res = await postJSON("/api/account", {
          email: fields.get("email"), password: fields.get("password"), region: fields.get("region"),
        });
        form.reset();
        waitForSwitch(res);
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
        submit.disabled = false;
        submit.textContent = "Entrar e usar esta conta";
      } finally {
        busy = false;
      }
    };
    sec.append(steps, form, el("p", "acc-note",
      "A senha fica guardada só neste PC, no disco do Docker, para o serviço entrar sozinho quando reiniciar. Ao trocar de conta, as câmeras ficam alguns segundos fora do ar."));
    if (!window.isSecureContext) {
      sec.append(el("p", "notice", "Esta página está em http: a senha passa pela rede sem criptografia. Prefira fazer isso no próprio PC ou pelo endereço https do app (porta 8443)."));
    }
    return sec;
  }

  async function useAccount(a, btn) {
    const question = a.main
      ? `Voltar para a conta principal (${a.email})? Se o app Baseus do celular estiver nessa conta, ele será desconectado.`
      : `Usar a conta ${a.email} neste PC? As câmeras ficam alguns segundos fora do ar enquanto o serviço reinicia.`;
    if (busy || !confirm(question)) return;
    busy = true;
    btn.disabled = true;
    btn.textContent = "Abrindo a conta";
    try {
      waitForSwitch(await postJSON("/api/account/use", { id: a.id }));
    } catch (err) {
      toast(err.message, { bad: true });
      btn.disabled = false;
      btn.textContent = "Usar esta conta";
    } finally {
      busy = false;
    }
  }

  async function removeAccount(a, btn) {
    if (busy || !confirm(`Remover ${a.email} deste PC? A senha guardada aqui é apagada; a conta continua existindo na Baseus.`)) return;
    btn.disabled = true;
    try {
      await api(`/api/account/${encodeURIComponent(a.id)}`, { method: "DELETE" });
      toast("Conta removida deste PC");
      load();
    } catch (err) {
      toast(err.message, { bad: true });
      btn.disabled = false;
    }
  }

  async function relogin(btn) {
    if (busy || !confirm("Entrar de novo neste PC? O app Baseus do celular será desconectado, se estiver nesta conta.")) return;
    busy = true;
    btn.disabled = true;
    btn.textContent = "Entrando";
    try {
      await postJSON("/api/account/relogin", {});
      toast("Sessão da nuvem aberta de novo");
      await load();
    } catch (err) {
      toast(err.message, { bad: true });
      btn.disabled = false;
      btn.textContent = "Entrar de novo neste PC";
    } finally {
      busy = false;
    }
  }

  /* The service restarts on the other account: wait until it answers again. */
  function waitForSwitch(res) {
    const target = res?.account;
    const box = el("section", "acc-card");
    box.append(el("h2", "", target ? `Trocando para ${target.email}` : "Trocando de conta"));
    if (res?.cameras?.length) box.append(el("p", "acc-note", `Essa conta vê: ${res.cameras.join(", ")}.`));
    const status = el("p", "acc-session", "O serviço está reiniciando com a outra conta. As câmeras voltam em alguns segundos.");
    status.setAttribute("role", "status");
    box.append(status);
    body.replaceChildren(box);
    const started = Date.now();
    let wentDown = false;
    const tick = async () => {
      if (!box.isConnected) return;  // left the page
      try {
        const now = await api("/api/account");
        if (!now.switching && (!target || now.active.id === target.id || wentDown || now.notice)) {
          location.reload();  // cameras, names and menu come from the account
          return;
        }
      } catch {
        wentDown = true;
      }
      if (Date.now() - started > 120000) {
        status.textContent = "Está demorando mais que o normal. Recarregue a página daqui a pouco.";
        return;
      }
      setTimeout(tick, 2000);
    };
    setTimeout(tick, 2500);
  }

  load();
  return { leave() {} };  // the switch wait stops by itself once the page is gone
}

/* ---------- routing ---------- */

/* ---------- faces (Rostos) ---------- */

const FACE_DOT = { working: "busy", paused: "", idle: "ok", waiting: "bad", error: "bad", off: "", starting: "busy" };

function facesStatus(p, info) {
  const s = info.status || {};
  const v = info.videos || {};
  const cam = s.current ? (camera(s.current.slug)?.name ?? s.current.slug) : "";
  const more = Math.max(0, (s.pending || 0) - 1);
  const videos = (n) => (n === 1 ? "1 vídeo" : `${n} vídeos`);
  let text;
  if (!info.enabled) text = "Desligado. Ligue para o PC procurar rostos nos vídeos com pessoa.";
  else if (s.state === "working") text = `Procurando rostos no vídeo de ${when(s.current.at)} (${cam}).${more ? ` Depois, mais ${videos(more)}.` : ""}`;
  else if (s.state === "paused") text = `${s.message.charAt(0).toUpperCase()}${s.message.slice(1)}. ${s.pending ? `Faltam ${videos(s.pending)}.` : ""}`;
  else if (s.state === "waiting") text = `Sem a lista de vídeos da HomeStation agora (${s.message}). Tento de novo em alguns minutos.`;
  else if (s.state === "error") text = s.message;
  else if (s.state === "starting") text = "Começando a procurar os vídeos com pessoa…";
  else text = `Vídeos com pessoa dos últimos ${v.days ?? 7} dias analisados: ${v.done ?? 0}, ${v.with_faces ?? 0} com rosto. Os novos são analisados poucos minutos depois de gravados.`;
  const dot = el("span", `acc-dot ${info.enabled ? FACE_DOT[s.state] ?? "" : ""}`);
  dot.setAttribute("aria-hidden", "true");
  const words = el("span", "", text);
  if (s.state === "waiting") sessionLink(words, s.message);
  p.replaceChildren(dot, words);
}

function seenText(person) {
  if (!person.last) return "";
  const cam = camera(person.last_slug)?.name;
  const n = person.events === 1 ? "1 vídeo" : `${person.events} vídeos`;
  return `${n}, por último ${when(person.last)}${cam ? ` em ${cam}` : ""}`;
}

/* Name a person; naming someone like an existing person joins the two (after asking). */
async function namePerson(pid, name, merge = false) {
  const res = await fetch(`/api/faces/people/${pid}`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(merge ? { name, merge: true } : { name }),
  });
  if (res.status === 409 && !merge) {
    const same = await res.json();
    if (!confirm(`${same.error} É a mesma pessoa? Os rostos desta pessoa passam para ${name}.`)) return null;
    return namePerson(pid, name, true);
  }
  if (!res.ok) {
    let msg = "";
    try { msg = (await res.clone().json()).error; } catch { msg = await res.text(); }
    throw new Error(msg || `HTTP ${res.status}`);
  }
  return res.json();
}

function fillNames(list, people) {
  list.replaceChildren(...people.filter((p) => p.name).map((p) => { const o = document.createElement("option"); o.value = p.name; return o; }));
}

function faceCard(person, refresh) {
  const card = el("article", "face-card");
  const href = `#/rostos/${person.id}`;
  const pic = el("a", "face-pic");
  pic.href = href;
  const img = document.createElement("img");
  img.src = person.cover;
  img.alt = person.name || "Rosto sem nome";
  img.loading = "lazy";
  pic.append(img);
  const name = el("a", `face-name${person.name ? "" : " unnamed"}`, person.name || "Sem nome");
  name.href = href;
  card.append(pic, name, el("span", "face-meta", seenText(person)));
  if (!person.name) {
    const form = el("form", "face-form");
    const input = document.createElement("input");
    input.className = "face-input";
    input.name = "name";
    input.maxLength = 40;
    input.placeholder = "Quem é?";
    input.autocomplete = "off";
    input.setAttribute("list", "face-names");
    input.setAttribute("aria-label", "Nome desta pessoa");
    const save = el("button", "primary small", "Salvar");
    save.type = "submit";
    form.append(input, save);
    form.onsubmit = async (e) => {
      e.preventDefault();
      const value = input.value.trim();
      if (!value) { input.focus(); return; }
      save.disabled = true;
      try {
        if (await namePerson(person.id, value)) { toast(`Salvo: ${value}`); await refresh(true); }
      } catch (err) {
        toast(`Não foi possível salvar: ${err.message}`, { bad: true });
      } finally {
        save.disabled = false;
      }
    };
    card.append(form);
    if (person.suggest) {
      const b = el("button", "ghost small face-suggest", `É ${person.suggest.name}?`);
      b.type = "button";
      b.onclick = async () => {
        b.disabled = true;
        try {
          await postJSON(`/api/faces/people/${person.id}`, { name: person.suggest.name, merge: true });
          toast(`Juntado com ${person.suggest.name}`);
          await refresh(true);
        } catch (err) {
          b.disabled = false;
          toast(`Não foi possível juntar: ${err.message}`, { bad: true });
        }
      };
      card.append(b);
    }
  }
  return card;
}

function faceSection(title, hint, people, refresh) {
  const section = el("section", "face-section");
  const h = el("h2", "", title);
  h.append(el("span", "", people.length === 1 ? "1 pessoa" : `${people.length} pessoas`));
  section.append(h);
  if (hint) section.append(el("p", "hint", hint));
  const grid = el("div", "face-grid");
  grid.append(...people.map((p) => faceCard(p, refresh)));
  section.append(grid);
  return section;
}

function showFaces() {
  document.title = "Rostos";
  view.replaceChildren(tpl("tpl-faces"));
  const body = $("#faces-body");
  const sw = $("#faces-switch");
  let info = null;
  let shown = "";

  // Typing a name must not be lost to the 15 s refresh.
  const typing = () => body.contains(document.activeElement) && document.activeElement.tagName === "INPUT"
    || [...body.querySelectorAll("input")].some((i) => i.value);

  function render(force) {
    sw.setAttribute("aria-checked", String(info.enabled));
    facesStatus($("#faces-status"), info);
    fillNames($("#face-names"), info.people);
    const key = JSON.stringify(info.people);
    if (!force && (key === shown || typing())) return;
    shown = key;
    const named = info.people.filter((p) => p.name);
    const unnamed = info.people.filter((p) => !p.name);
    const parts = [];
    if (!info.people.length) {
      const p = el("p", "empty");
      p.textContent = info.enabled
        ? "Nenhum rosto ainda. Conforme os vídeos com pessoa forem analisados, quem aparecer de frente e perto o bastante entra aqui."
        : "Nenhum rosto guardado.";
      parts.push(p);
    }
    if (named.length) parts.push(faceSection("Pessoas", "", named, load));
    if (unnamed.length) {
      parts.push(faceSection("Sem nome",
        "Dê um nome a quem você conhece: os próximos vídeos com essa pessoa já chegam com o nome, e os Eventos podem ser filtrados por ela. Se for alguém que já tem nome, use o mesmo nome.",
        unnamed, load));
    }
    body.replaceChildren(...parts);
  }
  async function load(force = false) {
    try {
      info = await api("/api/faces");
    } catch (err) {
      if (!info) body.replaceChildren(el("p", "notice", `Não foi possível abrir os rostos: ${err.message}`));
      return;
    }
    render(force);
  }
  sw.onclick = async () => {
    const on = sw.getAttribute("aria-checked") !== "true";
    sw.disabled = true;
    try {
      await postJSON("/api/faces/settings", { enabled: on });
      await load(true);
    } catch (err) {
      toast(`Não foi possível ${on ? "ligar" : "desligar"}: ${err.message}`, { bad: true });
    } finally {
      sw.disabled = false;
    }
  };
  $("#faces-wipe").onclick = async () => {
    if (!confirm("Apagar todos os rostos e nomes guardados neste PC? O reconhecimento também é desligado. Os vídeos e os eventos não são apagados.")) return;
    try {
      await api("/api/faces", { method: "DELETE" });
      toast("Rostos apagados. O reconhecimento está desligado.");
      await load(true);
    } catch (err) {
      toast(`Não foi possível apagar: ${err.message}`, { bad: true });
    }
  };
  load(true);
  return {
    leave() {},
    refresh() { return load(false); },
  };
}

function showPerson(pid) {
  document.title = "Rostos";
  view.replaceChildren(tpl("tpl-person"));
  let info = null;
  let recordings = null; // the person's videos, for the viewer (asked once)

  async function openShot(face) {
    try {
      if (!recordings) {
        const res = await api(`/api/recordings?person=${pid}&limit=60`);
        recordings = res.recordings.map(asRecording);
      }
      const i = recordings.findIndex((r) => r.id === face.event);
      if (i < 0) { toast("Esse vídeo não está mais na lista.", { bad: true }); return; }
      openViewer(recordings, i);
    } catch (err) {
      toast(`Não foi possível abrir o vídeo: ${err.message}`, { bad: true });
    }
  }
  function render() {
    const p = info.person;
    const name = p.name || "Sem nome";
    document.title = `${name}, Rostos`;
    $("#person-pic").src = p.cover;
    $("#person-pic").alt = name;
    const title = $("#person-title");
    title.textContent = name;
    title.classList.toggle("unnamed", !p.name);
    $("#person-meta").textContent = seenText(p);
    const input = $("#person-name").elements.name;
    if (document.activeElement !== input) input.value = p.name;
    $("#person-name button").textContent = p.name ? "Mudar o nome" : "Salvar nome";
    const merge = $("#person-merge");
    merge.hidden = !info.others.length;
    const select = merge.elements.into;
    select.replaceChildren(el("option", "", "É a mesma pessoa que…"),
      ...info.others.map((o) => { const opt = el("option", "", o.name); opt.value = o.id; return opt; }));
    select.firstChild.value = "";
    fillNames($("#face-names"), info.others);
    $("#person-count").textContent = info.faces.length === 1 ? "1" : String(info.faces.length);
    $("#person-faces").replaceChildren(...info.faces.map((f) => {
      const fig = el("figure", "shot");
      const b = el("button", "shot-pic");
      b.type = "button";
      const img = document.createElement("img");
      img.src = f.crop;
      img.loading = "lazy";
      const cam = camera(f.slug)?.name ?? f.slug;
      img.alt = `Rosto em ${cam}, ${when(f.at)}. Abrir o vídeo`;
      b.append(img);
      b.onclick = () => openShot(f);
      const cap = el("figcaption", "", `${when(f.at)}, ${cam}`);
      fig.append(b, cap);
      if (info.faces.length > 1) {
        const no = el("button", "link-btn", "Não é");
        no.type = "button";
        no.setAttribute("aria-label", `Não é ${p.name || "esta pessoa"}: separar os rostos deste vídeo`);
        no.onclick = async () => {
          no.disabled = true;
          try {
            const res = await postJSON(`/api/faces/${f.id}/detach`, {});
            toast("Separado: os rostos desse vídeo viraram outra pessoa", { action: { label: "Desfazer", run: async () => {
              await postJSON(`/api/faces/people/${res.id}/merge`, { into: pid });
              await load();
            } } });
            await load();
          } catch (err) {
            no.disabled = false;
            toast(`Não foi possível separar: ${err.message}`, { bad: true });
          }
        };
        fig.append(no);
      }
      return fig;
    }));
  }
  async function load() {
    try {
      info = await api(`/api/faces/people/${pid}`);
    } catch (err) {
      $("#person-faces").replaceChildren(el("p", "notice", `Não foi possível abrir esta pessoa: ${err.message}`));
      return false;
    }
    recordings = null;
    render();
    return true;
  }
  $("#person-name").onsubmit = async (e) => {
    e.preventDefault();
    const value = e.currentTarget.elements.name.value.trim();
    const btn = $("#person-name button");
    btn.disabled = true;
    try {
      const res = await namePerson(pid, value);
      if (!res) return;
      toast(value ? `Salvo: ${value}` : "Nome tirado");
      if (res.id !== pid) location.hash = `#/rostos/${res.id}`;
      else await load();
    } catch (err) {
      toast(`Não foi possível salvar: ${err.message}`, { bad: true });
    } finally {
      btn.disabled = false;
    }
  };
  $("#person-merge").onsubmit = async (e) => {
    e.preventDefault();
    const into = e.currentTarget.elements.into.value;
    const other = info.others.find((o) => o.id === into);
    if (!other) return;
    if (!confirm(`Juntar com ${other.name}? Todos os rostos desta pessoa passam para ${other.name}.`)) return;
    try {
      await postJSON(`/api/faces/people/${pid}/merge`, { into });
      toast(`Juntado com ${other.name}`);
      location.hash = `#/rostos/${into}`;
    } catch (err) {
      toast(`Não foi possível juntar: ${err.message}`, { bad: true });
    }
  };
  $("#person-events").onclick = () => {
    prefs.set("eventsPerson", pid);
    location.hash = "#/eventos";
  };
  $("#person-delete").onclick = async () => {
    const p = info.person;
    const who = p.name || "esta pessoa";
    if (!confirm(`Apagar ${who} e os ${p.faces} rostos guardados? Os vídeos não são apagados. Se a pessoa aparecer de novo, volta como pessoa sem nome.`)) return;
    try {
      await api(`/api/faces/people/${pid}`, { method: "DELETE" });
      toast(`${p.name || "Pessoa"} apagada`);
      location.hash = "#/rostos";
    } catch (err) {
      toast(`Não foi possível apagar: ${err.message}`, { bad: true });
    }
  };
  load();
  return { leave() {} };
}

function route() {
  if (page) { page.leave(); page = null; }
  if ($("#viewer").open) $("#viewer").close(); // its list belongs to the page being left
  const h = location.hash;
  let m;
  document.body.classList.toggle("mini-mode", h.startsWith("#/mini/"));
  document.body.classList.toggle("dark-page", /^#\/(cam|mini)\/|^#\/mosaico$/.test(h));
  syncHostTheme();
  if ((m = h.match(/^#\/cam\/([^/]+)(\/zoom|\/lado-a-lado)?$/)) && camera(decodeURIComponent(m[1]))) {
    page = showLive(decodeURIComponent(m[1]), m[2] === "/zoom" ? 1 : m[2] ? BOTH : 0);
  } else if (h === "#/mosaico") {
    page = showMosaic();
  } else if (h === "#/eventos") {
    page = showEvents();
  } else if (h === "#/graficos") {
    page = showCharts();
  } else if (h === "#/seguranca") {
    page = showSecurity();
  } else if (h === "#/conta") {
    page = showAccount();
  } else if (h === "#/rostos") {
    page = showFaces();
  } else if ((m = h.match(/^#\/rostos\/(p[0-9a-f]{10})$/))) {
    page = showPerson(m[1]);
  } else if ((m = h.match(/^#\/mini\/(.+)$/)) && findView(decodeURIComponent(m[1]))) {
    page = showMini(decodeURIComponent(m[1]));
  } else {
    page = showHome();
  }
  renderNav();
  view.focus({ preventScroll: true });
  window.scrollTo(0, 0);
}

function renderNav() {
  const nav = $("#nav");
  if (!data) return;
  const h = location.hash;
  // The cameras are reached from Início, as in the phone app.
  const home = h === "" || h === "#/" || h === "#/mosaico" || h.startsWith("#/cam/");
  const items = [
    { href: "#/", label: "Início", icon: "i-home", active: home },
    { href: "#/eventos", label: "Eventos", icon: "i-events", active: h === "#/eventos" },
    { href: "#/seguranca", label: "Segurança", icon: "i-shield", active: h === "#/seguranca" },
    { href: "#/rostos", label: "Rostos", icon: "i-face", active: h.startsWith("#/rostos") },
    { href: "#/graficos", label: "Gráficos", icon: "i-chart", active: h === "#/graficos" },
  ];
  const accLink = $("#account-link");
  if (h === "#/conta") accLink.setAttribute("aria-current", "page");
  else accLink.removeAttribute("aria-current");
  nav.replaceChildren(...items.map((it) => {
    const a = document.createElement("a");
    a.href = it.href;
    if (it.active) a.setAttribute("aria-current", "page");
    if (it.icon) a.innerHTML = `<svg aria-hidden="true"><use href="#${it.icon}"/></svg>`;
    const label = document.createElement("span");
    label.textContent = it.label;
    a.append(label);
    return a;
  }));
}

/* ---------- home ---------- */

function showHome() {
  document.title = "Câmeras";
  view.replaceChildren(tpl("tpl-home"));
  renderHome();
  renderLinks();
  const players = $("#players");
  players.open = prefs.get("playersOpen", false);
  players.addEventListener("toggle", () => prefs.set("playersOpen", players.open));

  const hint = $("#home-hint");
  if (!host && window.isSecureContext && "Notification" in window && Notification.permission === "default") {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "ghost small";
    b.textContent = "Avisar quando houver movimento";
    b.onclick = async () => {
      const p = await Notification.requestPermission();
      b.remove();
      if (p === "granted") toast("Avisos ligados enquanto o app estiver aberto");
    };
    hint.append(b);
  }
  return { leave() {}, refresh: renderHome };
}

/* ---------- the security schedule on the home page ---------- */

// 0 = Sunday, as the app stores the days (bridge/security.py).
const WEEKDAYS = ["Domingo", "Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado"];
const WEEKDAYS_SHORT = ["Dom", "Seg", "Ter", "Qua", "Qui", "Sex", "Sáb"];
const WEEKDAYS_LETTER = ["D", "S", "T", "Q", "Q", "S", "S"];
const MODE_NAMES = { 0: "Em casa", 1: "Fora de casa", 2: "Desarmado", 3: "Agendado" };

/* "Seg a Qua", "Seg, Qua e Sex", "Todos os dias". */
function daysText(days) {
  const d = [...days].sort((x, y) => x - y);
  if (d.length === 7) return "Todos os dias";
  if (d.length === 1) return WEEKDAYS[d[0]];
  const run = d.every((v, i) => i === 0 || v === d[i - 1] + 1);
  if (run && d.length > 2) return `${WEEKDAYS_SHORT[d[0]]} a ${WEEKDAYS_SHORT[d.at(-1)]}`;
  const names = d.map((v) => WEEKDAYS_SHORT[v]);
  return `${names.slice(0, -1).join(", ")} e ${names.at(-1)}`;
}

function renderSchedule() {
  const list = $("#sched-list");
  if (!list) return;
  list.replaceChildren(...data.cameras.map((cam) => {
    const sec = cam.security || { mode: null, rules: [] };
    const row = el("div", "sched-row");
    const on = sec.mode === 3 && sec.rules.length;
    row.classList.toggle("off", !on);
    row.append(el("b", null, cam.name));
    if (!on) {
      row.append(el("p", "note", sec.mode in MODE_NAMES ? `Sem horários agora: modo ${MODE_NAMES[sec.mode]}.` : "Sem horários agora."));
      return row;
    }
    const dl = el("dl", "sched-days");
    for (const r of sec.rules) dl.append(el("dt", null, daysText(r.days)), el("dd", null, `${r.start} às ${r.end}, ${MODE_NAMES[r.mode] || "armada"}`));
    row.append(dl);
    return row;
  }));
}

/* ---------- security page (the app's Security tab) ---------- */

const SEC_OPTIONS = [
  ["notify", "Notificação no celular"],
  ["siren", "Sirene da câmera"],
  ["spotlight", "Holofote piscando"],
  ["station_alarm", "Alarme da HomeStation"],
];

/* Hour and minute pickers, always in 24 hours (the browser's time field
   follows the system's language and can show AM/PM). */
function timePicker(value, label, onChange) {
  const [h0, m0] = String(value || "00:00").split(":").map(Number);
  const box = el("span", "time24");
  box.setAttribute("role", "group");
  box.setAttribute("aria-label", label);
  const hour = el("select");
  hour.setAttribute("aria-label", `${label}, hora`);
  for (let h = 0; h < 24; h++) {
    const o = el("option", null, String(h).padStart(2, "0"));
    o.value = h;
    o.selected = h === h0;
    hour.append(o);
  }
  const minute = el("select");
  minute.setAttribute("aria-label", `${label}, minutos`);
  const mins = [...new Set([...Array.from({ length: 12 }, (_, i) => i * 5), 59, m0])].sort((x, y) => x - y);
  for (const m of mins) {
    const o = el("option", null, String(m).padStart(2, "0"));
    o.value = m;
    o.selected = m === m0;
    minute.append(o);
  }
  const fire = () => onChange(`${String(hour.value).padStart(2, "0")}:${String(minute.value).padStart(2, "0")}`);
  hour.onchange = minute.onchange = fire;
  box.append(hour, el("span", null, ":"), minute);
  return box;
}

function showSecurity() {
  document.title = "Segurança";
  view.replaceChildren(tpl("tpl-security"));
  let info = null;
  let tab = 1;
  let rules = [];
  const targets = new Set();
  let busy = false;
  const camName = (slug) => (data.cameras.find((c) => c.slug === slug) || { name: slug }).name;

  async function post(slug, body) {
    return api(`/api/security/${encodeURIComponent(slug)}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }
  function replace(cam) {
    const i = info.cameras.findIndex((c) => c.slug === cam.slug);
    if (i >= 0) info.cameras[i] = cam;
    const d = data.cameras.find((c) => c.slug === cam.slug);
    if (d) d.security = { mode: cam.mode, rules: cam.rules };
  }
  async function run(label, jobs) {
    if (busy) return;
    busy = true;
    view.querySelector(".security").classList.add("busy");
    const failed = [];
    for (const [slug, body] of jobs) {
      try { replace(await post(slug, body)); }
      catch (err) { failed.push(`${camName(slug)}: ${err.message}`); }
    }
    busy = false;
    view.querySelector(".security")?.classList.remove("busy");
    if (failed.length) toast(failed.join(". "), { bad: true });
    else toast(label);
    render();
  }

  function modeChoice(current, onPick, label) {
    const box = el("div", "choice");
    box.setAttribute("role", "radiogroup");
    box.setAttribute("aria-label", label);
    for (const m of [0, 1, 2, 3]) {
      const b = el("button", "", MODE_NAMES[m]);
      b.type = "button";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(current === m));
      b.onclick = () => onPick(m);
      box.append(b);
    }
    return box;
  }
  function pickMode(slugs, m) {
    const ready = slugs.filter((s) => m !== 3 || info.cameras.find((c) => c.slug === s)?.has_schedule);
    if (!ready.length) { toast("Salve os horários primeiro, logo abaixo.", { bad: true }); return; }
    run(`Modo ${MODE_NAMES[m]}`, ready.map((s) => [s, { mode: m }]));
  }

  function render() {
    if (!info) return;
    const cams = info.cameras;
    const errors = cams.filter((c) => c.error);
    $("#sec-hint").textContent = errors.length
      ? `Não deu para ler os modos da nuvem: ${errors[0].error}.`
      : "Como na aba Segurança do app Baseus: o que muda aqui aparece lá também. Cada mudança acorda a câmera uma vez.";
    const modes = new Set(cams.map((c) => c.mode));
    const all = modes.size === 1 ? [...modes][0] : null;
    $("#sec-all").replaceWith(Object.assign(modeChoice(all, (m) => pickMode(cams.map((c) => c.slug), m), "Modo de todas as câmeras"), { id: "sec-all" }));
    $("#sec-cams").replaceChildren(...cams.map((c) => {
      const row = el("div", "sec-row");
      row.append(el("span", "label", camName(c.slug)), modeChoice(c.mode, (m) => pickMode([c.slug], m), `Modo da ${camName(c.slug)}`));
      return row;
    }));

    // what each mode does
    const tabs = $("#sec-tab");
    tabs.replaceChildren(...[0, 1].map((m) => {
      const b = el("button", "", MODE_NAMES[m]);
      b.type = "button";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(tab === m));
      b.onclick = () => { tab = m; render(); };
      return b;
    }));
    const opts = SEC_OPTIONS.filter(([k]) => k !== "station_alarm" || info.station_alarm);
    $("#sec-options").replaceChildren(...cams.filter((c) => c.loaded).map((c) => {
      const box = el("div", "sec-cam");
      box.append(el("b", null, camName(c.slug)));
      const now = c.modes[String(tab)] || {};
      for (const [key, label] of opts) {
        const row = el("div", "row");
        const lbl = el("span", "label", label);
        lbl.id = `sec-${c.slug}-${key}`;
        const sw = el("button", "switch");
        sw.type = "button";
        sw.setAttribute("role", "switch");
        sw.setAttribute("aria-checked", String(!!now[key]));
        sw.setAttribute("aria-labelledby", lbl.id);
        sw.onclick = () => {
          const next = { ...now, [key]: !now[key] };
          if (key === "siren" && next.siren && !confirm(`Ligar a sirene no modo ${MODE_NAMES[tab]}? A ${camName(c.slug)} vai tocar a sirene a cada movimento nesse modo.`)) return;
          run(`${MODE_NAMES[tab]} da ${camName(c.slug)} salvo`, [[c.slug, { mode: tab, options: next }]]);
        };
        row.append(lbl, sw);
        box.append(row);
      }
      return box;
    }));

    // schedule editor
    const list = $("#sec-rules");
    if (!rules.length) list.replaceChildren(el("p", "empty", "Nenhum horário. Adicione um para usar o modo Agendado."));
    else list.replaceChildren(...rules.map((r, i) => ruleRow(r, i)));
    $("#sec-targets").replaceChildren(...cams.map((c) => {
      const b = el("button", "pick", camName(c.slug));
      b.type = "button";
      b.setAttribute("aria-pressed", String(targets.has(c.slug)));
      b.onclick = () => { targets.has(c.slug) ? targets.delete(c.slug) : targets.add(c.slug); render(); };
      return b;
    }));
  }

  function ruleRow(r, i) {
    const row = el("div", "sec-rule");
    const days = el("div", "sec-days");
    days.setAttribute("role", "group");
    days.setAttribute("aria-label", "Dias");
    WEEKDAYS_LETTER.forEach((letter, d) => {
      const b = el("button", "pick", letter);
      b.type = "button";
      b.title = WEEKDAYS[d];
      b.setAttribute("aria-label", WEEKDAYS[d]);
      b.setAttribute("aria-pressed", String(r.days.includes(d)));
      b.onclick = () => { r.days = r.days.includes(d) ? r.days.filter((x) => x !== d) : [...r.days, d]; render(); };
      days.append(b);
    });
    const line = el("div", "sched-line");
    const start = timePicker(r.start, "Início", (v) => { r.start = v; });
    const end = timePicker(r.end, "Fim", (v) => { r.end = v; });
    const mode = el("select");
    mode.setAttribute("aria-label", "Modo nesse horário");
    for (const m of [1, 0]) {
      const o = el("option", null, MODE_NAMES[m]);
      o.value = m;
      o.selected = r.mode === m;
      mode.append(o);
    }
    mode.onchange = () => { r.mode = +mode.value; };
    const del = el("button", "ghost small", "Remover");
    del.type = "button";
    del.onclick = () => { rules.splice(i, 1); render(); };
    line.append(el("span", null, "Das"), start, el("span", null, "às"), end, mode, del);
    row.append(days, line);
    return row;
  }

  $("#sec-add").onclick = () => { rules.push({ days: [0, 1, 2, 3, 4, 5, 6], start: "22:00", end: "23:59", mode: 1 }); render(); };
  $("#sec-save").onclick = () => {
    if (!targets.size) { toast("Escolha em quais câmeras aplicar.", { bad: true }); return; }
    if (!rules.length) { toast("Adicione pelo menos um horário.", { bad: true }); return; }
    const body = { rules: rules.map((r) => ({ ...r })) };
    run("Horários salvos e ativados", [...targets].map((s) => [s, body]));
  };

  (async () => {
    try {
      info = await api("/api/security?fresh=1");
    } catch (err) {
      $("#sec-hint").textContent = `Não deu para ler os modos: ${err.message}.`;
      return;
    }
    const first = info.cameras.find((c) => c.rules.length) || info.cameras[0];
    rules = first ? first.rules.map((r) => ({ ...r, days: [...r.days] })) : [];
    for (const c of info.cameras) targets.add(c.slug);
    render();
  })();
}

function renderHome() {
  const tiles = $("#tiles");
  if (!tiles) return;
  const n = data.cameras.length;
  const sub = $("#home-sub");
  if (sub) sub.textContent = `${n} ${n === 1 ? "câmera" : "câmeras"}${data.station ? " e a HomeStation" : ""}`;
  tiles.replaceChildren(...data.cameras.map((cam) => {
    const tile = tpl("tpl-tile").firstElementChild;
    const link = $(".tile-link", tile);
    link.href = `#/cam/${encodeURIComponent(cam.slug)}`;
    link.setAttribute("aria-label", `Ver ${cam.name} ao vivo`);
    const img = $("img", link);
    const events = cam.events || [];
    const lastImage = events.filter((e) => e.has_image).at(-1);
    if (cam.has_thumb) img.src = `/api/cameras/${cam.slug}/thumb.jpg?v=${cam.thumb_at || 0}`;
    else if (lastImage) img.src = `/api/cameras/${cam.slug}/events/${lastImage.id}.jpg`;
    else tile.classList.add("empty");
    $(".tile-name", tile).textContent = cam.name;
    const last = events.at(-1);
    const motion = $(".tile-motion", tile);
    motion.textContent = last ? `Movimento ${ago(last.at)}` : "";
    motion.classList.toggle("fresh", !!last && Date.now() / 1000 - last.at < 600);
    $(".tile-meta", tile).replaceChildren(...vitals(cam));
    $(".tile-lenses", tile).replaceChildren(...lensChoices(cam).map((l) => {
      const a = document.createElement("a");
      a.href = liveHash(cam.slug, l.lens);
      a.title = l.lens === BOTH ? `Ver ${cam.name}, as duas lentes lado a lado` : `Ver ${cam.name}, lente ${l.label.toLowerCase()}`;
      a.innerHTML = `<svg aria-hidden="true"><use href="#${l.icon}"/></svg>`;
      const label = document.createElement("span");
      label.textContent = l.label;
      a.append(label);
      return a;
    }));
    return tile;
  }));

  renderSchedule();

  const recent = data.cameras
    .flatMap((cam) => (cam.events || []).map((ev) => ({ cam, ev })))
    .sort((a, b) => b.ev.at - a.ev.at)
    .slice(0, 12);
  const list = $("#recent");
  if (!recent.length) {
    const p = document.createElement("p");
    p.className = "empty";
    p.textContent = "Nenhum movimento registrado ainda. Quando as câmeras virem algo, as fotos aparecem aqui.";
    list.replaceChildren(p);
  } else {
    const events = recent.map((r) => r.ev);
    list.replaceChildren(...events.map((ev) => eventItem(ev, events, { withName: true })));
  }
}

/* One event: its picture, camera, time and, for a recording on the
   HomeStation, what it saw and how long it is. Opens the viewer. */
function eventItem(ev, list, { withName = false, timeOnly = false } = {}) {
  const cam = camera(ev.slug);
  const name = cam?.name ?? ev.slug;
  const b = document.createElement("button");
  b.type = "button";
  b.className = "event";
  const src = eventImage(ev);
  const pic = document.createElement("span");
  pic.className = "event-pic";
  if (src) {
    const img = document.createElement("img");
    img.src = src;
    img.alt = `${eventTitle(ev)}, ${when(ev.at)}`;
    img.loading = "lazy";
    pic.append(img);
  } else {
    pic.classList.add("no-image");
    pic.textContent = "Sem foto";
  }
  if (ev.people?.length) {
    const who = document.createElement("span");
    who.className = "event-faces";
    who.append(...ev.people.slice(0, 3).map((p) => {
      const face = document.createElement("img");
      face.src = p.face;
      face.alt = "";
      face.loading = "lazy";
      return face;
    }));
    pic.append(who);
  }
  if (ev.kind === "rec" && ev.playable) {
    const d = document.createElement("span");
    d.className = "dur";
    d.innerHTML = '<svg aria-hidden="true"><use href="#i-play"/></svg>';
    d.append(duration(ev.duration));
    pic.append(d);
  }
  b.append(pic);
  if (withName) {
    const n = document.createElement("b");
    n.textContent = name;
    b.append(n);
  }
  const t = document.createElement("span");
  const time = timeOnly ? clock(ev.at) : when(ev.at);
  t.textContent = ev.labels?.length ? `${time}, ${ev.labels.join(" e ")}` : time;
  const names = (ev.people || []).filter((p) => p.name).map((p) => p.name);
  if (names.length) t.textContent += `: ${names.join(", ")}`;
  b.append(t);
  b.onclick = () => openViewer(list, list.indexOf(ev));
  return b;
}

/* Local motion photos and HomeStation recordings share the viewer. */
const asPhoto = (ev) => ({ ...ev, kind: "photo" });
const asRecording = (rec) => ({ ...rec, kind: "rec" });

function eventImage(ev) {
  if (ev.kind === "rec") return ev.thumb;
  return ev.has_image ? `/api/events/${ev.id}.jpg` : null;
}

function eventTitle(ev) {
  const name = camera(ev.slug)?.name ?? ev.slug;
  const names = (ev.people || []).filter((p) => p.name).map((p) => p.name);
  if (names.length) return `${names.join(" e ")} em ${name}`;
  const what = ev.labels?.length ? ev.labels.join(" e ") : "movimento";
  return `${what.charAt(0).toUpperCase()}${what.slice(1)} em ${name}`;
}

function duration(s) {
  const t = Math.max(1, Math.round(s || 0));
  return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
}

function clock(ts) {
  return new Date(ts * 1000).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
}

function fileStamp(ts) {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
}

/* ---------- event viewer: photo, then the recorded video ---------- */

const CLIP_POLL_MS = 700;
let viewerRun = 0; // bumps on every step or close, so stale fetches stop updating the viewer

/* Two players of the same recording: either one's controls play, pause and
   seek both, and the right one follows the left one's clock. */
function pairVideos(a, b) {
  const on = () => !a.hidden && !b.hidden && !!b.currentSrc;
  const follow = (src, dst) => {
    src.addEventListener("play", () => { if (on() && dst.paused) dst.play().catch(() => {}); });
    src.addEventListener("pause", () => { if (on() && !src.ended && !dst.paused) dst.pause(); });
    src.addEventListener("seeking", () => { if (on() && Math.abs(dst.currentTime - src.currentTime) > 0.3) dst.currentTime = src.currentTime; });
    src.addEventListener("ratechange", () => { if (on() && dst.playbackRate !== src.playbackRate) dst.playbackRate = src.playbackRate; });
  };
  follow(a, b);
  follow(b, a);
  a.addEventListener("timeupdate", () => {
    if (on() && !a.paused && !b.paused && !b.seeking && Math.abs(b.currentTime - a.currentTime) > 0.35) b.currentTime = a.currentTime;
  });
  // Both files carry the same microphone: only the left one plays it.
  b.addEventListener("volumechange", () => { if (!b.muted) { b.muted = true; a.muted = false; } });
}

function openViewer(list, index) {
  const dlg = $("#viewer");
  const img = $("#viewer-img");
  const video = $("#viewer-video");
  const videoB = $("#viewer-video-b");
  const stage = $(".viewer-stage", dlg);
  if (!videoB.dataset.paired) { pairVideos(video, videoB); videoB.dataset.paired = "1"; }
  const status = $("#viewer-status");
  const save = $("#viewer-save");
  const lensBox = $("#viewer-lenses");
  let i = Math.max(0, index);
  let lens = 0;

  function setStatus(text, progress = null, { bad = false, retry = null } = {}) {
    status.hidden = !text;
    status.classList.toggle("bad", bad);
    $("#viewer-status-text").textContent = text || "";
    const bar = $("#viewer-progress");
    bar.hidden = progress == null;
    if (progress != null) bar.value = progress;
    const again = $("#viewer-retry");
    again.hidden = !retry;
    again.onclick = retry;
  }

  function unload(v) {
    v.pause();
    v.removeAttribute("src");
    v.load();
    v.hidden = true;
  }
  function showBoth(on) {
    if (!on) unload(videoB);
    dlg.classList.toggle("duo", on);
    stage.classList.toggle("duo", on);
  }

  function showPhoto(ev) {
    unload(video);
    showBoth(false);
    save.onclick = null;
    lensBox.hidden = true;
    const src = eventImage(ev);
    img.hidden = !src;
    if (src) {
      img.src = src;
      img.alt = `${eventTitle(ev)}, ${when(ev.at)}`;
      save.href = src;
      save.download = `${ev.slug}-evento-${fileStamp(ev.at)}.jpg`;
    } else {
      img.removeAttribute("src");
      save.removeAttribute("href");
    }
    save.hidden = !src;
    $("span", save).textContent = "Salvar foto";
  }

  function load(v, url, at) {
    v.hidden = false;
    if (v.src.endsWith(url)) return;
    v.src = url;
    v.addEventListener("loadedmetadata", () => {
      if (at) v.currentTime = Math.min(at, v.duration || at);
    }, { once: true });
  }

  function showVideo(rec, lenses, run) {
    if (run !== viewerRun) return;
    const files = lenses?.length ? lenses : [0];
    if (lens === BOTH ? files.length < 2 : !files.includes(lens)) lens = files[0];
    const both = lens === BOTH;
    const main = both ? 0 : lens;
    const url = (l) => `/api/recordings/${rec.id}/${l}.mp4`;
    const name = (l) => `${rec.slug}${l ? "-zoom" : ""}-${fileStamp(rec.at)}.mp4`;
    const at = video.currentTime || 0;
    const wasPlaying = !video.paused;
    img.hidden = true;
    setStatus("");
    load(video, url(main), at);
    if (both) load(videoB, url(1), at);
    showBoth(both);
    if (wasPlaying || !at) {
      video.play().catch(() => { video.muted = true; video.play().catch(() => {}); });
      if (both) videoB.play().catch(() => {});
    }
    save.href = url(main);
    save.download = name(main);
    // Side by side, the link saves the wide lens and the zoom lens follows as a second file.
    save.onclick = both ? () => {
      const extra = document.createElement("a");
      extra.href = url(1);
      extra.download = name(1);
      document.body.append(extra);
      extra.click();
      extra.remove();
    } : null;
    save.hidden = false;
    $("span", save).textContent = both ? "Salvar vídeos" : "Salvar vídeo";
    $("#viewer-live").href = liveHash(rec.slug, lens);
    const choices = files.length > 1 ? [...files, BOTH] : files;
    lensBox.hidden = choices.length < 2;
    lensBox.replaceChildren(...choices.map((l) => {
      const b = document.createElement("button");
      b.type = "button";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(l === lens));
      b.textContent = l === BOTH ? BOTH_LABEL : l ? "Zoom" : "Aberta";
      b.onclick = () => {
        if (l === lens) return;
        lens = l;
        prefs.set("viewerBoth", l === BOTH);
        showVideo(rec, files, run);
      };
      return b;
    }));
  }

  async function bringVideo(rec, run) {
    const ready = (st) => st?.state === "ready";
    try {
      let st = rec.clip;
      if (!ready(st)) {
        setStatus("Pedindo o vídeo à HomeStation", 0);
        st = await api(`/api/recordings/${rec.id}/clip`, { method: "POST" });
        while (run === viewerRun && !ready(st) && st.state !== "error") {
          const text = st.state === "queued" ? "Esperando outro vídeo terminar de chegar"
            : `Trazendo o vídeo da HomeStation, ${Math.round((st.progress || 0) * 100)}%`;
          setStatus(text, st.progress || 0);
          await new Promise((r) => setTimeout(r, CLIP_POLL_MS));
          st = await api(`/api/recordings/${rec.id}/clip`);
        }
      }
      if (run !== viewerRun) return;
      if (st.state === "error") {
        setStatus(`Não deu para trazer o vídeo: ${st.error}`, null,
          { bad: true, retry: () => { rec.clip = null; bringVideo(rec, run); } });
        return;
      }
      rec.clip = st;
      showVideo(rec, st.lenses, run);
    } catch (err) {
      if (run === viewerRun) {
        setStatus(`Não deu para trazer o vídeo: ${err.message}`, null,
          { bad: true, retry: () => bringVideo(rec, run) });
      }
    }
  }

  async function findRecording(ev, run) {
    setStatus("Procurando o vídeo deste movimento na HomeStation");
    try {
      const q = new URLSearchParams({ slug: ev.slug, at: String(ev.at) });
      const res = await api(`/api/recordings/near?${q}`);
      if (run !== viewerRun) return;
      if (!res.recording?.playable) {
        setStatus("A HomeStation não tem vídeo deste movimento.");
        return;
      }
      ev.recording = asRecording(res.recording);
      bringVideo(ev.recording, run);
    } catch (err) {
      if (run === viewerRun) setStatus(`Sem acesso à lista de vídeos agora: ${err.message}`, null, { bad: true });
    }
  }

  const show = () => {
    const run = ++viewerRun;
    const ev = list[i];
    lens = prefs.get("viewerBoth", false) ? BOTH : 0;
    video.currentTime = 0;
    showPhoto(ev);
    setStatus("");
    $("#viewer-title").textContent = `${eventTitle(ev)}, ${when(ev.at)}`;
    $("#viewer-pos").textContent = list.length > 1 ? `${i + 1} de ${list.length}` : "";
    $("#viewer-newer").disabled = i <= 0;
    $("#viewer-older").disabled = i >= list.length - 1;
    $("#viewer-live").href = `#/cam/${encodeURIComponent(ev.slug)}`;
    if (ev.kind === "rec") {
      if (ev.playable) bringVideo(ev, run);
    } else if (ev.recording) {
      bringVideo(ev.recording, run);
    } else {
      findRecording(ev, run);
    }
  };
  const step = (d) => {
    const next = i + d;
    if (next < 0 || next >= list.length) return;
    i = next;
    show();
  };
  $("#viewer-newer").onclick = () => step(-1);
  $("#viewer-older").onclick = () => step(1);
  $("#viewer-close").onclick = () => dlg.close();
  $("#viewer-live").onclick = () => dlg.close();
  dlg.onclick = (e) => { if (e.target === dlg) dlg.close(); };
  dlg.onclose = () => {
    viewerRun++;
    unload(video);
    showBoth(false);
  };
  dlg.onkeydown = (e) => {
    if (e.target.closest?.("video")) return; // the player's own arrow keys seek
    if (e.key === "ArrowLeft") { e.preventDefault(); step(-1); }
    if (e.key === "ArrowRight") { e.preventDefault(); step(1); }
  };
  show();
  if (!dlg.open) dlg.showModal();
}

/* ---------- events history ---------- */

function dayLabel(ts) {
  const d = new Date(ts * 1000);
  const today = new Date();
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return "Hoje";
  if (d.toDateString() === yesterday.toDateString()) return "Ontem";
  const s = d.toLocaleDateString("pt-BR", { weekday: "long", day: "numeric", month: "long" });
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/* "ontem", "hoje" or "em 23 de dezembro", to finish a sentence. */
function onDay(ts) {
  const label = dayLabel(ts);
  if (label === "Hoje" || label === "Ontem") return label.toLowerCase();
  return `em ${new Date(ts * 1000).toLocaleDateString("pt-BR", { day: "numeric", month: "long" })}`;
}

const EVENT_TYPES = [
  { type: "", name: "Tudo" },
  { type: "person", name: "Pessoas", empty: "com pessoa" },
  { type: "vehicle", name: "Veículos", empty: "com veículo" },
  { type: "motion", name: "Outros movimentos", empty: "de outros movimentos" },
];

/* "2026-12-23" (a date field) -> the first second after that day, local time. */
function dayEnd(value) {
  const [y, m, d] = value.split("-").map(Number);
  return new Date(y, m - 1, d + 1).getTime() / 1000;
}
const dateValue = (t) => {
  const d = new Date(t);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

function showEvents() {
  document.title = "Eventos";
  view.replaceChildren(tpl("tpl-events"));
  let slug = prefs.get("eventsCamera", "");
  if (slug && !camera(slug)) slug = "";
  let kind = prefs.get("eventsType", "");
  if (!EVENT_TYPES.some((t) => t.type === kind)) kind = "";
  let person = prefs.get("eventsPerson", "");  // a named person: only the videos with their face
  let people = [];                                // named people, from /api/faces
  const personName = () => people.find((p) => p.id === person)?.name ?? "essa pessoa";
  let day = "";           // a date chosen in "Ir para o dia": the list starts at the end of it
  let items = [];
  let more = false;
  let source = "rec";     // "rec": HomeStation recordings (cloud list); "photo": photos kept here
  let offline = "";        // why the recordings list is not available

  // Recordings first; when the cloud list fails, the photos kept on this PC.
  async function fetchPage(before) {
    const q = new URLSearchParams({ limit: "40" });
    if (slug) q.set("slug", slug);
    const until = before || (day ? dayEnd(day) : 0);
    if (until) q.set("before", String(until));
    if (source === "rec") {
      try {
        const rq = new URLSearchParams(q);
        if (person) rq.set("person", person);
        else if (kind) rq.set("type", kind);
        const res = await api(`/api/recordings?${rq}`);
        offline = "";
        return { items: res.recordings.map(asRecording), more: res.more };
      } catch (err) {
        if (before || person) throw err;
        source = "photo";
        offline = err.message;
      }
    }
    q.set("limit", "60");
    const res = await api(`/api/events?${q}`);
    return { items: res.events.map(asPhoto), more: res.more };
  }
  async function reload() {
    source = "rec";
    try {
      const page = await fetchPage();
      items = page.items;
      more = page.more;
    } catch (err) {
      items = [];
      toast(`Não foi possível carregar os eventos: ${err.message}`, { bad: true });
    }
    renderDays();
  }
  function renderTypes() {
    $("#ev-type").replaceChildren(...EVENT_TYPES.map((t) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pick";
      b.setAttribute("aria-pressed", String(t.type === kind));
      b.textContent = t.name;
      b.onclick = () => {
        if (t.type === kind) return;
        kind = t.type;
        prefs.set("eventsType", kind);
        renderTypes();
        reload();
      };
      return b;
    }));
  }
  function renderPeople() {
    const box = $("#ev-person");
    box.hidden = !people.length;
    $("#ev-type").hidden = !!person;
    if (!people.length) return;
    box.replaceChildren(...[{ id: "", name: "Qualquer pessoa" }, ...people].map((p) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pick";
      b.setAttribute("aria-pressed", String(p.id === person));
      if (p.cover) {
        const img = document.createElement("img");
        img.src = p.cover;
        img.alt = "";
        b.append(img);
      }
      b.append(p.name);
      b.onclick = () => {
        if (p.id === person) return;
        person = p.id;
        prefs.set("eventsPerson", person);
        renderPeople();
        reload();
      };
      return b;
    }));
  }
  const peopleReady = api("/api/faces").then((info) => {
    people = info.people.filter((p) => p.name);
    if (person && !people.some((p) => p.id === person)) {
      person = "";
      prefs.set("eventsPerson", "");
    }
  }).catch(() => { person = ""; }).finally(renderPeople);
  const dayInput = $("#ev-day");
  const todayBtn = $("#ev-today");
  dayInput.max = dateValue(Date.now());
  dayInput.onchange = () => {
    const value = dayInput.value && dayInput.value < dateValue(Date.now()) ? dayInput.value : "";
    if (value === day) return;
    day = value;
    dayInput.value = day;
    todayBtn.hidden = !day;
    reload();
  };
  todayBtn.onclick = () => {
    day = "";
    dayInput.value = "";
    todayBtn.hidden = true;
    reload();
    dayInput.focus();
  };
  function renderFilter() {
    const options = [{ slug: "", name: "Todas as câmeras" }, ...data.cameras.map((c) => ({ slug: c.slug, name: c.name }))];
    $("#ev-filter").replaceChildren(...options.map((o) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pick";
      b.setAttribute("aria-pressed", String(o.slug === slug));
      b.textContent = o.name;
      b.onclick = () => {
        if (o.slug === slug) return;
        slug = o.slug;
        prefs.set("eventsCamera", slug);
        renderFilter();
        reload();
      };
      return b;
    }));
  }
  function renderDays() {
    const days = $("#days");
    $("#ev-more").hidden = !more;
    const parts = [];
    const type = EVENT_TYPES.find((t) => t.type === kind);
    if (source === "photo") {
      const p = document.createElement("p");
      p.className = "notice";
      p.textContent = `Mostrando as fotos guardadas neste PC${kind ? ", sem o filtro por tipo" : ""}. A lista de vídeos da HomeStation não respondeu: ${offline}.`;
      sessionLink(p, offline);
      parts.push(p);
    }
    if (day && items.length && new Date(items[0].at * 1000).toDateString() !== new Date(dayEnd(day) * 1000 - 1000).toDateString()) {
      const p = document.createElement("p");
      p.className = "notice";
      const what = person ? ` com ${personName()}` : kind && source === "rec" ? ` ${type.empty}` : "";
      p.textContent = `Nenhum evento${what} ${onDay(dayEnd(day) - 1)}. Abaixo, os dias anteriores.`;
      parts.push(p);
    }
    if (!items.length) {
      const p = document.createElement("p");
      p.className = "empty";
      if (person) {
        p.textContent = `Nenhum vídeo com ${personName()}${slug ? " desta câmera" : ""}${day ? " até esse dia" : ""}. Os vídeos aparecem aqui depois que o PC encontra o rosto neles (página Rostos).`;
      } else if (kind && source === "rec") {
        p.textContent = `Nenhuma gravação ${type.empty}${slug ? " desta câmera" : ""}${day ? " até esse dia" : " nos últimos 30 dias"}.`;
      } else if (day) {
        p.textContent = `Nenhum evento${slug ? " desta câmera" : ""} até esse dia.`;
      } else {
        p.textContent = slug
          ? "Nenhum movimento desta câmera registrado ainda."
          : "Nenhum movimento registrado ainda. Cada movimento que as câmeras detectarem aparece aqui, com foto e vídeo.";
      }
      days.replaceChildren(...parts, p);
      return;
    }
    const groups = new Map();
    for (const ev of items) {
      const key = new Date(ev.at * 1000).toDateString();
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(ev);
    }
    days.replaceChildren(...parts, ...[...groups.values()].map((evs) => {
      const section = document.createElement("section");
      section.className = "day";
      const h = document.createElement("h2");
      h.textContent = dayLabel(evs[0].at);
      const count = document.createElement("span");
      count.textContent = evs.length === 1 ? "1 evento" : `${evs.length} eventos`;
      h.append(count);
      const grid = document.createElement("div");
      grid.className = "event-list wide";
      grid.append(...evs.map((ev) => eventItem(ev, items, { withName: !slug, timeOnly: true })));
      section.append(h, grid);
      return section;
    }));
  }
  $("#ev-more").onclick = async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const page = await fetchPage(items[items.length - 1].at);
      const seen = new Set(items.map((x) => x.id));
      items = items.concat(page.items.filter((x) => !seen.has(x.id)));
      more = page.more;
      renderDays();
    } catch (err) {
      toast(`Não foi possível carregar os eventos: ${err.message}`, { bad: true });
    } finally {
      btn.disabled = false;
    }
  };

  renderFilter();
  renderTypes();
  renderPeople();
  renderStation(true);
  if (person) peopleReady.then(reload);  // the person may have been deleted meanwhile
  else reload();
  return {
    leave() {},
    async refresh() {
      renderStation(false);
      if ($("#viewer").open) return; // keep the list the viewer is stepping through
      if (day) return;               // a past day: nothing new will show up there
      try {
        const wanted = source;
        if (wanted === "photo") source = "rec"; // try the recordings again
        const page = await fetchPage();
        if (source !== wanted) {
          items = page.items;
          more = page.more;
          renderDays();
          return;
        }
        const seen = new Set(items.map((x) => x.id));
        const fresh = page.items.filter((x) => !seen.has(x.id) && x.at > (items[0]?.at ?? 0));
        if (fresh.length) {
          items = fresh.concat(items);
          renderDays();
        }
      } catch { /* next poll */ }
    },
  };
}

function sizeText(mb) {
  const n = (v) => v.toLocaleString("pt-BR", { maximumFractionDigits: 1 });
  if (mb >= 1024 * 1024) return `${n(mb / 1024 / 1024)} TB`;
  if (mb >= 1024) return `${n(mb / 1024)} GB`;
  return `${n(mb)} MB`;
}

function meter(label, s) {
  const used = s.used ?? Math.max(0, s.total - s.free);
  const el = document.createElement("div");
  el.className = "meter";
  const top = document.createElement("span");
  top.append(`${label}: `);
  const b = document.createElement("b");
  b.textContent = sizeText(used);
  top.append(b, ` usados de ${sizeText(s.total)}`);
  const track = document.createElement("div");
  track.className = "meter-track";
  const fill = document.createElement("div");
  fill.className = "meter-fill";
  fill.style.width = `${s.total ? Math.min(100, (used / s.total) * 100) : 0}%`;
  track.append(fill);
  el.append(top, track);
  return el;
}

function renderStation(force) {
  const box = $("#station");
  if (!box) return;
  const st = data?.station;
  box.hidden = !st;
  if (!st) return;
  if (!force && (box.querySelector(".busy") || box.contains(document.activeElement))) return;
  const name = document.createElement("div");
  name.className = "station-name";
  const h = document.createElement("h2");
  h.textContent = "HomeStation";
  const model = document.createElement("span");
  model.textContent = `${st.name}, modelo ${st.model}`;
  name.append(h, model);
  const parts = [name];
  if (st.storage?.disk) parts.push(meter("Disco das gravações", st.storage.disk));
  if (st.storage?.internal) parts.push(meter("Memória interna", st.storage.internal));
  const note = document.createElement("p");
  note.className = "station-note";
  note.textContent = "Os vídeos de cada evento ficam gravados nesse disco, e por enquanto só o app Baseus os reproduz. As fotos dos eventos ficam guardadas neste PC por 60 dias.";
  parts.push(note);
  const specs = Object.fromEntries((st.specs || []).map((s) => [s.key, s]));
  const settings = document.createElement("div");
  settings.className = "settings";
  settings.append(...["station_prompt_volume", "station_led"].filter((k) => specs[k])
    .map((k) => settingRow(k, specs[k], st.controls?.[k], (v, row) => setStationControl(k, v, row))));
  parts.push(settings);
  box.replaceChildren(...parts);
}

async function setStationControl(key, value, busyEl) {
  busyEl?.classList.add("busy");
  try {
    const res = await api("/api/station/controls", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, value }),
    });
    data.station = res.station;
  } catch (err) {
    toast(`Não foi possível mudar: ${err.message}`, { bad: true });
  } finally {
    busyEl?.classList.remove("busy");
    renderStation(true);
  }
}

function renderLinks() {
  // "localhost" can stall on IPv6 in players such as VLC; the IPv4 loopback answers at once.
  const hostname = !location.hostname || location.hostname === "localhost" ? "127.0.0.1" : location.hostname;
  $("#links").replaceChildren(...views().map((v) => {
    const row = document.createElement("div");
    row.className = "link-row";
    const name = document.createElement("span");
    name.textContent = v.title;
    const url = `rtsp://${hostname}:${data.rtsp_port}/${v.path}`;
    const code = document.createElement("code");
    code.textContent = url;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "ghost small";
    b.innerHTML = `<svg aria-hidden="true"><use href="#i-copy"/></svg>`;
    b.append("Copiar");
    b.onclick = async () => {
      try {
        await navigator.clipboard.writeText(url);
        toast("Link copiado");
      } catch {
        const range = document.createRange();
        range.selectNodeContents(code);
        getSelection().removeAllRanges();
        getSelection().addRange(range);
        toast("Link selecionado: copie com Ctrl+C");
      }
    };
    row.append(name, code, b);
    return row;
  }));
}

/* ---------- live view ---------- */

function showLive(slug, lens) {
  const cam = camera(slug);
  document.title = `${cam.name} ao vivo`;
  view.replaceChildren(tpl("tpl-live"));
  $("#cam-name").textContent = cam.name;

  const screens = $("#screens");
  const screen = $("#screen");
  const video = $("#video");
  const paneB = $("#screen-b");
  const choices = lensChoices(cam);
  if (!choices.some((l) => l.lens === lens)) lens = 0;
  let current = lens;   // 0 wide, 1 zoom or BOTH (wide on the left, zoom on the right)
  let thumbTimer = null;
  let recorder = null;
  let feedB = null;     // the right-hand pane, only while both lenses are shown
  const viewOf = (l) => views().find((v) => v.slug === slug && v.lens === l);
  const mainPath = (l) => viewOf(l === BOTH ? 0 : l).path;
  const stopRecording = (kind) => { if (kind !== "live" && recorder?.active) recorder.stop(); };

  const feed = new Feed(screen, mainPath(lens), {
    onLive: () => {
      clearTimeout(thumbTimer);
      thumbTimer = saveThumbSoon(feed);
    },
    onState: stopRecording,
  });
  if (prefs.get("sound", false)) setSound(feed, true);

  const zoom = attachZoom(screen, video, $("#zoom-chip"));
  const zoomB = attachZoom(paneB, $("video", paneB), $(".zoom-chip", paneB));
  screens.querySelectorAll(".lens-tag").forEach((tag, i) => { tag.textContent = cam.lenses[i]?.label || ""; });

  function showBoth(on) {
    screens.classList.toggle("duo", on);
    $(".live").classList.toggle("duo", on);
    $(".lens-tag", screen).hidden = !on;
    paneB.hidden = !on;
    if (on && !feedB) feedB = new Feed(paneB, viewOf(1).path, { onState: stopRecording, onLive: saveThumbSoon });
    if (!on && feedB) { feedB.destroy(); feedB = null; }
  }
  function switchLens(l) {
    if (l === current || !choices.some((c) => c.lens === l)) return;
    if (recorder.active) recorder.stop();
    zoom.reset();
    zoomB.reset();
    current = l;
    history.replaceState(null, "", liveHash(slug, l));
    if (feed.path !== mainPath(l)) feed.setPath(mainPath(l));
    showBoth(l === BOTH);
    renderLenses();
  }
  function renderLenses() {
    $("#lenses").replaceChildren(...choices.map((l, i) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "lens";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(l.lens === current));
      b.title = `${l.label} (${i + 1})`;
      b.innerHTML = `<svg aria-hidden="true"><use href="#${l.icon}"/></svg>`;
      b.append(l.label);
      b.onclick = () => switchLens(l.lens);
      return b;
    }));
  }
  showBoth(current === BOTH);
  renderLenses();

  zoneEditor = makeZoneEditor(slug, screen, $("#zones"), $("#zone-bar"), () => {
    if (current !== 0) switchLens(0); // zones are drawn on the wide lens
    zoom.reset();
  });

  const soundBtn = $("#sound");
  bindSoundButton(feed, soundBtn);
  soundBtn.onclick = () => {
    const on = video.muted;
    setSound(feed, on);
    prefs.set("sound", on);
  };

  $("#photo").onclick = () => {
    const c = current === BOTH ? sideBySide(feed.snapshot(), feedB?.snapshot()) : feed.snapshot();
    if (!c) return toast(current === BOTH ? "Espere as duas imagens aparecerem para salvar a foto" : "Espere a imagem aparecer para salvar a foto", { bad: true });
    const name = current === BOTH ? `${slug}-lado-a-lado` : viewOf(current).path;
    c.toBlob((blob) => saveBlob(blob, `${name}-${stamp()}.jpg`, "photo"), "image/jpeg", 0.92);
  };

  const recBtn = $("#rec");
  const recChip = $("#rec-chip");
  // Side by side, each lens is recorded into its own file, at full size.
  let recStamp = "";
  const recA = makeRecorder(feed, () => `${mainPath(current)}-${recStamp}`, (on, ms) => {
    recBtn.setAttribute("aria-pressed", String(on));
    $("use", recBtn).setAttribute("href", on ? "#i-stop" : "#i-rec");
    $("span", recBtn).textContent = on ? "Parar" : "Gravar";
    recChip.hidden = !on;
    const sec = Math.floor(ms / 1000);
    recChip.textContent = `Gravando ${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;
  });
  let recB = null;
  recorder = {
    get active() { return recA.active || !!recB?.active; },
    start() {
      recStamp = stamp();
      recA.start();
      if (recA.active && current === BOTH && feedB?.live) {
        recB = makeRecorder(feedB, () => `${viewOf(1).path}-${recStamp}`, () => {});
        recB.start();
      }
    },
    stop() {
      recA.stop();
      recB?.stop();
      recB = null;
    },
  };
  recBtn.onclick = () => (recorder.active ? recorder.stop() : recorder.start());

  $("#float").onclick = () => openFloat(feed, viewOf(current === BOTH ? 0 : current));
  $("#full").onclick = () => toggleFullscreen(screens, video);

  const box = $("#settings-box");
  box.open = prefs.get("settingsOpen", true);
  box.addEventListener("toggle", () => prefs.set("settingsOpen", box.open));

  renderPanel(slug);
  const talker = attachTalk(slug);

  return {
    leave() {
      talker.stop();
      zoneEditor?.close();
      zoneEditor = null;
      if (recorder.active) recorder.stop();
      clearTimeout(thumbTimer);
      if (feed.live) saveThumb(feed);
      if (feedB?.live) saveThumb(feedB);
      zoom.detach();
      zoomB.detach();
      feed.destroy();
      feedB?.destroy();
    },
    refresh() {
      const busy = document.querySelector(".busy");
      const sliding = document.activeElement?.matches?.('input[type="range"]');
      if (!busy && !sliding) renderPanel(slug);
    },
    key(e) {
      const k = e.key.toLowerCase();
      const actions = {
        m: () => soundBtn.click(),
        f: () => $("#full").click(),
        s: () => $("#photo").click(),
        r: () => recBtn.click(),
        t: () => { if (talker.active) talker.stop(); else talker.start(); },
        p: () => $("#float").click(),
        1: () => switchLens(choices[0]?.lens),
        2: () => switchLens(choices[1]?.lens),
        3: () => switchLens(choices[2]?.lens),
        0: () => zoom.reset(),
        "+": () => zoom.by(1.25),
        "=": () => zoom.by(1.25),
        "-": () => zoom.by(0.8),
        escape: () => {
          if (zoneEditor?.active) zoneEditor.close();
          else if (!document.fullscreenElement) location.hash = "#/";
        },
      };
      if (zoneEditor?.active && k !== "escape") return false;
      if (!actions[k]) return false;
      if (!e.repeat) actions[k](); // a held key must not toggle the microphone on and off
      return true;
    },
  };
}

/* ---------- controls ---------- */

const LABELS = {
  security_mode: { label: "Modo de segurança", options: { home: "Em casa", away: "Fora de casa", disarmed: "Desarmado" }, scheduled: "Agendado" },
  camera_on: { label: "Câmera ligada", note: "Desligada, ela não grava nem detecta movimento.", confirmOff: "Desligar a câmera? Ela para de gravar e de detectar movimento." },
  motion_detection: { label: "Detectar movimento" },
  motion_sensitivity: { label: "Sensibilidade do sensor" },
  detection_type: { label: "Tipo de detecção", options: { all: "Qualquer movimento", human: "Só pessoas" } },
  vehicle_detection: { label: "Reconhecer veículos", note: "Carros e motos também contam como detecção e aparecem como veículo em Eventos." },
  power_mode: { label: "Modo de gravação", options: { battery: "Bateria máxima", surveillance: "Vigilância máxima", custom: "Personalizado" } },
  notification_mode: { label: "Notificação no celular", options: { text: "Só texto, chega antes", thumbnail: "Com foto" }, note: "Vale para o app Baseus no celular." },
  clip_length: { label: "Duração máxima de cada gravação", unit: " s" },
  retrigger: { label: "Intervalo entre gravações", unit: " s", note: "Espera antes de começar outra gravação depois que uma termina." },
  end_clip: { label: "Parar quando o movimento acabar", note: "Encerra a gravação antes da duração máxima se não houver mais movimento." },
  record_audio: { label: "Microfone nas gravações", note: "Não muda o som ao vivo deste app." },
  power_saving: { label: "Economia de energia reforçada", note: "Aumenta o intervalo entre detecções para gastar menos bateria, como no app oficial." },
  night_vision: { label: "Visão noturna", options: { b_w_night_vision: "Preto e branco", spotlight_night_vision: "Colorida com holofote", turn_off: "Desligada" } },
  video_logo: { label: "Data e hora na imagem" },
  status_led: { label: "Luz de status" },
  speaker_volume: { label: "Volume do alto-falante" },
  prompt_volume: { label: "Volume dos avisos de voz" },
  station_prompt_volume: { label: "Volume dos avisos de voz" },
  station_led: { label: "Luz de status" },
  solar_follow: { label: "Seguir o sol" },
};
const SETTING_GROUPS = [
  { title: "Proteção", keys: ["security_mode", "camera_on"] },
  { title: "Detecção", keys: ["motion_detection", "detection_type", "vehicle_detection", "motion_sensitivity", "zones"] },
  { title: "Gravação e bateria", keys: ["power_mode", "clip_length", "retrigger", "end_clip", "power_saving", "record_audio"] },
  { title: "Painel solar", keys: ["solar_follow", "solar_manual"] },
  { title: "Imagem e som", keys: ["privacy", "night_vision", "video_logo", "status_led", "speaker_volume", "prompt_volume"] },
  { title: "Celular", keys: ["notification_mode"] },
];
const CUSTOM_RECORDING = ["clip_length", "retrigger", "end_clip"];
const POWER_NOTES = {
  battery: "Gravações curtas, para a bateria durar mais.",
  surveillance: "Gravações longas, para não perder nada. Gasta mais bateria.",
  custom: "A duração e o intervalo são os escolhidos abaixo. Mudar um deles também escolhe este modo.",
};

/* What the power mode means, with the clip settings the camera really has now. */
function powerNote(c) {
  const base = POWER_NOTES[c.power_mode] || "";
  if (c.power_mode === "custom" || c.clip_length == null) return base;
  return `${base} Agora: até ${c.clip_length} s por gravação, ${c.retrigger ?? 0} s entre uma e outra.`;
}

/* What the panel is doing, with the official app's advice on space around it. */
function solarNote(c) {
  return c.solar_follow
    ? "O painel gira sozinho para pegar mais sol. Para gastar menos bateria, ele muda o ângulo de tempos em tempos (até 2 horas entre um ajuste e outro). Deixe espaço livre em volta dele."
    : "O painel está parado no ângulo escolhido abaixo.";
}

/* The rotating solar panel turned by hand, as in the official app: one step
   per press, and calibration. Shown only while it is not following the sun. */
const SOLAR_DONE = {
  left: "O painel girou 5° para a esquerda.",
  right: "O painel girou 5° para a direita.",
  calibrate: "Calibração do painel enviada.",
};
function solarRow(cam) {
  const row = el("div", "row");
  const label = el("span", "label", "Girar à mão");
  label.id = "lbl-solar-manual";
  const group = el("div", "choice full");
  group.setAttribute("role", "group");
  group.setAttribute("aria-labelledby", label.id);
  const send = async (action) => {
    if (action === "calibrate" && !confirm("O painel vai girar para se calibrar. Deixe o espaço em volta dele livre. Continuar?")) return;
    row.classList.add("busy");
    group.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      const res = await api(`/api/cameras/${cam.slug}/solar`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      });
      cam.controls = res.controls;
      toast(SOLAR_DONE[action]);
    } catch (err) {
      if (err.body?.controls) cam.controls = err.body.controls;
      toast(`O painel não respondeu: ${err.message}`, { bad: true });
    } finally {
      if (location.hash.startsWith(`#/cam/${encodeURIComponent(cam.slug)}`)) renderPanel(cam.slug);
    }
  };
  for (const [action, text] of [["left", "Para a esquerda"], ["right", "Para a direita"], ["calibrate", "Calibrar"]]) {
    const b = el("button", null, text);
    b.type = "button";
    b.onclick = () => send(action);
    group.append(b);
  }
  row.append(label, group, el("span", "note", "Cada toque gira o painel 5°. Para ele voltar a seguir o sol, ligue a opção acima."));
  return row;
}

/* One setting: a switch, a slider or a set of choices. apply(value, row) writes it. */
function settingRow(key, spec, value, apply, note) {
  const meta = LABELS[key] || { label: key };
  const unit = meta.unit ?? "%";
  const row = document.createElement("div");
  row.className = "row";
  const label = document.createElement("span");
  label.className = "label";
  label.id = `lbl-${key}`;
  label.textContent = meta.label;
  row.append(label);

  if (spec.platform === "switch") {
    const sw = document.createElement("button");
    sw.type = "button";
    sw.className = "switch";
    sw.setAttribute("role", "switch");
    sw.setAttribute("aria-checked", String(!!value));
    sw.setAttribute("aria-labelledby", label.id);
    sw.onclick = () => {
      if (meta.confirmOff && value && !confirm(meta.confirmOff)) return;
      apply(!value, row);
    };
    row.append(sw);
  } else if (spec.platform === "number") {
    const out = document.createElement("output");
    out.textContent = value != null ? `${value}${unit}` : "";
    row.append(out);
    const input = document.createElement("input");
    input.type = "range";
    input.className = "full";
    input.min = spec.min ?? 0;
    input.max = spec.max ?? 100;
    input.step = spec.step ?? 1;
    input.value = value ?? 50;
    input.setAttribute("aria-labelledby", label.id);
    input.oninput = () => { out.textContent = `${input.value}${unit}`; };
    input.onchange = () => apply(Number(input.value), row);
    row.append(input);
  } else {
    const group = document.createElement("div");
    group.className = "choice full";
    group.setAttribute("role", "radiogroup");
    group.setAttribute("aria-labelledby", label.id);
    for (const opt of spec.options) {
      const b = document.createElement("button");
      b.type = "button";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(value === opt));
      b.textContent = meta.options?.[opt] || opt;
      b.onclick = () => { if (value !== opt) apply(opt, row); };
      group.append(b);
    }
    row.append(group);
  }
  if (note ?? meta.note) {
    const n = document.createElement("span");
    n.className = "note";
    n.textContent = note ?? meta.note;
    row.append(n);
  }
  return row;
}

/* The mode follows the app's schedule: show it, without the choices, since
   picking Em casa, Fora de casa or Desarmado here would end that schedule. */
function scheduledModeRow(cam) {
  const row = el("div", "row");
  row.append(el("span", "label", LABELS.security_mode.label), el("output", null, LABELS.security_mode.scheduled));
  const note = el("span", "note", "Segue os horários da página Segurança (os mesmos da aba Segurança do app Baseus). Para mudar ou sair do agendamento, use a página Segurança.");
  row.append(note);
  return row;
}

function areaRow(cam, kind) {
  const area = AREAS[kind];
  const row = document.createElement("div");
  row.className = "row";
  const label = document.createElement("span");
  label.className = "label";
  label.textContent = area.title;
  const b = document.createElement("button");
  b.type = "button";
  b.className = "ghost small";
  b.textContent = "Editar no vídeo";
  b.onclick = () => zoneEditor?.open(kind);
  const note = document.createElement("span");
  note.className = "note";
  note.textContent = area.summary((cam[area.field] || []).length);
  row.append(label, b, note);
  return row;
}

/* ---------- areas drawn on the picture: detection zones and privacy areas ---------- */

const ZONE_W = 2560;   // areas are in the camera's own picture coordinates
const ZONE_H = 1440;

function zoneRect(z) {
  const xs = (z.area || []).map((p) => p.x);
  const ys = (z.area || []).map((p) => p.y);
  return { x1: Math.min(...xs), y1: Math.min(...ys), x2: Math.max(...xs), y2: Math.max(...ys), sensitivity: z.sensitivity ?? 3 };
}

const AREAS = {
  zones: {
    field: "zones", max: 4, name: "Zona",
    read: zoneRect,
    title: "Zonas de detecção",
    hint: "Arraste sobre o vídeo para desenhar uma zona (até 4). A câmera só avisa de movimento dentro das zonas. Sem nenhuma, ela vigia a imagem inteira.",
    save: "Salvar zonas",
    summary: (n) => (n ? `${n === 1 ? "1 zona" : `${n} zonas`}: a câmera só avisa de movimento dentro delas.` : "Nenhuma zona: a câmera vigia a imagem inteira."),
    saved: (n) => (n ? "Zonas salvas na câmera" : "Zonas apagadas: a câmera vigia a imagem inteira"),
  },
  privacy: {
    field: "privacy", max: 2, name: "Área",
    read: (z) => ({ x1: z.x, y1: z.y, x2: z.x + z.w, y2: z.y + z.h }),
    title: "Áreas de privacidade",
    hint: "Arraste sobre o vídeo para cobrir uma parte da imagem (até 2), como a janela de um vizinho. A câmera pinta essas áreas de preto no ao vivo e nas gravações, nas duas lentes.",
    save: "Salvar áreas",
    summary: (n) => (n ? `${n === 1 ? "1 área coberta" : `${n} áreas cobertas`} de preto, no ao vivo e nas gravações.` : "Nenhuma: a imagem aparece inteira."),
    saved: (n) => (n ? "Áreas de privacidade salvas na câmera" : "Áreas de privacidade apagadas: a imagem aparece inteira"),
  },
};

function makeZoneEditor(slug, screen, layer, bar, prepare) {
  let zones = [];
  let drawing = null;
  let kind = "zones";
  let area = AREAS.zones;
  for (const type of ["pointerdown", "wheel", "dblclick"]) layer.addEventListener(type, (e) => e.stopPropagation());

  const point = (e) => {
    const r = layer.getBoundingClientRect();
    const fx = Math.min(Math.max((e.clientX - r.left) / r.width, 0), 1);
    const fy = Math.min(Math.max((e.clientY - r.top) / r.height, 0), 1);
    return { x: Math.round(fx * ZONE_W), y: Math.round(fy * ZONE_H) };
  };
  const norm = (z) => ({
    x1: Math.min(z.x1, z.x2), y1: Math.min(z.y1, z.y2),
    x2: Math.max(z.x1, z.x2), y2: Math.max(z.y1, z.y2), sensitivity: z.sensitivity,
  });
  function box(z, index) {
    const n = norm(z);
    const el = document.createElement("div");
    el.className = index < 0 ? "zone drawing" : "zone";
    el.style.left = `${(n.x1 / ZONE_W) * 100}%`;
    el.style.top = `${(n.y1 / ZONE_H) * 100}%`;
    el.style.width = `${((n.x2 - n.x1) / ZONE_W) * 100}%`;
    el.style.height = `${((n.y2 - n.y1) / ZONE_H) * 100}%`;
    if (index >= 0) {
      const name = document.createElement("span");
      name.className = "zone-label";
      name.textContent = `${area.name} ${index + 1}`;
      const del = document.createElement("button");
      del.type = "button";
      del.className = "zone-del";
      del.title = `Apagar ${area.name.toLowerCase()} ${index + 1}`;
      del.setAttribute("aria-label", del.title);
      del.innerHTML = '<svg aria-hidden="true"><use href="#i-close"/></svg>';
      del.onclick = () => { zones.splice(index, 1); render(); };
      el.append(name, del);
    }
    return el;
  }
  function render() {
    layer.replaceChildren(...zones.map((z, i) => box(z, i)), ...(drawing ? [box(drawing, -1)] : []));
  }

  layer.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.target.closest(".zone-del")) return;
    if (zones.length >= area.max) {
      toast(`No máximo ${area.max}. Apague uma para desenhar outra.`, { bad: true });
      return;
    }
    const p = point(e);
    drawing = { x1: p.x, y1: p.y, x2: p.x, y2: p.y, sensitivity: 3 };
    layer.setPointerCapture(e.pointerId);
    render();
  });
  layer.addEventListener("pointermove", (e) => {
    if (!drawing) return;
    const p = point(e);
    drawing.x2 = p.x;
    drawing.y2 = p.y;
    render();
  });
  layer.addEventListener("pointerup", () => {
    if (!drawing) return;
    const z = norm(drawing);
    drawing = null;
    if (z.x2 - z.x1 >= 80 && z.y2 - z.y1 >= 80) zones.push(z);
    render();
  });
  layer.addEventListener("pointercancel", () => { drawing = null; render(); });

  function open(which = "zones") {
    if (!layer.hidden) close();
    kind = which;
    area = AREAS[kind];
    prepare();
    zones = (camera(slug)?.[area.field] || []).map(area.read);
    layer.classList.toggle("privacy", kind === "privacy");
    bar.classList.toggle("privacy", kind === "privacy");
    $("#zone-hint").textContent = area.hint;
    $("#zone-save").textContent = area.save;
    layer.hidden = false;
    bar.hidden = false;
    screen.classList.add("editing");
    render();
    bar.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
  function close() {
    drawing = null;
    layer.hidden = true;
    bar.hidden = true;
    screen.classList.remove("editing");
    layer.replaceChildren();
  }
  $("#zone-cancel").onclick = close;
  $("#zone-clear").onclick = () => { zones = []; render(); };
  $("#zone-save").onclick = async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api(`/api/cameras/${slug}/${kind}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ zones }),
      });
      const cam = camera(slug);
      if (cam) cam[area.field] = res.zones;
      toast(area.saved(res.zones.length));
      close();
      renderPanel(slug);
    } catch (err) {
      toast(`Não foi possível salvar: ${err.message}`, { bad: true });
    } finally {
      btn.disabled = false;
    }
  };
  return { open, close, get active() { return !layer.hidden; } };
}

async function setControl(slug, key, value, busyEl) {
  busyEl?.classList.add("busy");
  try {
    const res = await api(`/api/cameras/${slug}/controls`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, value }),
    });
    const cam = camera(slug);
    if (cam) cam.controls = res.controls;
    return true;
  } catch (err) {
    const cam = camera(slug);
    if (cam && err.body?.controls) cam.controls = err.body.controls;
    toast(`Não foi possível mudar: ${err.message}`, { bad: true });
    return false;
  } finally {
    busyEl?.classList.remove("busy");
    if (location.hash.startsWith(`#/cam/${encodeURIComponent(slug)}`)) renderPanel(slug);
  }
}

function renderPanel(slug) {
  const cam = camera(slug);
  if (!cam || !$("#settings")) return;
  const c = cam.controls || {};
  const specs = Object.fromEntries((data.control_specs || []).map((s) => [s.key, s]));

  const bat = batteryBox(cam);
  $("#battery").replaceChildren(...(bat ? [bat] : []));
  $("#battery").hidden = !bat;
  $("#vitals").replaceChildren(...vitals(cam, { battery: !bat }));

  // spotlight
  const lamp = $("#lamp");
  const on = !!c.spotlight;
  lamp.setAttribute("aria-pressed", String(on));
  $("#lamp-label").textContent = on ? "Apagar holofote" : "Acender holofote";
  lamp.onclick = () => setControl(slug, "spotlight", !on, lamp);
  const bri = $("#bri");
  // Only some models dim the spotlight (the server leaves the value out otherwise).
  bri.closest(".slider").hidden = !("spotlight_brightness" in c);
  bri.value = c.spotlight_brightness ?? 50;
  $("#bri-out").textContent = `${bri.value}%`;
  bri.oninput = () => { $("#bri-out").textContent = `${bri.value}%`; };
  bri.onchange = () => setControl(slug, "spotlight_brightness", Number(bri.value), bri.closest(".slider"));

  // siren: hold to start, tap to stop
  const siren = $("#siren");
  const sirenOn = !!c.siren;
  siren.classList.toggle("on", sirenOn);
  siren.style.setProperty("--hold", `${SIREN_HOLD_MS}ms`);
  $("#siren-label").textContent = sirenOn ? "Sirene tocando. Toque para desligar" : "Segure para tocar a sirene";
  let holdTimer = null;
  const cancel = () => { clearTimeout(holdTimer); siren.classList.remove("holding"); };
  const hold = () => {
    siren.classList.add("holding");
    holdTimer = setTimeout(() => { siren.classList.remove("holding"); setControl(slug, "siren", true, siren); }, SIREN_HOLD_MS);
  };
  siren.onpointerdown = (e) => {
    if (sirenOn) return;
    e.preventDefault();
    siren.setPointerCapture?.(e.pointerId);
    hold();
  };
  siren.onpointerup = siren.onpointercancel = siren.onpointerleave = cancel;
  siren.onclick = () => { if (sirenOn) setControl(slug, "siren", false, siren); };
  siren.onkeydown = (e) => {
    if (sirenOn || (e.key !== " " && e.key !== "Enter") || e.repeat) return;
    e.preventDefault();
    e.stopPropagation();
    hold();
  };
  siren.onkeyup = cancel;

  // settings, in groups
  const rows = [];
  const shown = (k) => {
    if (AREAS[k]) return Array.isArray(cam[AREAS[k].field]);
    if (k === "solar_manual") return c.solar_follow === false;
    if (k === "solar_follow" && c.solar_follow == null) return false;
    if (!specs[k]) return false;
    if (CUSTOM_RECORDING.includes(k) && c.power_mode && c.power_mode !== "custom") return false;
    if ((k === "detection_type" || k === "vehicle_detection") && c.motion_detection === false) return false;
    return true;
  };
  for (const group of SETTING_GROUPS) {
    const keys = group.keys.filter(shown);
    if (!keys.length) continue;
    const title = document.createElement("h3");
    title.className = "group-title";
    title.textContent = group.title;
    rows.push(title);
    for (const key of keys) {
      const note = key === "power_mode" ? powerNote(c) : key === "solar_follow" ? solarNote(c) : undefined;
      rows.push(AREAS[key] ? areaRow(cam, key)
        : key === "solar_manual" ? solarRow(cam)
        : key === "security_mode" && cam.security?.mode === 3 ? scheduledModeRow(cam)
        : settingRow(key, specs[key], c[key], (v, row) => setControl(slug, key, v, row), note));
    }
  }
  $("#settings").replaceChildren(...rows);

  // motion events
  const events = [...(cam.events || [])].reverse();
  const list = $("#events");
  if (!events.length) {
    const p = document.createElement("p");
    p.className = "empty";
    p.textContent = "Nenhum movimento registrado ainda.";
    list.replaceChildren(p);
  } else {
    list.replaceChildren(...events.map((ev) => eventItem(ev, events)));
  }
}


/* ---------- mosaic: several cameras at once ---------- */

function showMosaic() {
  document.title = "Todas as câmeras ao vivo";
  view.replaceChildren(tpl("tpl-mosaic"));
  const all = views();
  let chosen = prefs.get("mosaic", null);
  if (!Array.isArray(chosen)) chosen = all.filter((v) => v.lens === 0).map((v) => v.path);
  chosen = all.map((v) => v.path).filter((p) => chosen.includes(p));
  if (!chosen.length) chosen = all.filter((v) => v.lens === 0).map((v) => v.path);

  const grid = $("#grid");
  const tiles = new Map(); // path -> { el, feed }
  let focus = null;

  function renderPicks() {
    $("#picks").replaceChildren(...all.map((v) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pick";
      b.setAttribute("aria-pressed", String(chosen.includes(v.path)));
      b.title = chosen.includes(v.path) ? `Tirar ${v.title} do mosaico` : `Mostrar ${v.title} no mosaico`;
      b.innerHTML = `<svg aria-hidden="true"><use href="#${v.lens ? "fov-zoom" : "fov-wide"}"/></svg>`;
      b.append(v.title);
      b.onclick = () => toggle(v.path);
      return b;
    }));
  }

  function toggle(path) {
    if (chosen.includes(path)) {
      if (chosen.length === 1) return toast("Deixe pelo menos uma câmera no mosaico");
      chosen = chosen.filter((p) => p !== path);
    } else {
      chosen = all.map((v) => v.path).filter((p) => p === path || chosen.includes(p));
    }
    prefs.set("mosaic", chosen);
    sync();
    renderPicks();
  }

  function layout() {
    const n = focus ? 1 : chosen.length;
    const cols = n <= 1 ? 1 : n <= 4 ? 2 : 3;
    grid.style.setProperty("--cols", cols);
    grid.style.setProperty("--rows", Math.ceil(n / cols));
    tiles.forEach((t, p) => { t.el.hidden = !!focus && focus !== p; });
  }

  function makeTile(path) {
    const v = findView(path);
    const el = tpl("tpl-mtile").firstElementChild;
    $(".m-name", el).textContent = v.title;
    const feed = new Feed(el, path, {
      wakeText: "Acordando a câmera",
      onLive: saveThumbSoon,
    });
    const soundBtn = $(".sound", el);
    bindSoundButton(feed, soundBtn, (on) => el.classList.toggle("has-sound", on));
    soundBtn.onclick = () => setSound(feed, feed.video.muted);
    $(".float", el).onclick = () => openFloat(feed, v);
    $(".open", el).href = v.hash;
    el.addEventListener("dblclick", (e) => {
      if (e.target.closest("button, a")) return;
      focus = focus === path ? null : path;
      layout();
    });
    return { el, feed };
  }

  function sync() {
    for (const [p, t] of tiles) {
      if (chosen.includes(p)) continue;
      t.feed.destroy();
      t.el.remove();
      tiles.delete(p);
      if (focus === p) focus = null;
    }
    for (const p of chosen) if (!tiles.has(p)) tiles.set(p, makeTile(p));
    grid.replaceChildren(...chosen.map((p) => tiles.get(p).el));
    layout();
  }

  renderPicks();
  sync();
  $("#m-full").onclick = () => toggleFullscreen($("#mosaic"));

  return {
    leave() { tiles.forEach((t) => t.feed.destroy()); },
    key(e) {
      const k = e.key.toLowerCase();
      if (k === "f") { $("#m-full").click(); return true; }
      if (k === "escape" && focus) { focus = null; layout(); return true; }
      const n = Number(k);
      if (n >= 1 && n <= chosen.length) { focus = focus === chosen[n - 1] ? null : chosen[n - 1]; layout(); return true; }
      return false;
    },
  };
}

/* ---------- mini player (floating window) ---------- */

function showMini(path) {
  const v = findView(path);
  document.title = v.title;
  view.replaceChildren(tpl("tpl-mini"));
  const root = $("#mini");
  $(".m-name", root).textContent = v.title;
  const feed = new Feed(root, path, { wakeText: "Acordando a câmera" });
  const soundBtn = $(".sound", root);
  bindSoundButton(feed, soundBtn);
  soundBtn.onclick = () => {
    const on = feed.video.muted;
    setSound(feed, on);
    prefs.set("miniSound", on);
  };
  if (prefs.get("miniSound", false)) setSound(feed, true);
  const openFull = () => {
    if (host) host.postMessage({ type: "open", hash: v.hash });
    else if (window.opener && !window.opener.closed) { window.opener.location.hash = v.hash; window.opener.focus(); }
    else location.hash = v.hash;
  };
  $(".open", root).onclick = openFull;
  root.addEventListener("dblclick", (e) => { if (!e.target.closest("button")) openFull(); });
  return {
    leave() { feed.destroy(); },
    key(e) {
      if (e.key === "Escape" && (host || window.opener)) { window.close(); return true; }
      if (e.key.toLowerCase() !== "m") return false;
      soundBtn.click();
      return true;
    },
  };
}

/* ---------- start ---------- */

async function poll() {
  try { await load(); } catch { return; }
  renderNav();
  page?.refresh?.();
}

function listenToHost() {
  if (!host) return;
  document.documentElement.classList.add("native");
  host.addEventListener("message", (e) => {
    const msg = e.data || {};
    if (msg.type === "navigate" && typeof msg.hash === "string") {
      location.hash = msg.hash;
    } else if (msg.type === "saved") {
      toast(msg.kind === "clip" ? `Vídeo salvo em ${msg.folder}` : `Foto salva em ${msg.folder}`, {
        action: { label: "Mostrar", run: () => host.postMessage({ type: "reveal", path: msg.path }) },
      });
    }
  });
}

async function main() {
  try {
    await load();
  } catch (err) {
    const p = document.createElement("p");
    p.className = "failed";
    p.textContent = `O sistema das câmeras não respondeu (${err.message}). Tentando de novo em alguns segundos.`;
    view.replaceChildren(p);
    setTimeout(main, 5000);
    return;
  }
  window.addEventListener("hashchange", route);
  document.addEventListener("keydown", (e) => {
    if (host && e.key === "F11") {
      // In the Windows app, F11 makes the whole window full screen.
      e.preventDefault();
      if (document.fullscreenElement) document.exitFullscreen();
      else document.documentElement.requestFullscreen();
      return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey || e.target.closest?.("input, textarea, select")) return;
    if (document.querySelector("dialog[open]")) return; // the photo viewer has its own keys
    if (page?.key?.(e)) e.preventDefault();
  });
  route();
  setInterval(poll, POLL_MS);
  if (!host && "serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register("sw.js").catch(() => {});
  }
  host?.postMessage({ type: "ready" });
}

listenToHost();
main();
