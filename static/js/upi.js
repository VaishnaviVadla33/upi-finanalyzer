/* Reading UPI QR codes and opening PhonePe. No page code here, so tests can run it on its own. */

// Names printed in QRs that do not say which shop it is
const NO_NAME = /^(phonepe|paytm|google\s*pay|gpay|bharatpe|upi|verified)?\s*(merchant|user|customer)?s?$/i;
// UPI IDs that payment companies give to shops
const SHOP_ID = /^(q\d+@|paytmqr|paytm-|paytm\.|bharatpe|gpay-\d+|[^@]*@(okbizaxis|ptybl|mairtel|axisbizz?)$)/i;

const decode = text => { try { return decodeURIComponent(text.replace(/\+/g, ' ')); } catch { return text; } };

/** BharatQR text is a list of tags: two digits for the tag, two for the length, then the value. */
function readTags(text) {
    const tags = {};
    for (let i = 0; i < text.length;) {
        const length = Number(text.slice(i + 2, i + 4));
        if (!/^\d{4}$/.test(text.slice(i, i + 4)) || i + 4 + length > text.length) return null;
        tags[text.slice(i, i + 2)] = text.slice(i + 4, i + 4 + length);
        i += 4 + length;
    }
    return tags;
}

/** Returns {upi_id, name, mc, amount, shop, query}, or {error} with a sentence to show. */
function parseQr(text) {
    text = String(text || '').trim();
    if (/^upi:\/\/mandate/i.test(text)) return { error: 'This QR sets up automatic payments, so FinAnalyzer will not open it. Check it in PhonePe.' };
    let query = /^upi:\/\/pay\/?\?(.*)$/is.exec(text)?.[1];
    if (!query && text.startsWith('000201')) {
        const tags = readTags(text) || {};
        const account = Object.keys(tags).filter(tag => tag >= '26' && tag <= '51')
            .flatMap(tag => Object.values(readTags(tags[tag]) || {})).find(value => /^[\w.-]+@[\w.-]+$/.test(value));
        if (account) query = `pa=${account}&pn=${encodeURIComponent(tags['59'] || '')}&mc=${tags['52'] || ''}${tags['54'] ? `&am=${tags['54']}` : ''}&cu=INR`;
    }
    if (!query) return { error: 'This is not a UPI payment QR.' };
    // Anything after # could change which app opens, and odd characters could too
    query = query.split('#')[0].replace(/[\s"'<>;`\\]/g, encodeURIComponent);
    const fields = Object.fromEntries(query.split('&').map(part => [part.split('=')[0].toLowerCase(), decode(part.split('=').slice(1).join('='))]));
    const upi_id = (fields.pa || '').trim().toLowerCase();
    if (!/^[a-z0-9._-]{1,100}@[a-z0-9.-]{2,64}$/.test(upi_id)) return { error: 'This QR does not have a valid UPI ID.' };
    if (fields.cu && fields.cu.toUpperCase() !== 'INR') return { error: 'This QR is not in rupees.' };
    const amount = Number(fields.am) > 0 ? Number(fields.am) : 0;
    const name = (fields.pn || '').trim().slice(0, 120), mc = /^\d{4}$/.test(fields.mc || '') ? fields.mc : '';
    return { upi_id, name: NO_NAME.test(name) ? '' : name, mc, amount, shop: Boolean(mc && mc !== '0000') || SHOP_ID.test(upi_id), query };
}

/** The QR's own link with the amount added. Everything else stays as it was, because shops can sign their QRs. */
function payQuery(payee, amount) {
    if (payee.amount) return payee.query;
    const parts = payee.query.split('&').filter(part => part && !/^am=/i.test(part));
    if (!parts.some(part => /^cu=/i.test(part))) parts.push('cu=INR');
    return [...parts, `am=${Number(amount).toFixed(2)}`].join('&');
}

function phonePeLink(payee, amount, device) {
    const query = payQuery(payee, amount);
    return device === 'android' ? `intent://pay?${query}#Intent;scheme=upi;package=com.phonepe.app;end`
        : device === 'iphone' ? `phonepe://pay?${query}` : null;
}

/** Opens PhonePe without a payment (it closes again at once without "home"). PhonePe declines links that pay a person, so those are paid from inside it. */
const openPhonePe = device => device === 'android' ? 'intent://home#Intent;scheme=phonepe;package=com.phonepe.app;end' : device === 'iphone' ? 'phonepe://home' : null;

if (typeof module !== 'undefined') module.exports = { parseQr, payQuery, phonePeLink, openPhonePe, readTags };
