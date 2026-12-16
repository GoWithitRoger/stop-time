// No fetch handler and no Cache API: authentication and ETA always hit the server.
importScripts('/reminders.js');
const reminderHelpers = globalThis.BusArrivalReminders;
const notificationKinds = new Set([
  'afternoon_school_departure',
  'morning_previous_stop_arrival',
  'morning_previous_stop_departure',
  'test',
]);
const notificationMessages = {
  afternoon_school_departure: 'The bus has left school.',
  morning_previous_stop_arrival: 'The bus has reached the stop before yours.',
  morning_previous_stop_departure: 'The bus has left the stop before yours.',
  test: 'Notifications are enabled on this device.',
};
function validNotification(data, now) {
  const reminder = reminderHelpers.kinds.includes(data?.kind);
  const keys = reminder
    ? ['id', 'kind', 'title', 'body', 'observedAt', 'expiresAt', 'eta']
    : ['id', 'kind', 'title', 'body', 'observedAt', 'expiresAt'];
  if (
    !data ||
    typeof data !== 'object' ||
    Array.isArray(data) ||
    Object.keys(data).length !== keys.length ||
    !keys.every((key) => Object.hasOwn(data, key))
  )
    return false;
  if (!/^(?:[a-f\d]{64}|test_[a-f\d-]{36})$/.test(data.id) || data.title !== 'Bus arrival') return false;
  if (reminder) {
    if (!reminderHelpers.validEta(data.eta, data.observedAt)) return false;
    // The forecast may expire before the publisher sends or this device receives
    // it. Accept only our two fixed renderings, then re-check expiry for display.
    if (
      data.body !== reminderHelpers.body(data.kind, data.eta, Date.parse(data.observedAt)) &&
      data.body !== reminderHelpers.body(data.kind, data.eta, Infinity)
    )
      return false;
  } else if (!notificationKinds.has(data.kind) || data.body !== notificationMessages[data.kind]) return false;
  const observed = Date.parse(data.observedAt),
    expires = Date.parse(data.expiresAt);
  if (reminder && data.eta.updatedAt !== null && Date.parse(data.eta.updatedAt) > now + 10000) return false;
  return (
    typeof data.observedAt === 'string' &&
    typeof data.expiresAt === 'string' &&
    Number.isFinite(observed) &&
    Number.isFinite(expires) &&
    observed <= now + 10000 &&
    expires > now &&
    expires > observed &&
    expires - observed <= (reminder ? 120000 : 300000)
  );
}
self.addEventListener('install', (event) => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
self.addEventListener('push', (event) => {
  event.waitUntil(
    (async () => {
      let data;
      try {
        data = event.data?.json();
      } catch {
        data = null;
      }
      const now = Date.now();
      const valid = validNotification(data, now);
      const expired =
        typeof data?.expiresAt === 'string' &&
        Number.isFinite(Date.parse(data.expiresAt)) &&
        Date.parse(data.expiresAt) <= now;
      // Safari requires a visible notification for every delivered push. A stable
      // event tag silently replaces duplicates; expired data never states old bus facts.
      await self.registration.showNotification('Bus arrival', {
        body: valid
          ? reminderHelpers.kinds.includes(data.kind)
            ? reminderHelpers.body(data.kind, data.eta, now)
            : notificationMessages[data.kind]
          : expired
            ? 'This bus alert has expired. Open Bus arrival for the latest update.'
            : 'Open Bus arrival for the latest update.',
        tag: valid ? data.id : expired ? 'bus-alert-expired' : 'bus-alert-update',
        renotify: false,
        icon: '/icons/icon-192.png',
        badge: '/icons/icon-192.png',
        data: { url: '/' },
      });
    })(),
  );
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil(
    (async () => {
      const root = new URL('/', self.location.origin).href;
      const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
      const sameOrigin = windows.find((client) => new URL(client.url).origin === self.location.origin);
      if (sameOrigin) {
        await sameOrigin.navigate(root);
        await sameOrigin.focus();
      } else await self.clients.openWindow(root);
    })(),
  );
});
