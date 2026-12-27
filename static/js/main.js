/* Shared helpers. Use html`...` for markup: it escapes every value you put in. */

class Markup {
    constructor(text) { this.text = text; }
}
const toMarkup = value => {
    if (value instanceof Markup) return value.text;
    if (Array.isArray(value)) return value.map(toMarkup).join('');
    if (value === false) return '';
    return String(value ?? '').replace(/[&<>"'`]/g, c => `&#${c.charCodeAt(0)};`);
};
const html = (parts, ...values) => new Markup(parts.reduce((all, part, i) => all + toMarkup(values[i - 1]) + part));
const icon = name => new Markup(`<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`);

const byId = id => document.getElementById(id);
const fill = (target, markup) => { (typeof target === 'string' ? byId(target) : target).innerHTML = toMarkup(markup); };

// ── Numbers and dates ───────────────────────────────────────────────────────
const money = value => {
    const amount = Math.abs(Number(value) || 0);
    const digits = Number.isInteger(amount) ? 0 : 2;
    return (value < 0 ? '−₹' : '₹') + amount.toLocaleString('en-IN', { minimumFractionDigits: digits, maximumFractionDigits: 2 });
};
const monthName = (key, long = false) => new Date(`${key}-01T00:00`).toLocaleDateString('en-IN', long ? { month: 'long', year: 'numeric' } : { month: 'short' });
const dayName = date => date ? new Date(`${date}T00:00`).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' }) : 'No date';
const clock = time => {
    const [h, m] = (time || '').split(':');
    return m === undefined ? '' : `${h % 12 || 12}:${m} ${h >= 12 ? 'pm' : 'am'}`;
};
// ── Real balance (Home, and Scan and pay) ───────────────────────────────────
function askBalance(real, saved = () => location.reload()) {
    const dialog = openDialog('Your real balance', html`<form class="form" id="balanceForm">
        <p>Payments you never added make the total here wrong. Check your balance in PhonePe or your bank app and type it here.
            From now on, payments you add count from this amount.</p>
        <div class="field"><label for="realAmount">Money in your account now (₹)</label>
            <input id="realAmount" type="number" min="0" step="0.01" inputmode="decimal" required value="${real ? Math.max(0, real.now) : ''}"></div>
        <p class="soft small">Your entries stay as they are, so your spending charts do not change.</p>
        <div class="dialog-foot">${real ? html`<button class="btn" type="button" id="forget">Stop using it</button>` : ''}
            <button class="btn main" type="submit">Save balance</button></div></form>`);
    const save = async (button, amount) => {
        if ((await send(button, '/api/user-settings/real-balance', 'PUT', { amount })).success) { dialog.close(); saved(); }
    };
    dialog.querySelector('#balanceForm').onsubmit = event => { event.preventDefault(); save(event.submitter, byId('realAmount').value); };
    if (real) dialog.querySelector('#forget').onclick = event => save(event.target, '');
    byId('realAmount').focus();
}

// ── Time boxes ──────────────────────────────────────────────────────────────
// The browser's own time box follows the computer's clock setting, so some people saw 16:40. This one is always
// 12-hour with am or pm. The 24-hour value the server needs is kept in a hidden input with the field's name.
function timeInput(id, name, value, attributes = '') {
    const [h, m] = (value || '').split(':').map(Number), known = Number.isFinite(m);
    return html`<div class="time-pick"><input id="${id}" data-time-text inputmode="numeric" maxlength="5" placeholder="6:30" autocomplete="off"
            pattern="(0?[1-9]|1[0-2]):?[0-5][0-9]|([01]?[0-9]|2[0-3]):[0-5][0-9]" title="For example 6:30" value="${known ? clock(value).split(' ')[0] : ''}">
        <select data-time-half aria-label="am or pm">${option('am', 'am', known && h >= 12 ? '' : 'am')}${option('pm', 'pm', known && h >= 12 ? 'pm' : '')}</select>
        <input type="hidden" name="${name}" value="${known ? value : ''}" ${attributes}></div>`;
}
// Runs first (capture), so page code only sees the finished 24-hour value
['input', 'change'].forEach(type => document.addEventListener(type, event => {
    const box = event.target.closest?.('.time-pick');
    if (!box || event.target.type === 'hidden') return;
    event.stopPropagation();
    const text = box.querySelector('[data-time-text]'), half = box.querySelector('[data-time-half]'), hidden = box.querySelector('[type=hidden]');
    const match = /^(\d{1,2}):?(\d{2})$/.exec(text.value.trim());
    let hour = match ? Number(match[1]) : NaN;
    if (hour > 12 && hour < 24 && type === 'change') {  // someone typed 16:40 anyway
        half.value = 'pm';
        text.value = `${hour - 12}:${match[2]}`;
        hour -= 12;
    }
    const valid = match && hour >= 1 && hour <= 12 && Number(match[2]) < 60;
    hidden.value = valid ? `${String(hour % 12 + (half.value === 'pm' ? 12 : 0)).padStart(2, '0')}:${match[2]}` : '';
    if (valid && type === 'change' && !text.value.includes(':')) text.value = `${hour}:${match[2]}`;
    text.toggleAttribute('aria-invalid', Boolean(text.value) && !valid && type === 'change');
    // Pages listen for either, and am/pm changes only fire "change", so send both
    hidden.dispatchEvent(new Event('input', { bubbles: true }));
    if (type === 'change') hidden.dispatchEvent(new Event('change', { bubbles: true }));
}, true));

const isoDay = date => [date.getFullYear(), date.getMonth() + 1, date.getDate()].map(n => String(n).padStart(2, '0')).join('-');
const plural = (count, word, many = `${word}s`) => `${count.toLocaleString('en-IN')} ${count === 1 ? word : many}`;
const categoryLabel = name => ({ Food: 'Food and groceries', Utilities: 'Bills and recharges' }[name] || name);
// The same rule as payee_key in features/entries.py
const payeeKey = name => name.toLowerCase().replace(/[\p{Z}\p{P}\p{S}\p{C}]/gu, '');
const isOut = entry => entry.payment_type === 'debit';
const sum = (rows, pick = row => row.amount) => rows.reduce((total, row) => total + pick(row), 0);
const option = (value, label, selected) => html`<option value="${value}" ${value === selected ? new Markup('selected') : ''}>${label}</option>`;
const categoryOptions = selected => CATEGORIES.map(name => option(name, categoryLabel(name), selected));

function totalBy(rows, key) {
    const totals = new Map();
    rows.forEach(row => totals.set(key(row), (totals.get(key(row)) || 0) + row.amount));
    return [...totals].sort((a, b) => b[1] - a[1]);
}

// ── Talking to the server ───────────────────────────────────────────────────
async function api(url, method = 'GET', body) {
    try {
        const isForm = body instanceof FormData;
        const response = await fetch(url, {
            method,
            headers: body && !isForm ? { 'Content-Type': 'application/json' } : {},
            body: isForm ? body : body && JSON.stringify(body),
        });
        if (response.redirected && response.url.includes('/auth')) {
            location.href = '/auth';
            return { success: false, message: 'Please sign in again.' };
        }
        if (response.status === 413) return { success: false, message: 'That image is too large. Please use one under 12 MB.' };
        const result = await response.json();
        if (result.alerts?.length) {
            result.alerts.forEach(alert => toast(`${alert.title}. ${alert.text}`, true));
            countAlerts();
        }
        return result;
    } catch {
        return { success: false, message: 'Could not reach the server. Check your connection and try again.' };
    }
}

// Makes a change, shows the result and stops the button being pressed twice
async function send(button, url, method, body) {
    if (button) button.disabled = true;
    const result = await api(url, method, body);
    if (button) button.disabled = false;
    toast(result.message || (result.success ? 'Saved.' : 'Something went wrong.'), !result.success);
    return result;
}

function toast(message, bad = false) {
    const item = document.createElement('div');
    item.className = bad ? 'toast bad' : 'toast';
    item.textContent = message;
    byId('toasts').append(item);
    setTimeout(() => item.remove(), Math.max(bad ? 7000 : 4000, message.length * 70));  // time to read long ones
}

// ── Dialogs ─────────────────────────────────────────────────────────────────
function openDialog(title, content, wide = false) {
    // A browser may remove a closed one late, and two with the same fields would mix up
    document.querySelectorAll('dialog:not([open])').forEach(old => old.remove());
    const dialog = document.createElement('dialog');
    if (wide) dialog.className = 'wide';
    dialog.setAttribute('aria-label', title);
    fill(dialog, html`<div class="dialog-head"><h2>${title}</h2>
        <button class="icon-btn" type="button" data-close aria-label="Close">${icon('close')}</button></div>${content}`);
    dialog.addEventListener('click', event => {
        // Links inside can point at this same page, so close for those too
        if (event.target === dialog || event.target.closest('[data-close], a')) dialog.close();
    });
    dialog.addEventListener('close', () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
    return dialog;
}

const ask = (title, message, action) => new Promise(resolve => {
    const dialog = openDialog(title, html`<p>${message}</p><div class="dialog-foot">
        <button class="btn" type="button" data-close>Cancel</button>
        <button class="btn danger" type="button" data-yes>${action}</button></div>`);
    dialog.querySelector('[data-yes]').onclick = () => { resolve(true); dialog.close(); };
    dialog.addEventListener('close', () => resolve(false));
});

// ── Entry lines ──────────────────────────────────────────────────────────
const ledgerHead = (extra = '') => html`<thead><tr><th>Date</th><th>Name</th><th class="amount">Money out</th><th class="amount">Money in</th>${extra}</tr></thead>`;
// The empty cells must stay truly empty: phones hide them with td:empty
const ledgerRow = (t, extra = '', i = 0) => html`<tr style="--i:${i}">
    <td class="when">${dayName(t.date)} <small>${clock(t.time)}</small></td>
    <td class="what"><b>${t.name}</b><small>${t.who ? `${t.who}, ` : ''}${categoryLabel(t.payee_type)}</small></td>
    <td class="amount out">${isOut(t) ? money(t.amount) : ''}</td><td class="amount in">${isOut(t) ? '' : money(t.amount)}</td>${extra}</tr>`;
const balanceCell = t => html`<td class="amount running">${t.balance === null ? '' : money(t.balance)}</td>`;

// ── Charts ──────────────────────────────────────────────────────────────────
function niceAxis(value) {
    if (value <= 0) return { top: 4, ticks: 4 };
    const rough = value / 4, size = 10 ** Math.floor(Math.log10(rough));
    const step = [1, 2, 2.5, 5, 10].find(n => n * size >= rough) * size;
    const ticks = Math.ceil(value / step);
    return { top: ticks * step, ticks };
}
const axisMoney = (value, top) => !value ? '₹0' : top >= 1e5 ? `₹${+(value / 1e5).toFixed(2)}L` : top >= 1e4 ? `₹${+(value / 1e3).toFixed(1)}K` : money(value);

const dataTable = (headings, rows) => html`<details class="chart-data"><summary>Show as a table</summary><table>
    <thead><tr>${headings.map(h => html`<th>${h}</th>`)}</tr></thead>
    <tbody>${rows.map(row => html`<tr>${row.map(cell => html`<td>${cell}</td>`)}</tr>`)}</tbody></table></details>`;

// rows: [{month: '2026-01', in, out}]
function monthChart(target, rows) {
    const { top, ticks } = niceAxis(Math.max(...rows.flatMap(r => [r.in, r.out])));
    const every = Math.ceil(rows.length / 8);
    const levels = Array.from({ length: ticks + 1 }, (_, i) => axisMoney(top / ticks * i, top));
    fill(target, html`<div class="legend"><span><i style="--c:var(--in)"></i>Money in</span><span><i style="--c:var(--out)"></i>Money out</span></div>
        <div class="columns" style="--ticks:${ticks}"><div class="axis num">${levels.map(level => html`<span>${level}</span>`)}</div>
        <div class="plot">${rows.map(r => html`<div class="group" tabindex="0" role="img" aria-label="${monthName(r.month, true)}: ${money(r.in)} in, ${money(r.out)} out" data-tip="${monthName(r.month, true)}\nIn ${money(r.in)}\nOut ${money(r.out)}">
            <i style="--c:var(--in);height:${r.in / top * 100}%"></i><i style="--c:var(--out);height:${r.out / top * 100}%"></i></div>`)}</div>
        <div class="names">${rows.map((r, i) => html`<span>${i % every ? '' : monthName(r.month)}</span>`)}</div></div>
        ${dataTable(['Month', 'Money in', 'Money out'], rows.map(r => [monthName(r.month, true), money(r.in), money(r.out)]))}`);
}

// rows: [[label, value]]
function barList(target, rows, total = sum(rows, r => r[1]), keepOrder = false) {
    if (!keepOrder) rows = [...rows].sort((a, b) => b[1] - a[1]);
    const top = Math.max(...rows.map(r => r[1]));
    fill(target, rows.length ? html`<ul class="bars" style="--bar:var(--out)">${rows.map(([label, value]) => html`<li data-tip="${label}\n${money(value)}\n${Math.round(value / total * 100)}% of spending">
        <span class="name">${label}</span><b class="num">${money(value)}</b><span class="track"><i style="width:${value / top * 100}%"></i></span></li>`)}</ul>`
        : html`<p class="soft">Nothing spent in this period.</p>`);
}

(() => {
    let tip;
    const hide = () => { tip?.remove(); tip = null; };
    const show = (mark, x, y) => {
        hide();
        tip = document.createElement('div');
        tip.className = 'tip';
        tip.textContent = mark.dataset.tip;
        document.body.append(tip);
        const box = tip.getBoundingClientRect();
        tip.style.left = `${Math.max(8, Math.min(x + 12, innerWidth - box.width - 8))}px`;
        tip.style.top = `${Math.max(8, y - box.height - 12)}px`;
    };
    document.addEventListener('pointermove', event => {
        const mark = event.target.closest?.('[data-tip]');
        if (mark) show(mark, event.clientX, event.clientY); else hide();
    });
    document.addEventListener('focusin', event => {
        const mark = event.target.closest('[data-tip]');
        if (!mark?.matches(':focus-visible')) return;
        const box = mark.getBoundingClientRect();
        show(mark, box.left, box.top + 20);
    });
    document.addEventListener('focusout', hide);
    document.addEventListener('scroll', hide, true);
})();

// ── CSV ─────────────────────────────────────────────────────────────────────
function downloadCsv(filename, headings, rows) {
    const cell = value => {
        let text = String(value ?? '');
        // Stop spreadsheets running a name such as "=1+1" as a formula
        if (typeof value === 'string' && /^[=+\-@\t\r]/.test(text)) text = `'${text}`;
        return `"${text.replace(/"/g, '""')}"`;
    };
    const text = [headings, ...rows].map(row => row.map(cell).join(',')).join('\r\n');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob(['﻿' + text], { type: 'text/csv' }));
    link.download = filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
function downloadEntries(filename, entries) {
    if (!entries.length) return toast('There are no entries to download.', true);
    const shared = entries.some(t => t.who);
    downloadCsv(filename, ['Date', 'Time', 'Name', 'Category', 'Money out', 'Money in', ...(shared ? ['Added by'] : [])],
        entries.map(t => [t.date, t.time, t.name, t.payee_type, isOut(t) ? t.amount : '', isOut(t) ? '' : t.amount, ...(shared ? [t.who] : [])]));
}

// ── Appearance, guide and password eye ──────────────────────────────────────
function setTheme(choice) {
    localStorage.setItem('theme', choice);
    applyTheme();
    document.querySelectorAll('[name=theme]').forEach(input => { input.checked = input.value === choice; });  // the choice in Settings
}
document.addEventListener('click', event => {
    if (event.target.closest('[data-theme-switch]')) setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
    if (event.target.closest('[data-guide]')) openDialog('What you can do here', new Markup(byId('guideContent').innerHTML), true);
    const eye = event.target.closest('[data-eye]');
    if (eye) {
        const input = eye.parentElement.querySelector('input');
        const show = input.type === 'password';
        input.type = show ? 'text' : 'password';
        eye.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
        fill(eye, icon(show ? 'eye-off' : 'eye'));
    }
});

// ── Notifications ───────────────────────────────────────────────────────────
function showUnread(count) {
    document.querySelectorAll('.count').forEach(badge => {
        badge.hidden = !count;
        badge.textContent = count;
        badge.setAttribute('aria-label', `${count} new`);
    });
}
async function countAlerts() {
    const result = await api('/api/notifications');
    if (result.success) showUnread(result.unread);
}
async function openAlerts() {
    const result = await api('/api/notifications');
    if (!result.success) return toast(result.message, true);
    openDialog('Notifications', html`${result.items.length ? html`<ul class="note-list">${result.items.map(item => html`<li>
            <b class="${item.read ? '' : 'out'}">${item.title}</b><br>${item.text}<br>
            <small class="soft">${dayName(item.at.slice(0, 10))}, ${clock(item.at.slice(11, 16))}${item.read ? '' : ' · New'}</small></li>`)}</ul>`
        : html`<p>Nothing yet. You will see a message here when you get close to a limit or spend more than you planned.</p>`}
        <div class="dialog-foot"><a class="btn" href="/settings#notifications">Notification settings</a></div>`);
    if (result.unread && (await api('/api/notifications/read', 'POST')).success) showUnread(0);
}

// ── Installing it like an app ───────────────────────────────────────────────
const isInstalled = matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
const isApple = /iPhone|iPad|iPod/i.test(navigator.userAgent);
let installer = null;  // Chrome and Edge hand this over when they are ready to install
function showInstall() {
    const can = !isInstalled && Boolean(installer || isApple);
    document.querySelectorAll('[data-install]').forEach(item => { item.hidden = !can; });
    if (byId('installCard')) byId('installCard').hidden = !can || localStorage.getItem('installCard') === 'no';
}
addEventListener('beforeinstallprompt', event => { event.preventDefault(); installer = event; showInstall(); });
addEventListener('appinstalled', () => { installer = null; showInstall(); toast('Installed. Open FinAnalyzer from your home screen.'); });
document.addEventListener('click', async event => {
    if (event.target.closest('[data-no-install]')) { localStorage.setItem('installCard', 'no'); return showInstall(); }
    if (!event.target.closest('[data-install]')) return;
    event.preventDefault();
    if (!installer) return openDialog('Install on iPhone', html`<ol class="steps"><li>In Safari, press the Share button at the bottom.</li><li>Choose Add to Home Screen, then Add.</li></ol>`);
    installer.prompt();
    if ((await installer.userChoice).outcome === 'accepted') installer = null;
    showInstall();
});

const canPush = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
const thisDevice = async () => canPush ? (await (await navigator.serviceWorker.getRegistration('/'))?.pushManager.getSubscription()) || null : null;

async function turnOnDevice(key) {
    if (await Notification.requestPermission() !== 'granted') return { success: false, message: 'Your browser is blocking notifications. Allow them for this site in the browser’s settings, then try again.' };
    try {
        await navigator.serviceWorker.register('/sw.js');
        const { pushManager } = await navigator.serviceWorker.ready;
        await (await pushManager.getSubscription())?.unsubscribe();
        const bytes = Uint8Array.from(atob(key.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
        // Some browsers never answer when their push service cannot be reached
        const device = await Promise.race([pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes }),
            new Promise((_, fail) => setTimeout(() => fail(new Error('timeout')), 20000))]);
        const result = await api('/api/notifications/devices', 'POST', device.toJSON());
        if (!result.success) await device.unsubscribe();
        return result;
    } catch {
        return { success: false, message: 'This browser could not turn on notifications. Try again in a minute, or use another browser such as Edge.' };
    }
}
async function turnOffDevice() {
    const device = await thisDevice();
    if (!device) return { success: true, message: 'Notifications are off for this device.' };
    await device.unsubscribe();
    return api('/api/notifications/devices', 'DELETE', { endpoint: device.endpoint });
}

if (byId('toasts') && typeof ME !== 'undefined' && ME) {
    countAlerts();
    showInstall();
    navigator.serviceWorker?.register('/sw.js').catch(() => {});
    document.addEventListener('click', async event => {
        if (event.target.closest('[data-alerts]')) return openAlerts();
        // Whoever signs in next on this device must not get this person's notifications
        const leave = event.target.closest('a[href="/logout"]');
        if (leave && 'caches' in window) caches.delete('shared-receipts').catch(() => {});
        if (leave && canPush) {
            event.preventDefault();
            await Promise.race([turnOffDevice().catch(() => {}), new Promise(done => setTimeout(done, 3000))]);
            location.href = '/logout';
        }
    });
}

// ── "Worth it?" questions, on Home and on the Worth it page ──────────────────
/** Shows one payment at a time from questions, saves each answer, then calls done(number answered). */
function askWorth(holder, questions, done) {
    let next = 0, given = 0;
    const show = () => {
        const q = questions[next];
        if (!q) return done(given);
        fill(holder, html`<div class="worth-ask"><p class="worth-what"><b class="num">${money(q.amount)}</b> to <b>${q.name}</b><br>
                <span class="soft">${dayName(q.date)}${q.time ? `, ${clock(q.time)}` : ''}${questions.length > 1 ? ` (${next + 1} of ${questions.length})` : ''}</span></p>
            <div class="pay-buttons"><button class="btn main" type="button" data-answer="yes">Worth it</button>
                <button class="btn main regret" type="button" data-answer="no">Regret it</button>
                <button class="btn" type="button" data-answer="skip">Skip</button></div></div>`);
    };
    document.getElementById(holder).onclick = async event => {
        const button = event.target.closest('[data-answer]');
        if (!button || button.disabled) return;
        const all = document.querySelectorAll(`#${holder} button`);
        all.forEach(b => { b.disabled = true; });  // a second tap would answer the next payment
        const result = await api('/api/worth', 'POST', { id: questions[next].id, answer: button.dataset.answer });
        if (!result.success) {
            toast(result.message || 'Could not save that. Please try again.', true);
            return all.forEach(b => { b.disabled = false; });
        }
        if (button.dataset.answer !== 'skip') given++;
        next++;
        show();
    };
    show();
}
