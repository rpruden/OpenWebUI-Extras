/* Open WebUI web push service worker (installed by the owui_web_push filter).
 *
 * On iOS 18.4+ Safari shows the declarative payload (web_push: 8030) itself and
 * never wakes this worker. Everywhere else, and for older payloads, the worker
 * shows the notification. The badge count is the server's (unread conversations);
 * it arrives in every push and is refreshed while the app is on screen.
 */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    await self.clients.claim();
    try {
      await syncBadge(true);
    } catch (e) {}
  })());
});
report('install-or-activate', { script: self.location.href });

function report(kind, data) {
  try {
    fetch('/push-sw-report', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ kind, ua: (self.navigator && self.navigator.userAgent || '').slice(0, 90), href: self.location.href }, data || {})),
      keepalive: true,
    }).catch(function () {});
  } catch (e) {}
}

async function paintBadge(count) {
  try {
    if (count > 0) {
      if (self.navigator && self.navigator.setAppBadge) await self.navigator.setAppBadge(count);
    } else if (self.navigator && self.navigator.clearAppBadge) {
      await self.navigator.clearAppBadge();
    }
  } catch (e) {}
}

// --- badge: the count the server says needs attention --------------------------
// Open WebUI tracks read state per user (chat.last_read_at, channel_member.last_read_at),
// so the number is the server's and is the same on every device: reading a chat here
// clears it there. It rides in every push payload and is re-fetched while the app is
// on screen.
let lastBadgeSyncAt = 0;
let lastBadgeCount = null;

async function syncBadge(force) {
  // The page talks a lot; one fetch every few seconds is plenty.
  if (!force && Date.now() - lastBadgeSyncAt < 4000) return null;
  lastBadgeSyncAt = Date.now();
  try {
    const res = await fetch('/push-badge', { credentials: 'same-origin' });
    if (!res || !res.ok) return null;
    const data = await res.json();
    const count = Math.max(0, Number(data && data.count) || 0);
    if (String(count) !== String(lastBadgeCount)) {
      lastBadgeCount = count;
      report('badge', { count: count, forced: !!force });
    }
    await paintBadge(count);
    return count;
  } catch (e) {
    return null;
  }
}

// --- push ---------------------------------------------------------------------
self.addEventListener('push', (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (e) {
    payload = { title: 'Open WebUI', body: event.data ? event.data.text() : '' };
  }
  const note = (payload && payload.notification) || {};
  const title = note.title || payload.title || 'Open WebUI';
  const body = note.body || payload.body || '';
  let link = note.navigate || payload.url || '/';
  if (typeof link === 'string' && link.charAt(0) === '/') link = self.location.origin + link;
  const tag = note.tag || payload.tag || undefined;
  const urgent = !!(note.data && note.data.urgent) || !!payload.urgent;
  const rawBadge = payload.app_badge !== undefined && payload.app_badge !== null
    ? payload.app_badge
    : note.app_badge;
  const badge = rawBadge === undefined || rawBadge === null ? null : Number(rawBadge);

  event.waitUntil((async () => {
    report('push', { tag: tag || null, urgent: urgent, badge: badge, declarative: payload.web_push === 8030 });
    // iOS 18.4+ shows a declarative push itself and does not run this handler.
    // Reaching here means the notification is ours to show (desktop, older iOS).
    const options = {
      body: body,
      icon: '/static/favicon-96x96.png',
      badge: '/static/favicon-96x96.png',
      data: { url: link },
    };
    if (tag) {
      options.tag = tag;
      options.renotify = true;
    }
    if (urgent) {
      // Urgent: stays on screen until dismissed where the platform allows it.
      options.requireInteraction = true;
      options.vibrate = [300, 120, 300];
    }
    try {
      await self.registration.showNotification(title, options);
    } catch (e) {
      report('show-failed', { message: String((e && e.message) || e).slice(0, 200) });
    }
    if (badge !== null) await paintBadge(badge);
    await syncBadge();
  })());
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const raw = (event.notification.data && event.notification.data.url) || '/';
  const url = new URL(raw, self.location.origin).href;
  report('click', { raw, url });
  event.waitUntil(
    (async () => {
      try {
        await syncBadge(true);
      } catch (e) {}
      let controlled = [];
      try {
        controlled = await self.clients.matchAll({ type: 'window' });
      } catch (e) {}
      for (const client of controlled) {
        try {
          if ('focus' in client) await client.focus();
          if (url && url !== self.location.origin + '/') {
            if ('navigate' in client) {
              try {
                const win = await client.navigate(url);
                report('navigate', { ok: !!win, now: win ? win.url : null });
                if (win) return;
              } catch (e) {
                report('navigate-error', { message: String((e && e.message) || e).slice(0, 200) });
              }
            }
            try {
              client.postMessage({ type: 'owui-push-open', url });
              report('postMessage', { sent: true });
              return;
            } catch (e) {}
          }
          return;
        } catch (e) {}
      }
      try {
        if (self.clients.openWindow) {
          const win = await self.clients.openWindow(url);
          report('openWindow', { ok: !!win, now: win ? win.url : null });
        }
      } catch (e) {
        report('openWindow-error', { message: String((e && e.message) || e).slice(0, 200) });
      }
    })()
  );
});

let lastMsgKey = '';
let lastMsgAt = 0;

self.addEventListener('message', (event) => {
  const data = event.data || {};
  if (data.type !== 'owui-push-viewing') return;
  const url = data.url || (event.source && event.source.url) || '';
  const work = (async () => {
    await syncBadge();
    try {
      // Quiet unless the report would say something new (the page speaks often).
      if (url !== lastMsgKey || Date.now() - lastMsgAt > 300000) {
        lastMsgKey = url;
        lastMsgAt = Date.now();
        report('viewing', { url: url });
      }
    } catch (e) {}
  })();
  if (typeof event.waitUntil === 'function') event.waitUntil(work);
});
