// Draws the pictures for the first page with the graphics card, in a hidden Edge window.
// Heavy: about 70 seconds for each picture. Needed only when the scene itself changes.
// Pictures that exist are skipped, so after a stop just run it again.
// node --experimental-websocket tools/scan_scene.js <folder> <width> <height> <passes> <time[:result]> ...  (results: see shoot() in scan_scene.html)   or   street
const { spawn } = require('child_process'), fs = require('fs'), os = require('os'), path = require('path');
const [, , folder, w, h, passes, ...jobs] = process.argv, home = fs.mkdtempSync(path.join(os.tmpdir(), 'scene-')), port = 9400 + process.pid % 400;
const edge = spawn('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe', ['--headless=new', '--no-first-run', '--ignore-gpu-blocklist', '--use-angle=d3d11', '--disable-background-timer-throttling', `--remote-debugging-port=${port}`, `--user-data-dir=${home}`, 'about:blank']);
const sleep = t => new Promise(r => setTimeout(r, t));
(async () => {
  let page; for (let i = 0; i < 60 && !page; i++) { try { page = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find(t => t.type === 'page'); } catch { } await sleep(250); }
  const ws = new WebSocket(page.webSocketDebuggerUrl), waiting = {}; let id = 0; await new Promise(r => ws.onopen = r);
  ws.onmessage = m => { const d = JSON.parse(m.data); waiting[d.id]?.(d); };
  const send = (method, params = {}) => new Promise(r => { waiting[++id] = r; ws.send(JSON.stringify({ id, method, params })); });
  const run = async text => { const { result } = await send('Runtime.evaluate', { expression: text, awaitPromise: true, returnByValue: true }); if (result.exceptionDetails) throw Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text); return result.result.value; };
  await send('Page.navigate', { url: 'file:///' + path.join(__dirname, 'scan_scene.html').replace(/\\/g, '/').replace(/ /g, '%20') }); await sleep(2500);
  console.log(await run(`start(${w}, ${h})`)); fs.mkdirSync(folder, { recursive: true });
  for (const job of jobs) {
    if (job === 'street') { fs.writeFileSync(path.join(folder, 'street.png'), Buffer.from(await run('street()'), 'base64')); continue; }
    const [t, result = 'fits'] = job.split(':'), before = Date.now(); if (fs.existsSync(path.join(folder, `t${t}-${result}.png`))) continue;
    fs.writeFileSync(path.join(folder, `t${t}-${result}.png`), Buffer.from(await run(`shoot(${t}, ${passes}, '${result}')`), 'base64')); console.log(job, ((Date.now() - before) / 1000).toFixed(1) + ' s');
  }
})().catch(e => { console.log(String(e).slice(0, 1500)); process.exitCode = 1; }).finally(async () => { edge.kill(); await sleep(800); try { fs.rmSync(home, { recursive: true, force: true }); } catch { } process.exit(); });
