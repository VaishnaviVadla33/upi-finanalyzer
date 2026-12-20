/* Money map: "You" in the middle, one coin per payee around it. */

const LABEL_SPACE = 42;  // two lines of text under each coin

// Returns as many of the items as fit without touching. Smaller coins are tried before leaving one out
function fitCoins(items, width, height) {
    for (let count = items.length; count > 1; count--) {
        for (const scale of [1, .85, .7]) {
            const coins = placeCoins(items.slice(0, count), width, height, scale);
            if (coins) return coins;
        }
    }
    return placeCoins(items.slice(0, 1), width, height, 1);
}

// Returns [{...item, r, w, h, x, y}], or null when they cannot be separated.
// The same items always give the same picture.
function placeCoins(items, width, height, scale) {
    const small = width < 480, top = Math.max(...items.map(n => n.total));
    const biggest = scale * (small ? 40 : Math.min(84, width / 9));
    const coins = items.map(n => {
        const r = Math.max(8, biggest * Math.sqrt(n.total / top));  // area shows the amount
        return { ...n, r, w: Math.max(2 * r, small ? 78 : 112) + 10, h: 2 * r + LABEL_SPACE + 8 };
    });

    // Mix big and small around the ring so one side is not heavier
    const order = [];
    for (let low = 0, high = coins.length - 1; low <= high; low++, high--) order.push(...new Set([coins[low], coins[high]]));
    const around = order.reduce((total, c) => total + c.w, 0);
    let walked = 0;
    for (const c of order) {
        const angle = (walked + c.w / 2) / around * 2 * Math.PI - Math.PI / 2;
        walked += c.w;
        c.x = width / 2 + Math.cos(angle) * (width / 2 - c.w / 2);
        c.y = height / 2 + Math.sin(angle) * (height / 2 - c.h / 2);
    }

    // Push overlapping boxes apart. The middle box belongs to "You" and never moves
    const you = { x: width / 2, y: height / 2, w: 100, h: 100, fixed: true };
    const boxes = [you, ...order];
    let moved = true;
    for (let round = 0; moved && round < 400; round++) {
        moved = false;
        for (let i = 0; i < boxes.length; i++) {
            for (let j = i + 1; j < boxes.length; j++) {
                const a = boxes[i], b = boxes[j];
                const overX = (a.w + b.w) / 2 - Math.abs(a.x - b.x), overY = (a.h + b.h) / 2 - Math.abs(a.y - b.y);
                if (overX <= 1 || overY <= 1) continue;
                const axis = overX < overY ? 'x' : 'y', push = Math.min(overX, overY) / (a.fixed ? 1 : 2);
                const way = b[axis] >= a[axis] ? 1 : -1;
                if (!a.fixed) a[axis] -= push * way;
                b[axis] += push * way;
                moved = true;
            }
        }
        for (const c of order) {
            c.x = Math.min(width - c.w / 2, Math.max(c.w / 2, c.x));
            c.y = Math.min(height - c.h / 2, Math.max(c.h / 2, c.y));
        }
    }
    if (moved) return null;
    return order.map(c => ({ ...c, y: c.y - LABEL_SPACE / 2 }));  // y is now the middle of the coin, not of its box
}

function drawMap(target, names) {
    const width = target.clientWidth || 800, small = width < 480;
    const height = small ? Math.max(560, width * 1.65) : Math.min(600, Math.max(540, width * .72));
    const limit = small ? 9 : 14;
    const coins = fitCoins(names.slice(0, limit), width, height);
    const shown = names.slice(0, coins.length), rest = names.slice(coins.length);
    const most = Math.max(...shown.map(n => n.rows.length));
    const x = width / 2, y = height / 2;
    const short = name => name.length > (small ? 12 : 18) ? `${name.slice(0, small ? 11 : 17).trim()}…` : name;

    fill(target, html`<svg viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="group" aria-label="You and ${plural(shown.length, 'name')}">
        <defs>${coins.filter(c => c.in && c.out).map((c, i) => html`<linearGradient id="mix${i}" data-mix="${c.key}"><stop offset="${c.out / c.total}" stop-color="var(--out)"/><stop offset="${c.out / c.total}" stop-color="var(--in)"/></linearGradient>`)}</defs>
        ${coins.map(c => html`<line data-line="${c.key}" x1="${x}" y1="${y}" x2="${c.x}" y2="${c.y}" stroke-width="${1.5 + 7 * c.rows.length / most}"/>`)}
        <g class="you"><circle cx="${x}" cy="${y}" r="38"/><circle class="edge" cx="${x}" cy="${y}" r="32"/><text x="${x}" y="${y + 7}">You</text></g>
        ${coins.map((c, i) => html`<g class="coin" style="--i:${i}" tabindex="0" role="button" aria-pressed="false" data-key="${c.key}" aria-label="${c.name}, ${money(c.total)}, ${plural(c.rows.length, 'payment')}"
            data-tip="${c.name}\n${c.out ? `Paid ${money(c.out)}` : ''}${c.out && c.in ? '\n' : ''}${c.in ? `Received ${money(c.in)}` : ''}\n${plural(c.rows.length, 'payment')}">
            <rect x="${c.x - c.w / 2}" y="${c.y - c.r - 4}" width="${c.w}" height="${c.h}" rx="6"/>
            <circle cx="${c.x}" cy="${c.y}" r="${c.r}" style="fill:${c.in && c.out ? `url(#mix${coins.filter(m => m.in && m.out).indexOf(c)})` : c.in ? 'var(--in)' : 'var(--out)'}"/>
            ${c.r > 15 ? html`<circle class="edge" cx="${c.x}" cy="${c.y}" r="${c.r - Math.max(3, c.r * .12)}"/>` : ''}
            ${c.r > 22 ? html`<text class="rupee" x="${c.x}" y="${c.y + c.r * .24}" style="font-size:${c.r * .7}px">₹</text>` : ''}
            <text x="${c.x}" y="${c.y + c.r + 17}">${short(c.name)}</text><text class="sum" x="${c.x}" y="${c.y + c.r + 34}">${money(c.total)}</text></g>`)}
    </svg>${rest.length ? html`<p class="soft small">The map shows the top ${shown.length}. ${plural(rest.length, 'smaller name')}, ${money(sum(rest, n => n.total))} in total, ${rest.length === 1 ? 'is' : 'are'} in the list.</p>` : ''}`);
}
