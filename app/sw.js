self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));

async function displayOrder() {
  // Providers receive only a signed wake-up. Order details require this device's active login.
  let alert;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 3000);
  try {
    const sub = await self.registration.pushManager.getSubscription();
    if (sub) {
      const response = await fetch("/api/push/next", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: {"Content-Type": "application/json"}, body: JSON.stringify({endpoint: sub.endpoint}),
        signal: controller.signal
      });
      if (response.ok) alert = (await response.json()).alert;
    }
  } catch (_) {
    // The system must still display a notification if the order server cannot be reached.
  } finally {
    clearTimeout(timeout);
  }
  await self.registration.showNotification(alert?.title || "团播派工提醒", {
    body: alert?.body || "点开排班查看最新工单",
    icon: "/app-icon-192.png", tag: alert ? "dispatch-" + alert.id : "dispatch-update"
  });
}
self.addEventListener("push", event => event.waitUntil(displayOrder()));
self.addEventListener("notificationclick", event => {
  event.notification.close();
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({type: "window", includeUncontrolled: true});
    const app = windows.find(client => new URL(client.url).origin === self.location.origin);
    if (app) return app.focus();
    return self.clients.openWindow("/");
  })());
});

self.addEventListener("pushsubscriptionchange", event => {
  event.waitUntil((async () => {
    if (!event.oldSubscription || Notification.permission !== "granted") return;
    const sub = event.newSubscription || await self.registration.pushManager.subscribe(event.oldSubscription.options);
    const response = await fetch("/api/push/renew", {
      method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({previous: event.oldSubscription.endpoint, endpoint: sub.endpoint})
    });
    if (!response.ok) await sub.unsubscribe();
  })());
});
