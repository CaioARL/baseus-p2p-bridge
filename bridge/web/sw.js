// Keeps the app shell available so the installed app opens instantly;
// camera data and video always come from the network.
const SHELL = "cameras-v13";
const FILES = ["./", "index.html", "style.css", "app.js", "manifest.webmanifest", "icon-192.png", "icon-512.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(FILES)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== SHELL).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/")) return;
  // Network first, so updates show up; the cache only covers being offline.
  e.respondWith(fetch(e.request)
    .then((r) => {
      const copy = r.clone();
      if (r.ok) caches.open(SHELL).then((c) => c.put(e.request, copy));
      return r;
    })
    .catch(() => caches.match(e.request)));
});
