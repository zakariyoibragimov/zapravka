const CACHE_NAME = 'azs-bonus-mobile-v47';
const API_CACHE_NAME = 'azs-bonus-mobile-api-v3';
const KEEP_CACHES = [CACHE_NAME, API_CACHE_NAME];
const APP_SHELL = [
  '/mobile',
  '/manifest.webmanifest',
  '/static/icons/ravil-icon.svg',
  '/static/icons/ravil-icon-192.png',
  '/static/icons/ravil-icon-512.png',
  '/static/splash.js?v=7',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL))
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(
      keys.filter((key) => !KEEP_CACHES.includes(key)).map((key) => caches.delete(key))
    ))
  );
  self.clients.claim();
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const target = (event.notification.data && event.notification.data.url) || '/mobile';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windows) => {
      const open = windows.find((client) => client.url.includes('/mobile'));
      return open ? open.focus() : self.clients.openWindow(target);
    })
  );
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') {
    return;
  }

  const url = new URL(request.url);
  const isNavigation = request.mode === 'navigate';
  const isStaticAsset = url.pathname.startsWith('/static/') || url.pathname === '/manifest.webmanifest';
  const isMobileApi = url.pathname.startsWith('/api/mobile/');
  const isLiveNewsApi = url.pathname === '/api/mobile/news';
  const hasAuthorization = !!request.headers.get('Authorization');

  if (isNavigation) {
    event.respondWith(
      fetch(request)
        .then((response) => {
          const clone = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put('/mobile', clone));
          return response;
        })
        .catch(() => caches.match('/mobile'))
    );
    return;
  }

  if (isStaticAsset) {
    event.respondWith(
      caches.match(request).then((cached) => {
        if (cached) {
          return cached;
        }
        return fetch(request).then((response) => {
          const clone = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
          return response;
        });
      })
    );
    return;
  }

  if (isMobileApi) {
    if (hasAuthorization && !isLiveNewsApi) {
      event.respondWith(
        fetch(request).catch(() => new Response(JSON.stringify({ detail: 'offline' }), {
          status: 503,
          headers: { 'Content-Type': 'application/json' },
        }))
      );
      return;
    }

    event.respondWith(
      caches.open(API_CACHE_NAME).then(async (cache) => {
        const cached = await cache.match(request);

        if (isLiveNewsApi) {
          try {
            const networkResponse = await fetch(request);
            if (networkResponse.ok) {
              cache.put(request, networkResponse.clone());
            }
            return networkResponse;
          } catch {
            if (cached) {
              return cached;
            }
            return new Response(JSON.stringify({ detail: 'offline' }), {
              status: 503,
              headers: { 'Content-Type': 'application/json' },
            });
          }
        }

        const networkResponsePromise = fetch(request)
          .then((response) => {
            if (response.ok) {
              cache.put(request, response.clone());
            }
            return response;
          })
          .catch(() => null);

        if (cached) {
          event.waitUntil(networkResponsePromise);
          return cached;
        }

        const networkResponse = await networkResponsePromise;
        if (networkResponse) {
          return networkResponse;
        }

        return new Response(JSON.stringify({ detail: 'offline' }), {
          status: 503,
          headers: { 'Content-Type': 'application/json' },
        });
      })
    );
  }
});