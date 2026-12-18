/* Runs in the background, so notifications arrive when FinAnalyzer is closed. It stores nothing. */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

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
