const CACHE='bi-erpflex-static-v1392';
const STATIC=[
  '/static/style.css?v=40',
  '/static/ui.js?v=37',
  '/static/icons/app-icon-192.png',
  '/static/icons/app-icon-512.png'
];
self.addEventListener('install',event=>{event.waitUntil(caches.open(CACHE).then(c=>c.addAll(STATIC)).then(()=>self.skipWaiting()));});
self.addEventListener('activate',event=>{event.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(k=>k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim()));});
self.addEventListener('fetch',event=>{
  const req=event.request;
  if(req.method!=='GET') return;
  const url=new URL(req.url);
  // Dados autenticados, HTML e API nunca são armazenados offline.
  if(url.origin!==self.location.origin || !url.pathname.startsWith('/static/')) return;
  event.respondWith(caches.match(req).then(cached=>cached||fetch(req).then(resp=>{const clone=resp.clone();caches.open(CACHE).then(c=>c.put(req,clone));return resp;})));
});
