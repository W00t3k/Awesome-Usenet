// Self-healing kill switch: recover clients stuck on a broken cached bundle.
// Wipes every cache, unregisters this worker, and reloads open pages so they
// fetch everything fresh from the network. No offline caching while active.
self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("activate", (e) => {
  // Wipe caches and unregister. Do NOT navigate/reload clients — combined with
  // per-load re-registration that caused an endless reload (page-flash) loop.
  e.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.map((k) => caches.delete(k)));
    await self.registration.unregister();
  })());
});

// Pass every request straight to the network — nothing is intercepted/cached.
self.addEventListener("fetch", () => {});

// Keep push/notification handlers so nothing else regresses.
self.addEventListener("push", (e) => {
  if (!e.data) return;
  const data = Promise.resolve().then(() => e.data.json()).catch(() => ({ body: e.data.text() }));
  e.waitUntil(
    data.then((d) => self.registration.showNotification(d.title || "Majic Movie Selector", {
      body: d.body || d.message || "",
      icon: "/static/logo.svg",
      badge: "/static/logo.svg",
      data: { url: d.url || "/" },
    }))
  );
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const target = e.notification.data?.url || "/";
  e.waitUntil(clients.openWindow(target));
});
