const PREFIX = "pem-static-";
const CACHE = `${PREFIX}v7`;
const ASSETS = ["/", "/index.html", "/prefs.js", "/labels.js", "/history.js", "/risk.js", "/app.js", "/app.css", "/manifest.webmanifest", "/icon.svg",
  "/vendor/echarts.min.js", "/vendor/lightweight-charts.min.js"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k.startsWith(PREFIX) && k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/v1/")) {
    return;
  }
  if (url.search || !ASSETS.includes(url.pathname)) {
    return;
  }
  event.respondWith(fetch(event.request).then((response) => {
    if (response.ok) {
      const copy = response.clone();
      event.waitUntil(caches.open(CACHE).then((cache) => cache.put(event.request, copy)));
    }
    return response;
  }).catch(() => caches.open(CACHE).then((cache) => cache.match(event.request))));
});
