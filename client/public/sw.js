const SHELL_CACHE = 'agent-tunnel-shell-v4';
const CORE_SHELL_URLS = ['/', '/manifest.webmanifest', '/runtime-config.json'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(SHELL_CACHE)
      .then((cache) => cache.addAll(CORE_SHELL_URLS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((k) => k.startsWith('agent-tunnel-shell-') && k !== SHELL_CACHE)
            .map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

function fetchWithTimeout(request, timeoutMs, init) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('network_timeout')), timeoutMs);
    fetch(request, init)
      .then((res) => {
        clearTimeout(timer);
        resolve(res);
      })
      .catch((err) => {
        clearTimeout(timer);
        reject(err);
      });
  });
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // Never cache dynamic APIs, MCP, live previews, media streams, ntfy, or Git-versioned Visualize assets
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname.startsWith('/mcp/') ||
    url.pathname.startsWith('/preview/') ||
    url.pathname.startsWith('/internal/') ||
    url.pathname.startsWith('/ntfy') ||
    url.pathname.includes('/media/') ||
    url.pathname.includes('/viz')
  ) {
    return;
  }

  // SPA navigations: fast network-first (2.2s timeout, bypassing HTTP cache), instant fallback to cached PWA shell while desktop sleeps
  if (request.mode === 'navigate') {
    event.respondWith(
      fetchWithTimeout(request, 2200, { cache: 'no-cache' })
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(SHELL_CACHE).then((cache) => cache.put('/', copy)).catch(() => {});
          }
          return res;
        })
        .catch(async () => {
          const cache = await caches.open(SHELL_CACHE);
          const cached = (await cache.match('/')) || (await cache.match('/index.html'));
          if (cached) return cached;
          return new Response('Desktop is sleeping. Retrying…', {
            status: 503,
            headers: { 'Content-Type': 'text/plain; charset=utf-8' },
          });
        })
    );
    return;
  }

  // Runtime config: fast network-first (1.5s timeout), fallback to cached copy while desktop sleeps
  if (url.pathname === '/runtime-config.json') {
    event.respondWith(
      fetchWithTimeout(request, 1500)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(SHELL_CACHE).then((cache) => cache.put('/runtime-config.json', copy)).catch(() => {});
          }
          return res;
        })
        .catch(async () => {
          const cache = await caches.open(SHELL_CACHE);
          const cached = await cache.match('/runtime-config.json');
          if (cached) return cached;
          return new Response('{}', {
            status: 200,
            headers: { 'Content-Type': 'application/json; charset=utf-8' },
          });
        })
    );
    return;
  }

  // Hashed Vite assets & manifest: cache-first with background refresh
  if (url.pathname.startsWith('/assets/') || url.pathname === '/manifest.webmanifest') {
    event.respondWith(
      caches.open(SHELL_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        const networkPromise = fetch(request)
          .then((res) => {
            if (res && res.ok) {
              cache.put(request, res.clone()).catch(() => {});
            }
            return res;
          })
          .catch(() => cached);
        return cached || networkPromise;
      })
    );
  }
});

self.addEventListener('push', (event) => {
  let data = { title: 'agent-tunnel', body: 'Agent update available', url: '/' };
  try {
    if (event.data) data = { ...data, ...event.data.json() };
  } catch {
    if (event.data) data.body = event.data.text();
  }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      tag: data.gateId || 'agent-tunnel-alert',
      data: { url: data.url || '/' },
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ('focus' in client) {
          client.navigate(targetUrl);
          return client.focus();
        }
      }
      return self.clients.openWindow(targetUrl);
    })
  );
});
