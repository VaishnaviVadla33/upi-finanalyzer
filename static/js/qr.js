/* Draws a QR code (ISO 18004: bytes, error correction level M, versions 1 to 20). Made here so a UPI ID never leaves the phone. */

// For versions 1 to 20: error correction bytes in each block, and the number of blocks
const EC_BYTES = [10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26];
const BLOCKS = [1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16];
const MASKS = [(x, y) => (x + y) % 2, (x, y) => y % 2, x => x % 3, (x, y) => (x + y) % 3, (x, y) => (Math.floor(x / 3) + Math.floor(y / 2)) % 2,
    (x, y) => x * y % 2 + x * y % 3, (x, y) => (x * y % 2 + x * y % 3) % 2, (x, y) => ((x + y) % 2 + x * y % 3) % 2];

/** Where the small squares go. */
function alignment(version) {
    if (version === 1) return [];
    const count = Math.floor(version / 7) + 2, last = version * 4 + 10, step = Math.ceil((last - 6) / (count * 2 - 2)) * 2;
    return [6, ...Array.from({ length: count - 1 }, (_, i) => last - step * (count - 2 - i))];
}

/** All bytes a version holds, data and error correction together. */
function capacity(version) {
    const squares = alignment(version).length;
    let bits = (16 * version + 128) * version + 64;
    if (squares) bits -= (25 * squares - 10) * squares - 55;
    if (version >= 7) bits -= 36;
    return bits >> 3;
}

/** Multiplies in the field QR codes use for error correction. */
function times(a, b) {
    let result = 0;
    for (let i = 7; i >= 0; i--) {
        result = (result << 1) ^ ((result >> 7) * 0x11D);
        result ^= ((b >> i) & 1) * a;
    }
    return result;
}
function errorBytes(data, count) {
    let divisor = [...Array(count - 1).fill(0), 1], root = 1;
    for (let i = 0; i < count; i++, root = times(root, 2)) divisor = divisor.map((d, j) => times(d, root) ^ (divisor[j + 1] || 0));
    let rest = Array(count).fill(0);
    for (const byte of data) {
        const factor = byte ^ rest[0];
        rest = divisor.map((d, i) => (rest[i + 1] || 0) ^ times(d, factor));
    }
    return rest;
}

/** The text as bytes, split into blocks, each with its error correction, and mixed together. */
function codewords(bytes, version) {
    const total = capacity(version), blocks = BLOCKS[version - 1], ec = EC_BYTES[version - 1], room = total - blocks * ec;
    const bits = [];
    const push = (value, length) => { for (let i = length - 1; i >= 0; i--) bits.push((value >> i) & 1); };
    push(4, 4);
    push(bytes.length, version < 10 ? 8 : 16);
    bytes.forEach(byte => push(byte, 8));
    push(0, Math.min(4, room * 8 - bits.length));
    while (bits.length % 8) bits.push(0);
    const data = Array.from({ length: bits.length / 8 }, (_, i) => bits.slice(i * 8, i * 8 + 8).reduce((sum, bit) => sum * 2 + bit, 0));
    for (let pad = 0xEC; data.length < room; pad ^= 0xEC ^ 0x11) data.push(pad);

    const short = Math.floor(room / blocks), long = room % blocks, parts = [];
    for (let i = 0, at = 0; i < blocks; i++) {
        const size = short + (i >= blocks - long ? 1 : 0), part = data.slice(at, at += size);
        parts.push({ part, extra: errorBytes(part, ec) });
    }
    const mixed = [];
    for (let i = 0; i <= short; i++) parts.forEach(p => { if (i < p.part.length) mixed.push(p.part[i]); });
    for (let i = 0; i < ec; i++) parts.forEach(p => mixed.push(p.extra[i]));
    return mixed;
}

/** Returns rows of true (dark) and false, or null when the text is too long. */
function makeQr(text) {
    const bytes = [...new TextEncoder().encode(text)];
    let version = 1;
    while (version <= 20 && bytes.length + (version < 10 ? 2 : 3) > capacity(version) - BLOCKS[version - 1] * EC_BYTES[version - 1]) version++;
    if (version > 20) return null;
    const size = version * 4 + 17, grid = Array.from({ length: size }, () => Array(size).fill(false)), fixed = grid.map(row => [...row]);
    const set = (x, y, dark) => { if (x >= 0 && y >= 0 && x < size && y < size) { grid[y][x] = Boolean(dark); fixed[y][x] = true; } };

    for (let i = 0; i < size; i++) { set(6, i, i % 2 === 0); set(i, 6, i % 2 === 0); }
    for (const [cx, cy] of [[3, 3], [size - 4, 3], [3, size - 4]]) {
        for (let dy = -4; dy <= 4; dy++) for (let dx = -4; dx <= 4; dx++) {
            const ring = Math.max(Math.abs(dx), Math.abs(dy));
            set(cx + dx, cy + dy, ring !== 2 && ring !== 4);
        }
    }
    const spots = alignment(version), last = spots.length - 1;
    spots.forEach((cx, i) => spots.forEach((cy, j) => {
        if ((!i && !j) || (!i && j === last) || (i === last && !j)) return;  // the large squares are there
        for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) set(cx + dx, cy + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
    }));
    if (version >= 7) {
        let rest = version;
        for (let i = 0; i < 12; i++) rest = (rest << 1) ^ ((rest >> 11) * 0x1F25);
        for (let i = 0; i < 18; i++) {
            const dark = ((version << 12 | rest) >> i) & 1, a = size - 11 + i % 3, b = Math.floor(i / 3);
            set(a, b, dark);
            set(b, a, dark);
        }
    }
    const writeFormat = mask => {  // level M is written as 00
        let rest = mask;
        for (let i = 0; i < 10; i++) rest = (rest << 1) ^ ((rest >> 9) * 0x537);
        const bits = (mask << 10 | rest) ^ 0x5412, bit = i => (bits >> i) & 1;
        for (let i = 0; i <= 5; i++) set(8, i, bit(i));
        set(8, 7, bit(6)); set(8, 8, bit(7)); set(7, 8, bit(8));
        for (let i = 9; i < 15; i++) set(14 - i, 8, bit(i));
        for (let i = 0; i < 8; i++) set(size - 1 - i, 8, bit(i));
        for (let i = 8; i < 15; i++) set(8, size - 15 + i, bit(i));
        set(8, size - 8, true);
    };
    writeFormat(0);

    const data = codewords(bytes, version);
    let i = 0;
    for (let right = size - 1; right >= 1; right -= 2) {
        if (right === 6) right = 5;
        for (let step = 0; step < size; step++) for (let j = 0; j < 2; j++) {
            const x = right - j, y = (right + 1) & 2 ? step : size - 1 - step;
            if (!fixed[y][x] && i < data.length * 8) { grid[y][x] = Boolean((data[i >> 3] >> (7 - (i & 7))) & 1); i++; }
        }
    }
    const flip = mask => grid.forEach((row, y) => row.forEach((_, x) => { if (!fixed[y][x] && MASKS[mask](x, y) === 0) row[x] = !row[x]; }));
    let best = 0, least = Infinity;
    for (let mask = 0; mask < 8; mask++) {
        writeFormat(mask);
        flip(mask);
        const score = clutter(grid);
        if (score < least) { least = score; best = mask; }
        flip(mask);
    }
    writeFormat(best);
    flip(best);
    return grid;
}

/** Long runs, solid squares and too much of one colour are hard to scan. */
function clutter(grid) {
    const size = grid.length;
    let score = 0, dark = 0;
    for (const at of [(a, b) => grid[a][b], (a, b) => grid[b][a]]) {
        for (let a = 0; a < size; a++) for (let b = 1, run = 1; b <= size; b++) {
            if (b < size && at(a, b) === at(a, b - 1)) { run++; continue; }
            if (run >= 5) score += run - 2;
            run = 1;
        }
    }
    for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) {
        dark += grid[y][x];
        if (x && y && grid[y][x] === grid[y - 1][x] && grid[y][x] === grid[y][x - 1] && grid[y][x] === grid[y - 1][x - 1]) score += 3;
    }
    return score + Math.floor(Math.abs(dark / size / size - 0.5) * 20) * 10;
}

/** A picture of the QR with a caption under it, or null. */
function qrPicture(text, caption) {
    const grid = makeQr(text);
    if (!grid) return null;
    const cell = Math.max(6, Math.floor(760 / (grid.length + 8))), width = (grid.length + 8) * cell, canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = width + 70;
    const pen = canvas.getContext('2d');
    pen.fillStyle = '#fff';
    pen.fillRect(0, 0, canvas.width, canvas.height);
    pen.fillStyle = '#000';
    grid.forEach((row, y) => row.forEach((on, x) => { if (on) pen.fillRect((x + 4) * cell, (y + 4) * cell, cell, cell); }));
    pen.font = '600 34px sans-serif';
    pen.textAlign = 'center';
    pen.fillText(caption, width / 2, width + 25, width - 40);
    return canvas;
}

if (typeof module !== 'undefined') module.exports = { makeQr };
