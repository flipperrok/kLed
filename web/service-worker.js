/* kLed service worker: caches only the app shell; all /api/* requests always go to the network. */
'use strict';

const VERSION = new URL(self.location.href).searchParams.get('version') || 'dev';
const CACHE_PREFIX = 'kled-shell-';
const CACHE = CACHE_PREFIX + VERSION;
const SHELL = [
  '/',
  '/static/style.css?version=' + VERSION,
  '/static/i18n.js?version=' + VERSION,
  '/static/app.js?version=' + VERSION,
  '/manifest.webmanifest?version=' + VERSION,
  '/static/icons/icon-192.png?version=' + VERSION,
  '/static/icons/icon-512.png?version=' + VERSION,
  '/static/icons/icon-maskable-512.png?version=' + VERSION,
  '/static/icons/apple-touch-icon.png?version=' + VERSION,
  '/static/icons/favicon-32.png?version=' + VERSION,
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys
          .filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE)
          .map((key) => caches.delete(key))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // API and the service worker itself are never cached: live panel state must be fresh,
  // and the browser must always see the newest worker to detect updates.
  if (url.pathname.startsWith('/api/') || url.pathname === '/service-worker.js') return;

  // App pages: network first so a new deployment is picked up, cached shell as offline fallback.
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req)
        .then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(CACHE).then((cache) => cache.put('/', copy)).catch(() => {});
          }
          return resp;
        })
        .catch(() => caches.match('/'))
    );
    return;
  }

  // Versioned static assets (app.js?version=..., style.css?version=..., icons, manifest):
  // cache first, network fallback. The version query changes whenever any asset changes.
  if (
    url.pathname.startsWith('/static/') ||
    url.pathname === '/manifest.webmanifest' ||
    url.pathname === '/favicon.ico'
  ) {
    event.respondWith(
      caches.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return resp;
        });
      })
    );
  }
});
