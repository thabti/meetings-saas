/* Meetings service worker: the dashboard opens without the server or the internet.
   - page shell (app, font, icons): served from cache at once, refreshed in the background
   - meeting details and transcripts: network first, the cached copy when offline
   - /api/data is cached by the page itself (IndexedDB), so it can show "saved at …" and re-sync gradually
   - writes (POST) are never cached; the page queues them while offline
   Entries are replaced in place (cache.put), never removed. Only works on a secure origin such as
   http://meeting.localhost:8765 or http://localhost:8765 (not http://meeting.local). */
const CACHE = 'meetings-v1';  // one cache, entries replaced in place
const SHELL = ['/', '/fonts/fonts.css', '/fonts/geist-latin.woff2', '/fonts/geist-latin-ext.woff2', '/manifest.webmanifest', '/favicon.svg', '/logo.svg'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => Promise.all(SHELL.map(u => fetch(u, {cache: 'no-cache'}).then(r => r.ok && c.put(u, r)).catch(() => {})))).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

const put = (req, res) => { if (res && res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(req, copy)); } return res; };
const timeout = (ms, p) => Promise.race([p, new Promise((_, no) => setTimeout(() => no(new Error('timeout')), ms))]);

self.addEventListener('fetch', e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== location.origin) return;
  const p = url.pathname;
  if (p.startsWith('/att')) return;  // attachments and their previews (often loaded in the side panel's iframe): never the app shell
  if ((req.mode === 'navigate' && req.destination === 'document') || p === '/') {  // the app: network first (fresh code); ?v= busts cache after upgrade
    const ms = url.searchParams.has('v') ? 8000 : 4000;
    const net = fetch(req, url.searchParams.has('v') ? {cache: 'reload'} : undefined).then(r => put('/', r));
    e.respondWith(timeout(ms, net).catch(() => caches.match('/').then(r => r || fetch(req))));
  } else if (p.startsWith('/fonts/') || p.startsWith('/icons/') || p === '/favicon.svg' || p === '/logo.svg' || p === '/manifest.webmanifest') {
    e.respondWith(caches.match(req).then(hit => { const net = fetch(req).then(r => put(req, r)).catch(() => hit); return hit || net; }));
  } else if (p === '/api/detail' || p === '/api/transcript') {
    e.respondWith(fetch(req).then(r => put(req, r)).catch(() => caches.match(req).then(r => r || new Response('{"error":"offline"}', {status: 503, headers: {'Content-Type': 'application/json'}}))));
  }
});
