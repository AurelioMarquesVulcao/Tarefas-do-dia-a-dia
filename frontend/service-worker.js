const CACHE = 'rotina-shell-v4';
const SHELL = ['./', './index.html', './assets/main.css', './js/app.js', './js/pwa.js', './manifest.webmanifest', './assets/gatos-dia.png', './assets/gatos-noite.png', './assets/app-icon.svg', './assets/task-scenes/gatinhos.webp', './assets/task-scenes/banheiro.webp', './assets/task-scenes/cozinha.webp', './assets/task-scenes/sala.webp', './assets/task-scenes/lavanderia.webp', './assets/task-scenes/limpeza-geral.webp'];
self.addEventListener('install', event => event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting())));
self.addEventListener('activate', event => event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(key => key !== CACHE).map(key => caches.delete(key)))).then(() => self.clients.claim())));
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.pathname.includes('/api/')) return;
  event.respondWith(caches.match(event.request).then(cached => cached || fetch(event.request)));
});
