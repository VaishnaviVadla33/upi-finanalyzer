/* Runs in the background: notifications, receipts shared from other apps, and a page for when there is no internet.
   Nothing is kept, except shared receipts for the moment until the Add receipt page takes them. */
const SHARED = 'shared-receipts';
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

self.addEventListener('fetch', event => {
    const { request } = event, url = new URL(request.url);
    if (request.method === 'POST' && url.origin === self.location.origin && url.pathname === '/upload/shared') event.respondWith(takeShared(request));
    else if (request.method === 'GET' && request.mode === 'navigate') event.respondWith(fetch(request).catch(offline));
});

/** PhonePe's Share button sent receipts here. They wait on this device only, and the page deletes them when it opens them. */
async function takeShared(request) {
    try {
        const files = (await request.formData()).getAll('receipts').filter(file => file.size && file.type.startsWith('image/'));
        await caches.delete(SHARED);
        if (!files.length) return Response.redirect('/upload#share-failed', 303);
        const cache = await caches.open(SHARED);
        await Promise.all(files.slice(0, 10).map((file, i) => cache.put(`/shared/${i}`,
            new Response(file, { headers: { 'Content-Type': file.type, 'X-Shared-At': String(Date.now()) } }))));
        return Response.redirect('/upload#shared', 303);
    } catch { return Response.redirect('/upload#share-failed', 303); }
}

const offline = () => new Response(`<!DOCTYPE html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>No internet - FinAnalyzer</title><body style="margin:0;min-height:100vh;display:grid;place-content:center;justify-items:center;gap:1rem;padding:1.5rem;box-sizing:border-box;text-align:center;font-family:system-ui,sans-serif;background:#1b2a6b;color:#fff">
<h1 style="margin:0;color:#f0c24b">No internet</h1><p style="margin:0;max-width:30ch;line-height:1.5">FinAnalyzer could not connect. Your entries are safe. Check your connection and try again.</p>
<button onclick="location.reload()" style="font:600 1rem system-ui;padding:.8rem 1.6rem;border:0;border-radius:.65rem;background:#f0c24b;color:#17214f">Try again</button></body></html>`,
    { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } });

self.addEventListener('push', event => {
    const alert = event.data?.json() || {};
    event.waitUntil(self.registration.showNotification(alert.title || 'FinAnalyzer', {
        body: alert.text || '', tag: alert.key, icon: '/static/favicon.ico', data: { url: alert.url || '/dashboard' },
    }));
});

self.addEventListener('notificationclick', event => {
    event.notification.close();
    const { url, payment } = event.notification.data;
    event.waitUntil(payment ? backToPayment(event.action || 'open', payment) : self.clients.openWindow(url));
});

/** "Did you pay?" was answered. The page saves it, because only the page knows the payment. */
async function backToPayment(answer, payment) {
    const pages = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const page = pages.find(client => new URL(client.url).pathname === '/pay');
    if (!page) return self.clients.openWindow(`/pay#${answer}-${payment}`);
    page.postMessage({ answer, payment });
    await page.focus().catch(() => self.clients.openWindow('/pay'));
}
