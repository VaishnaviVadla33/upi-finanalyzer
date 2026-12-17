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
    event.waitUntil(self.clients.openWindow(event.notification.data.url));
});
