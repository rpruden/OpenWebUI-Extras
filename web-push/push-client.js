/* Fresh-start tab reset (cold boot only).
   The app saves each chat's open panel tabs on the server and restores them
   whenever that chat is opened. Tabs left open when the app is swiped away come
   back in the background on the next launch, where a channel page mounts and
   marks its messages read. A resume from the background does not reload the
   page, so this only arms on a fresh document with an empty sessionStorage:
   before the app reads a saved view, its tab list is replaced with the default
   single chat tab, so nothing reopens unless it is opened on purpose. Tabs
   opened during the session still work and save as usual. */
(function () {
  'use strict';
  try {
    var BOOT_KEY = 'owui-tabs-cold-boot';
    var fresh = false;
    try {
      fresh = !sessionStorage.getItem(BOOT_KEY);
      if (fresh) sessionStorage.setItem(BOOT_KEY, String(Date.now()));
    } catch (e) {
      return; // storage blocked: leave the app alone
    }
    try {
      fetch('/push-sw-report', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: 'tabs-boot',
          path: location.pathname,
          fresh: fresh,
        }),
        keepalive: true,
      }).catch(function () {});
    } catch (e) {}
    if (!fresh) return;

    var VIEW_RE = /\/api\/v1\/(chats|folders)\/([^/?#]+)\/view(?:[?#]|$)/;
    var seen = Object.create(null);
    var origFetch = window.fetch;
    if (typeof origFetch !== 'function') return;

    function defaultPanels() {
      return {
        tabs: [{ id: 'main-chat', kind: 'chat', label: 'Home' }],
        activeId: 'main-chat',
        history: [],
        groups: [{ id: 'default', tabIds: ['main-chat'], activeId: 'main-chat' }],
        activeGroupId: 'default',
        layout: { type: 'group', groupId: 'default' },
      };
    }

    function hasExtraTabs(panels) {
      var tabs = (panels && panels.tabs) || [];
      if (tabs.length > 1) return true;
      var only = tabs[0];
      return !(only && only.kind === 'chat' && only.id === 'main-chat');
    }

    window.fetch = function (input, init) {
      var url = '';
      var method = 'GET';
      try {
        url = typeof input === 'string' ? input : (input && input.url) || '';
        method = String(
          (init && init.method) || (input && input.method) || 'GET'
        ).toUpperCase();
      } catch (e) {}
      var pending = origFetch.apply(this, arguments);
      var m = VIEW_RE.exec(url);
      if (!m || method !== 'GET') return pending;
      var key = m[1] + ':' + m[2];
      if (seen[key]) return pending;
      seen[key] = true;
      return pending.then(function (res) {
        if (!res || !res.ok) return res;
        return res
          .clone()
          .json()
          .then(function (data) {
            var state = data && data.state;
            if (!state || !hasExtraTabs(state.panels)) return res;
            state.panels = defaultPanels();
            var headers = new Headers(res.headers);
            headers.delete('content-length');
            headers.delete('content-encoding');
            try {
              fetch('/push-sw-report', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                  kind: 'tabs-reset',
                  path: location.pathname,
                  view: key,
                }),
                keepalive: true,
              }).catch(function () {});
            } catch (e) {}
            return new Response(JSON.stringify(data), {
              status: res.status,
              statusText: res.statusText,
              headers: headers,
            });
          })
          .catch(function () {
            return res;
          });
      });
    };
  } catch (e) {}
})();

/* Open WebUI web push opt-in client (installed by the owui_web_push filter). */
(function () {
  'use strict';

  // Diagnostics: says whether this script runs at all, and reports any early error.
  function bootReport(kind, data) {
    try {
      fetch('/push-sw-report', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ kind: kind, path: location.pathname }, data || {})),
        keepalive: true,
      }).catch(function () {});
    } catch (e) {}
  }
  var storedToken = 'unknown';
  try {
    storedToken = !!localStorage.getItem('token');
  } catch (e) {
    storedToken = 'blocked';
  }
  bootReport('boot', { ready: document.readyState, hasToken: storedToken });
  window.addEventListener('error', function (ev) {
    bootReport('client-error', {
      message: String((ev && ev.message) || '').slice(0, 200),
      line: (ev && ev.lineno) || 0,
      src: String((ev && ev.filename) || '').slice(-40),
    });
  });

  // install.py replaces this placeholder with your own VAPID public key.
  var VAPID_PUBLIC_KEY = '__VAPID_PUBLIC_KEY__';
  var SW_URL = '/push-sw.js';
  var SETTINGS_URL = '/api/v1/users/user/settings/update';
  var SETTINGS_GET_URL = '/api/v1/users/user/settings';
  var PRESENCE_INTERVAL_MS = 45000;
  var PILL_ID = 'owui-push-pill';
  var PILL_STYLE_ID = 'owui-push-pill-style';
  var PILL_TEXT_KEY = 'owui-push-pill-text';
  var PILL_DISMISSED_KEY = 'owui-push-dismissed';
  var PILL_EXPAND_MS = 12000;
  var PILL_STATUS_MS = 2600;
  var pillTimer = null;
  var typing = false;
  // install.py writes this from the [pill] block of config.toml; the values here
  // are the defaults and are used as-is if the file is copied by hand.
  var PILL_CFG = {"right_px":14,"bottom_px":90,"background":"rgba(0,30,85,0.78)","color":"#eaf3ff","border":"rgba(255,255,255,0.18)"};
  var PILL_CSS = [
    '#owui-push-pill{position:fixed;right:' + PILL_CFG.right_px + 'px;bottom:calc(' + PILL_CFG.bottom_px + 'px + env(safe-area-inset-bottom,0px));z-index:2147483000;font:600 13px/1.2 system-ui,-apple-system,sans-serif;transition:opacity 160ms ease}',
    '#owui-push-pill,#owui-push-pill *{box-sizing:border-box}',
    '#owui-push-pill.owui-pill--hidden{opacity:0;pointer-events:none}',
    '#owui-push-pill button{-webkit-appearance:none;appearance:none;font:inherit;cursor:pointer;-webkit-tap-highlight-color:transparent;touch-action:manipulation}',
    '#owui-push-pill-main{display:inline-flex;align-items:center;justify-content:center;gap:8px;height:44px;min-width:44px;padding:0 42px 0 16px;border-radius:999px;border:1px solid ' + PILL_CFG.border + ';background:' + PILL_CFG.background + ';color:' + PILL_CFG.color + ';box-shadow:0 6px 18px rgba(0,0,0,0.35);-webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px);white-space:nowrap;overflow:hidden;transition:padding 220ms ease,border-radius 220ms ease,gap 220ms ease}',
    '#owui-push-pill .owui-pill-bell{font-size:17px;line-height:1}',
    '#owui-push-pill .owui-pill-text{display:inline-block;max-width:220px;overflow:hidden;white-space:nowrap;opacity:1;transition:max-width 220ms ease,opacity 120ms ease}',
    '#owui-push-pill.owui-pill--icon #owui-push-pill-main{padding:0;gap:0;border-radius:50%}',
    '#owui-push-pill.owui-pill--icon .owui-pill-text{max-width:0;opacity:0}',
    '#owui-push-pill-x{position:absolute;top:50%;right:6px;transform:translateY(-50%);width:28px;height:28px;padding:0;border:0;border-radius:50%;background:rgba(255,255,255,0.14);color:' + PILL_CFG.color + ';font-size:16px;line-height:1;display:flex;align-items:center;justify-content:center}',
    '#owui-push-pill.owui-pill--icon #owui-push-pill-x{top:-5px;right:-5px;transform:none;width:22px;height:22px;font-size:13px;background:rgba(0,30,85,0.92);border:1px solid rgba(255,255,255,0.35)}',
  ].join('\n');

  function reportClient(kind, data) {
    try {
      fetch('/push-sw-report', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ kind: kind, path: location.pathname }, data || {})),
        keepalive: true,
      }).catch(function () {});
    } catch (e) {}
  }

  function token() {
    try {
      return localStorage.getItem('token');
    } catch (e) {
      return null;
    }
  }

  function deviceId() {
    var key = 'owui-push-device';
    try {
      var existing = localStorage.getItem(key);
      if (existing) return existing;
      var fresh =
        (window.crypto && crypto.randomUUID && crypto.randomUUID()) ||
        'dev-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
      localStorage.setItem(key, fresh);
      return fresh;
    } catch (e) {
      return 'dev-unknown';
    }
  }

  function authHeaders() {
    var headers = { 'Content-Type': 'application/json' };
    var t = token();
    if (t) headers.Authorization = 'Bearer ' + t;
    return headers;
  }

  function urlBase64ToUint8Array(base64String) {
    var padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    var base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    var raw = atob(base64);
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function supported() {
    return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  }

  // NOTE: navigator.serviceWorker.ready never resolves here: the worker is scoped to
  // /static/ while the page lives at /. Wait on the registration's own worker instead.
  function waitForActivation(reg) {
    return new Promise(function (resolve) {
      if (reg.active) return resolve();
      var worker = reg.installing || reg.waiting;
      if (!worker) return resolve();
      var settle = function () {
        if (worker.state === 'activated' || worker.state === 'redundant') resolve();
      };
      worker.addEventListener('statechange', settle);
      setTimeout(resolve, 8000);
    });
  }

  // The worker is served from the root so its scope covers the whole app: only a
  // controlling worker may navigate the window on a notification tap.
  async function getRegistration() {
    var reg = await navigator.serviceWorker.getRegistration('/');
    if (!reg || (reg.active && String(reg.active.scriptURL).indexOf('/push-sw.js') === -1)) {
      reg = await navigator.serviceWorker.register(SW_URL, { scope: '/' });
    }
    await waitForActivation(reg);
    var fresh = await navigator.serviceWorker.getRegistration('/');
    return fresh || reg;
  }

  // Once the root worker holds the subscription, drop the old /static/ one so it
  // cannot fire the same notification twice.
  async function retireOldWorker() {
    try {
      var regs = await navigator.serviceWorker.getRegistrations();
      for (var i = 0; i < regs.length; i++) {
        var r = regs[i];
        var scope = r.scope || '';
        if (scope.slice(-8) === '/static/' || scope.slice(0, -1).slice(-7) === '/static') {
          try {
            var sub = await r.pushManager.getSubscription();
            if (sub) await sub.unsubscribe();
          } catch (e) {}
          try {
            await r.unregister();
          } catch (e) {}
        }
      }
    } catch (e) {}
  }

  async function currentSubscriptions() {
    try {
      var res = await fetch(SETTINGS_GET_URL, { headers: { Authorization: 'Bearer ' + token() } });
      if (!res.ok) return [];
      var data = await res.json();
      var subs = (data && data.push_subscriptions) || [];
      if (subs && !Array.isArray(subs)) subs = [subs];
      return Array.isArray(subs) ? subs : [];
    } catch (e) {
      return [];
    }
  }

  async function saveSubscription(sub) {
    var t = token();
    if (!t) return false;
    var json = sub.toJSON ? sub.toJSON() : sub;
    var entry = {
      endpoint: json.endpoint,
      keys: json.keys,
      device_id: deviceId(),
      platform: /iPad|iPhone|iPod/.test(navigator.userAgent) ? 'ios' : 'desktop',
      ua: navigator.userAgent.slice(0, 160),
      ts: Date.now(),
    };
    // The settings endpoint replaces the whole array, so keep other devices' entries:
    // an older save of *this* device (same device_id, previous endpoint) is dropped.
    var existing = await currentSubscriptions();
    var merged = existing.filter(function (item) {
      return item && item.endpoint && item.endpoint !== entry.endpoint && item.device_id !== entry.device_id;
    });
    merged.push(entry);
    if (merged.length > 8) merged = merged.slice(merged.length - 8);
    var res = await fetch(SETTINGS_URL, {
      method: 'POST',
      headers: authHeaders(),
      body: JSON.stringify({ push_subscriptions: merged }),
    });
    return res.ok;
  }

  function postPresence(ts) {
    try {
      if (!token() || Notification.permission !== 'granted') return;
      fetch(SETTINGS_URL, {
        method: 'POST',
        headers: authHeaders(),
        keepalive: true,
        body: JSON.stringify({ push_presence: { device_id: deviceId(), ts: ts } }),
      }).catch(function () {});
    } catch (e) {}
  }

  function sendPresence() {
    if (document.visibilityState !== 'visible') return;
    postPresence(Date.now());
  }

  // Tell the server this device is no longer on screen, so pushes resume at once
  // instead of waiting out the 120s grace window on the last heartbeat.
  function clearPresence() {
    if (document.visibilityState === 'visible') return;
    postPresence(0);
  }

  var retryTimer = null;

  // Tell the worker which conversation is on screen. Its badge entry for that
  // chat or channel is dropped; entries for other conversations stay.
  var lastReport = 0;
  function reportViewing() {
    if (document.visibilityState !== 'visible') return;
    var url = location.pathname + location.search;
    if (Date.now() - lastReport > 30000) {
      lastReport = Date.now();
      reportClient('viewing', { url: url });
    }
    navigator.serviceWorker
      .getRegistration('/')
      .then(function (reg) {
        if (reg && reg.active) reg.active.postMessage({ type: 'owui-push-viewing', url: url });
      })
      .catch(function () {});
  }

  // The app is a single page: navigation does not reload us, so watch the url.
  var lastViewed = '';
  function watchRoute() {
    var now = location.pathname + location.search;
    if (now === lastViewed) return;
    lastViewed = now;
    reportViewing();
  }

  function pillEl() {
    return document.getElementById(PILL_ID);
  }

  function pillPart(suffix) {
    return document.getElementById(PILL_ID + '-' + suffix);
  }

  function sessionGet(key) {
    try {
      return sessionStorage.getItem(key);
    } catch (e) {
      return null;
    }
  }

  function sessionSet(key, value) {
    try {
      sessionStorage.setItem(key, value);
    } catch (e) {}
  }

  function clearPillTimer() {
    if (pillTimer) {
      clearTimeout(pillTimer);
      pillTimer = null;
    }
  }

  function removePill() {
    clearPillTimer();
    var el = pillEl();
    if (el) el.remove();
  }

  function ensurePillStyles() {
    if (document.getElementById(PILL_STYLE_ID)) return;
    var style = document.createElement('style');
    style.id = PILL_STYLE_ID;
    style.textContent = PILL_CSS;
    (document.head || document.documentElement).appendChild(style);
  }

  function pillSetLabel(text) {
    var label = pillPart('text');
    if (label) label.textContent = text;
  }

  // Collapsed: a 44px bell circle with the X on its corner.
  function pillCollapse() {
    var root = pillEl();
    if (!root) return;
    root.classList.add('owui-pill--icon');
    var main = pillPart('main');
    if (main) main.setAttribute('aria-label', 'Enable notifications');
    var label = pillPart('text');
    if (label) label.setAttribute('aria-hidden', 'true');
    sessionSet(PILL_TEXT_KEY, '1');
  }

  // Expanded: bell + label, with the X inside the right end.
  function pillExpand() {
    var root = pillEl();
    if (!root) return;
    root.classList.remove('owui-pill--icon');
    var main = pillPart('main');
    if (main) main.removeAttribute('aria-label');
    var label = pillPart('text');
    if (label) label.removeAttribute('aria-hidden');
  }

  function dismissPill() {
    sessionSet(PILL_DISMISSED_KEY, '1');
    reportClient('pill-dismissed', {});
    removePill();
  }

  function buildPill() {
    if (pillEl() || !document.body) return null;
    var root = document.createElement('div');
    root.id = PILL_ID;

    var main = document.createElement('button');
    main.id = PILL_ID + '-main';
    main.type = 'button';
    main.addEventListener('click', enable);

    var bell = document.createElement('span');
    bell.className = 'owui-pill-bell';
    bell.setAttribute('aria-hidden', 'true');
    bell.textContent = '🔔';

    var label = document.createElement('span');
    label.id = PILL_ID + '-text';
    label.className = 'owui-pill-text';
    label.textContent = 'Enable notifications';

    main.appendChild(bell);
    main.appendChild(label);

    var x = document.createElement('button');
    x.id = PILL_ID + '-x';
    x.type = 'button';
    x.setAttribute('aria-label', 'Dismiss notifications prompt');
    x.textContent = '×';
    x.addEventListener('click', dismissPill);

    root.appendChild(main);
    root.appendChild(x);
    document.body.appendChild(root);
    return root;
  }

  function setPill(text, done) {
    var root = pillEl();
    if (!root) return;
    clearPillTimer();
    root.classList.remove('owui-pill--hidden');
    pillExpand();
    pillSetLabel(text);
    if (done) {
      pillTimer = setTimeout(function () {
        pillTimer = null;
        removePill();
      }, PILL_STATUS_MS);
    }
  }

  // Full "Enable notifications" pill shows for PILL_EXPAND_MS once per session,
  // then collapses to the 44px bell circle. The X dismisses it for the session
  // (sessionStorage owui-push-dismissed), so it is gone until the app is relaunched.
  function showPill(label) {
    if (pillEl() || !document.body || sessionGet(PILL_DISMISSED_KEY)) return;
    ensurePillStyles();
    var root = buildPill();
    if (!root) return;
    if (label) pillSetLabel(label);
    if (sessionGet(PILL_TEXT_KEY)) {
      pillCollapse();
    } else {
      pillExpand();
      clearPillTimer();
      pillTimer = setTimeout(function () {
        pillTimer = null;
        pillCollapse();
      }, PILL_EXPAND_MS);
    }
    if (typing) root.classList.add('owui-pill--hidden');
  }

  function isEditable(node) {
    if (!node || node.nodeType !== 1) return false;
    var tag = node.tagName;
    if (tag === 'TEXTAREA' || tag === 'INPUT') return true;
    return !!node.isContentEditable;
  }

  // Fade the pill away while a text field has focus (the iOS keyboard is up).
  function setTyping(on) {
    typing = !!on;
    var root = pillEl();
    if (!root) return;
    if (typing) root.classList.add('owui-pill--hidden');
    else root.classList.remove('owui-pill--hidden');
  }

  function trackTyping() {
    document.addEventListener(
      'focusin',
      function (ev) {
        if (isEditable(ev.target)) setTyping(true);
      },
      true
    );
    document.addEventListener(
      'focusout',
      function (ev) {
        if (!isEditable(ev.target)) return;
        setTimeout(function () {
          setTyping(isEditable(document.activeElement));
        }, 60);
      },
      true
    );
  }

  async function enable() {
    try {
      if (!supported()) {
        setPill('Install the app to the Home Screen first', true);
        return;
      }
      // iOS requires the permission prompt to start inside the tap gesture.
      var permPromise = Notification.requestPermission();
      setPill('\u23f3  Enabling\u2026');
      var reg = await getRegistration();
      var permission = await permPromise;
      if (permission !== 'granted') {
        setPill('Notifications blocked in iOS Settings', true);
        return;
      }
      var existing = await reg.pushManager.getSubscription();
      var sub =
        existing ||
        (await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(VAPID_PUBLIC_KEY),
        }));
      var ok = await saveSubscription(sub);
      if (!ok) {
        setPill('Could not save subscription', true);
        return;
      }
      await retireOldWorker();
      setPill('\u2713  Notifications on', true);
      reportViewing();
    } catch (e) {
      var detail = (e && e.name + ': ' + e.message) || 'unknown';
      setPill('\u26a0 ' + String(detail).slice(0, 60), true);
    }
  }

  async function refresh() {
    if (!supported()) return;
    if (Notification.permission !== 'granted') {
      showPill('Enable notifications');
      return;
    }
    try {
      var reg = await getRegistration();
      var sub = await reg.pushManager.getSubscription();
      if (!sub) {
        sub = await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(VAPID_PUBLIC_KEY),
        });
      }
      await saveSubscription(sub);
      await retireOldWorker();
      reportViewing();
      sendPresence();
    } catch (e) {
      // Permission is granted but we could not subscribe/save: offer a retry.
      // Registration can fail transiently (e.g. /push-sw.js 404 right after an
      // update), so keep trying instead of giving up on the subscription.
      showPill('Retry notifications');
      if (retryTimer) clearTimeout(retryTimer);
      retryTimer = setTimeout(function () {
        retryTimer = null;
        refresh();
      }, 20000);
    }
  }

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.addEventListener('message', function (event) {
      var data = event.data || {};
      if (data.type === 'owui-push-open' && data.url) {
        try {
          if (location.pathname !== data.url) location.assign(data.url);
        } catch (e) {}
      }
    });
  }

  var started = false;
  function start() {
    // Auth is the session cookie, not a localStorage token (0.14 keeps it in memory).
    if (started) return;
    started = true;
    refresh();
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') {
        reportViewing();
        if (Notification.permission !== 'granted') showPill('Enable notifications');
        sendPresence();
      } else {
        clearPresence();
      }
    });
    window.addEventListener('pagehide', clearPresence);
    // The app is a single page, so navigation does not reload us: keep telling the
    // worker what is on screen (it also covers a push that lands on the open chat).
    setInterval(reportViewing, 1500);
    window.addEventListener('popstate', watchRoute);
    // Heartbeat so the server knows *this* device is on screen right now.
    setInterval(sendPresence, PRESENCE_INTERVAL_MS);
    trackTyping();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
  // The SPA boot happens after this script; poll briefly until the session token exists.
  var tries = 0;
  var timer = setInterval(function () {
    tries += 1;
    if (started || tries > 60) {
      clearInterval(timer);
      return;
    }
    start();
  }, 1000);
})();
