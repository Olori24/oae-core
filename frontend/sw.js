const CACHE_NAME = "oae-core-shell-v12";
const SHELL = ["/", "/manifest.webmanifest", "/assets/app.css", "/assets/app.js", "/assets/command.css", "/assets/command.js", "/assets/prompt-mission.css", "/assets/prompt-mission.js", "/assets/tools.css", "/assets/tools.js", "/assets/i18n.js", "/assets/multilingual.css", "/assets/multilingual-runtime.js", "/assets/icons/icon-192.svg", "/assets/icons/icon-512.svg"];

// API, MCP, OAuth, hosted-app and preview traffic is network-only: never
// served from cache and never answered with the HTML shell fallback
// (a cached "/" for a /v1/ call reads as a truncated/non-JSON success).
const NETWORK_ONLY_PREFIXES = ["/v1/", "/oauth/", "/apps/", "/preview/"];
function isNetworkOnly(pathname) {
  return pathname === "/mcp" || pathname.startsWith("/mcp/")
    || NETWORK_ONLY_PREFIXES.some((prefix) => pathname.startsWith(prefix));
}

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key)))).then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) return;
  if (isNetworkOnly(url.pathname)) return; // straight to network, no fallback
  event.respondWith(fetch(event.request).then((response) => {
    if (response.ok && (url.pathname === "/" || url.pathname.startsWith("/assets/"))) {
      const copy = response.clone();
      caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy));
    }
    return response;
  }).catch(async () => {
    const cached = await caches.match(event.request);
    if (cached) return cached;
    // HTML shell fallback is for page navigations only.
    if (event.request.mode === "navigate") return caches.match("/");
    throw new Error("offline and not cached");
  }));
});
