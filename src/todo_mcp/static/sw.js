// Service Worker: Push-Benachrichtigungen anzeigen, beim Antippen die App öffnen und Geteiltes annehmen.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch { data = { title: "Aufgaben", body: event.data?.text() }; }
  event.waitUntil(self.registration.showNotification(data.title || "Aufgaben", {
    body: data.body || "",
    tag: data.tag || undefined,
    renotify: Boolean(data.tag),
    icon: "/icons/icon-192.png",
    badge: "/icons/badge-96.png",
    data: { url: data.url || "/" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  let url = new URL(event.notification.data?.url || "/", self.location.origin).href;
  if (new URL(url).origin !== self.location.origin) url = self.location.origin + "/"; // nie auf fremde Seiten führen
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of windows) {
      if (new URL(client.url).origin === self.location.origin) {
        await client.focus();
        client.postMessage({ type: "open", url });
        return;
      }
    }
    await self.clients.openWindow(url);
  })());
});

// Teilen-Menü (Web Share Target): Text und Dateien zwischenspeichern und zur App weiterleiten. Hochladen
// übernimmt die Seite mit der normalen Anmeldung – so braucht das Teilen keine Ausnahme beim CSRF-Schutz.
// Das Teilen-Menü des Systems schickt die Anfrage ohne fremde Herkunft. Kommt sie von einer anderen Website
// (ein Formular, das sich selbst abschickt), wird sie markiert und die Seite fragt nach, bevor sie etwas ablegt.
async function stashShare(request) {
  const site = request.headers.get("Sec-Fetch-Site");
  const foreign = site === "cross-site" || site === "same-site";
  const form = await request.formData();
  const cache = await caches.open("share");
  const id = `/share-pending/${Date.now()}`;
  const files = foreign ? [] : form.getAll("files").filter((f) => f instanceof File && f.size).slice(0, 10);
  const meta = {
    foreign,
    title: form.get("title") || "", text: form.get("text") || "", url: form.get("url") || "",
    files: files.map((f, i) => ({ key: `${id}/${i}`, name: f.name, type: f.type })),
  };
  await Promise.all(files.map((f, i) => cache.put(meta.files[i].key, new Response(f))));
  await cache.put(`${id}/meta`, new Response(JSON.stringify(meta), { headers: { "Content-Type": "application/json" } }));
  return Response.redirect("/#drops", 303);
}

// Netzwerk zuerst; nur für die Startseite gibt es eine einfache Offline-Meldung.
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method === "POST" && url.origin === self.location.origin && url.pathname === "/share") {
    event.respondWith(stashShare(event.request));
    return;
  }
  if (event.request.mode !== "navigate") return;
  event.respondWith(fetch(event.request).catch(() => new Response(
    '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
    '<body style="font-family:system-ui;display:grid;place-items:center;height:100vh;margin:0;color:#444">' +
    '<p>Keine Verbindung. Bitte später erneut versuchen.</p></body>',
    { headers: { "Content-Type": "text/html; charset=utf-8" } })));
});
