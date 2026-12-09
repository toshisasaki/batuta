const CACHE_NAME = "batuta-pwa-v3";
const SHELL_URLS = ["/", "/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_URLS))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") {
    return;
  }
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) {
    return;
  }
  if (
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/sse") ||
    url.pathname.startsWith("/mcp") ||
    url.pathname.startsWith("/webhooks/") ||
    url.pathname === "/healthz"
  ) {
    return;
  }
  if ((event.request.mode === "navigate" && url.pathname === "/") || url.pathname === "/") {
    event.respondWith(
      fetch(event.request)
        .then((resp) => {
          const ct = (resp && resp.headers && resp.headers.get("content-type")) || "";
          if (resp && resp.ok && ct.includes("text/html")) {
            const copy = resp.clone();
            event.waitUntil(
              caches.open(CACHE_NAME).then((cache) => cache.put("/", copy)).catch(() => {})
            );
          }
          return resp;
        })
        .catch(() => caches.match("/"))
    );
    return;
  }
  event.respondWith(
    caches.match(event.request).then((cached) => cached || fetch(event.request))
  );
});

self.addEventListener("push", (event) => {
  let data = { title: "Batuta HITL Alert", body: "Approval required", thread_id: "" };
  try {
    if (event.data) {
      data = Object.assign(data, event.data.json());
    }
  } catch (_) {}
  const targetUrl = data.thread_id ? `/?thread=${encodeURIComponent(data.thread_id)}` : "/";
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      data: { url: targetUrl },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ("focus" in client) {
          return client.navigate(targetUrl).then((navigated) => (navigated || client).focus());
        }
      }
      return self.clients.openWindow(targetUrl);
    })
  );
});
