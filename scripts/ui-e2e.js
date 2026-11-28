#!/usr/bin/env node
/* Headless end-to-end check of both UIs against a live throw-away backend.
 *
 *   node scripts/ui-e2e.js            (needs: playwright + Chromium, python backend deps,
 *                                      desktop/dist built with `npm run build`)
 *
 * Android: the real WebView assets (app/src/main/assets/www) with CahangirBridge mocked
 * in memory; server calls go to the live backend. Windows: the production bundle
 * (desktop/dist) with Tauri IPC mocked in memory, same backend.
 * Flows: ask availability, add from text (clear item saved, unclear item to Inbox),
 * TXT import -> proposals -> accept, plan -> accept -> revision -> undo, missed session ->
 * targeted re-plan, insights and Google views render. Fails on any console error.
 */
'use strict';
const { chromium } = require('playwright');
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');

const ROOT = path.resolve(__dirname, '..');
const PORT = 18000 + Math.floor(Math.random() * 1000);
const ADMIN = 'e2e_admin_' + Date.now();
const PY = process.env.PYTHON || 'python3';
let failures = 0;
const ok = (cond, msg) => { if (cond) console.log('  ✓ ' + msg); else { console.log('  ✗ ' + msg); failures++; } };

function req(method, p, body, token) {
  return new Promise((resolve, reject) => {
    const data = body == null ? null : Buffer.from(typeof body === 'string' ? body : JSON.stringify(body));
    const r = http.request({ host: '127.0.0.1', port: PORT, path: p, method, headers: Object.assign({ 'Content-Type': 'application/json' }, token ? { Authorization: 'Bearer ' + token } : {}, data ? { 'Content-Length': data.length } : {}) }, (res) => {
      let buf = ''; res.on('data', (c) => (buf += c)); res.on('end', () => { let j = null; try { j = JSON.parse(buf); } catch (e) { j = buf; } resolve({ status: res.statusCode, body: j }); });
    });
    r.on('error', reject); if (data) r.write(data); r.end();
  });
}

async function startBackend() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'cg_e2e_'));
  const env = Object.assign({}, process.env, { CAHANGIR_DATA_DIR: tmp + '/data', CAHANGIR_BACKUP_DIR: tmp + '/bk', CAHANGIR_ADMIN_TOKEN: ADMIN, CAHANGIR_BACKUP_INTERVAL_HOURS: '0' });
  const proc = spawn(PY, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(PORT), '--log-level', 'warning'], { cwd: path.join(ROOT, 'backend'), env, stdio: 'inherit' });
  for (let i = 0; i < 60; i++) {
    try { const r = await req('GET', '/api/health'); if (r.status === 200) break; } catch (e) { /* starting */ }
    await new Promise((r) => setTimeout(r, 300));
  }
  const reg = await req('POST', '/api/auth/register-device', { admin_token: ADMIN, device_id: 'e2e_' + Date.now(), device_name: 'e2e' });
  return { proc, tmp, token: reg.body.api_token };
}

// In-memory entity store shared by both mocks (stringified into the page).
const STORE_JS = `
  window.__db = {};
  window.__now = () => Date.now();
  window.__list = (e) => (window.__db[e] || []).filter(r => !r.deleted);
  window.__save = (e, item) => {
    const t = window.__db[e] = window.__db[e] || [];
    let row = item.id && t.find(x => x.id === item.id);
    if (!row) { row = { id: item.id || e.slice(0, 3) + '_' + Math.random().toString(36).slice(2, 10), created_at: Date.now(), deleted: 0, sync_status: 1, server_rev: 0 }; t.push(row); }
    Object.assign(row, item, { updated_at: Date.now(), sync_status: 1 });
    if (!('deleted' in item)) row.deleted = row.deleted || 0;
    return JSON.parse(JSON.stringify(row));
  };
  window.__del = (e, id) => { const r = (window.__db[e] || []).find(x => x.id === id); if (r) { r.deleted = 1; r.updated_at = Date.now(); } return !!r; };
`;

async function androidFlow(browser, token) {
  console.log('Android WebView UI');
  const page = await browser.newPage();
  const errors = [];
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', (e) => errors.push(String(e)));
  await page.exposeFunction('__nodeApi', (method, p, body) => req(method, p, body || null, token));
  await page.addInitScript(STORE_JS + `
    const resolveLater = (id, v) => setTimeout(() => window._nativeResolve(id, { ok: true, value: v }), 0);
    const failLater = (id, e) => setTimeout(() => window._nativeResolve(id, { ok: false, error: String(e) }), 0);
    const impl = {
      listEntities: (e, inc) => JSON.stringify(inc ? (window.__db[e] || []) : window.__list(e)),
      saveEntity: (e, j) => JSON.stringify(window.__save(e, JSON.parse(j))),
      saveEntities: (e, j) => JSON.stringify(JSON.parse(j).map(i => window.__save(e, i))),
      deleteEntity: (e, id) => window.__del(e, id),
      serverApi: (id, m, p, b) => window.__nodeApi(m, p, b ? JSON.parse(b) : null).then(r => resolveLater(id, r), e => failLater(id, e)),
      ingestAudio: (id) => resolveLater(id, { status: 503, body: { detail: { message: 'stt off' } } }),
      syncNow: (id) => resolveLater(id, { ok: true }),
      aiProviders: (id) => resolveLater(id, { any_available: false }),
      getServerStatus: () => JSON.stringify({ configured: true }),
      getPermissionStatus: () => JSON.stringify({}), isNativeReady: () => true, appVersion: () => 'e2e',
      getTransferHistory: () => '[]', getP2pServerStatus: () => '{}', getSystemMetrics: () => '{}',
    };
    window.CahangirBridge = new Proxy(impl, { get: (t, k) => (k in t ? t[k] : (typeof k === 'string' ? () => (k.startsWith('get') || k.startsWith('list') ? '{}' : undefined) : undefined)) });
    window.prompt = () => '75';
    window.confirm = () => true;
  `);
  await page.goto('file://' + path.join(ROOT, 'app/src/main/assets/www/index.html'));
  await page.waitForTimeout(800);
  await page.click('.nav[data-v="asst"]');
  await page.fill('#asQ', 'Bu saat boşam?');
  await page.click('#asSend');
  ok(/(Bəli|Xeyr|kənardadır)/.test(await page.textContent('#asBody')), 'availability question answered');
  await page.fill('#asQ', 'Cümə günü təqdimatı bitirməliyəm, 3 saat. Gələn həftə həkimə getməliyəm.');
  await page.click('#asSend');
  await page.click('#asRun');
  const tasks = await page.evaluate(() => window.__list('tasks'));
  const props = await page.evaluate(() => window.__list('proposals'));
  ok(tasks.length === 1 && /[Tt]əqdimat/.test(tasks[0].title) && tasks[0].estimated_minutes === 180, 'clear task added automatically');
  ok(props.some((p) => p.status === 'pending'), 'vague item waits in the Inbox (not guessed)');
  // TXT import through the live backend
  await page.click('[data-as="import"]');
  const txt = path.join(os.tmpdir(), 'cg_e2e_plan.txt');
  fs.writeFileSync(txt, 'Sabah saat 10-da həkimə getməliyəm.\nŞənbə günü hesabatı göndərməliyəm, 2 saat.\n');
  await page.setInputFiles('#asTxt', txt);
  await page.waitForTimeout(800);
  const pending = await page.evaluate(() => window.__list('proposals').filter((p) => p.status === 'pending'));
  ok(pending.length >= 3, 'TXT import created proposals (' + pending.length + ' pending)');
  const src = await page.evaluate(() => window.__list('proposals').filter(p => p.source_type === 'txt').length);
  ok(src >= 2, 'proposals keep their TXT source');
  await page.click('[data-as="inbox"]');
  const firstAcc = await page.$('[data-acc]');
  await firstAcc.click();
  await page.waitForTimeout(200);
  ok((await page.evaluate(() => window.__list('proposals').filter((p) => p.status === 'accepted').length)) >= 1, 'proposal accepted from the Inbox');
  // Planner: plan -> accept -> revision -> undo
  await page.click('.nav[data-v="plan"]');
  await page.click('#plMake');
  await page.waitForTimeout(200);
  if (await page.$('#plAccept:not([disabled])')) await page.click('#plAccept');
  const blocks = await page.evaluate(() => window.__list('plan_blocks'));
  const revs = await page.evaluate(() => window.__list('plan_revisions'));
  ok(blocks.length > 0 && revs.length === 1, 'plan accepted with a revision (' + blocks.length + ' sessions)');
  await page.click('.nav[data-v="asst"]');
  await page.click('[data-as="history"]');
  await page.click('[data-undo]');
  ok((await page.evaluate(() => window.__list('plan_blocks').length)) === 0, 'undo removed the planned sessions');
  await page.click('[data-as="insights"]');
  ok(/Ziddiyyətlər/.test(await page.textContent('#asBody')), 'insights render');
  await page.click('[data-as="google"]');
  await page.waitForTimeout(400);
  ok(/qurulmayıb/.test(await page.textContent('#asBody')), 'Google tab reports missing server configuration honestly');
  ok(errors.length === 0, 'no console errors' + (errors.length ? ': ' + errors.join(' | ') : ''));
  await page.close();
}

async function desktopFlow(browser, token) {
  console.log('Windows (Tauri) UI');
  const dist = path.join(ROOT, 'desktop/dist');
  if (!fs.existsSync(path.join(dist, 'index.html'))) { console.log('  (skipped: run `npm run build` in desktop/)'); return; }
  const server = http.createServer((rq, rs) => {
    const f = path.join(dist, decodeURIComponent(rq.url.split('?')[0]) === '/' ? 'index.html' : decodeURIComponent(rq.url.split('?')[0]));
    if (!f.startsWith(dist) || !fs.existsSync(f)) { rs.statusCode = 404; return rs.end(); }
    rs.setHeader('Content-Type', f.endsWith('.js') ? 'text/javascript' : f.endsWith('.css') ? 'text/css' : f.endsWith('.svg') ? 'image/svg+xml' : 'text/html');
    fs.createReadStream(f).pipe(rs);
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const page = await browser.newPage();
  const errors = [];
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', (e) => errors.push(String(e)));
  await page.exposeFunction('__nodeApi', (method, p, body, query) => {
    const qs = query ? '?' + new URLSearchParams(query).toString() : '';
    return req(method, p + qs, body || null, token);
  });
  await page.addInitScript(STORE_JS + `
    window.prompt = () => '80'; window.confirm = () => true;
    const cfg = { server_url: 'http://x', device_token: 't', device_id: 'win', device_name: 'PC', language: 'en', theme: 'dark', planner_day_start: '08:00', planner_day_end: '22:00', auto_sync_minutes: 5 };
    let cb = 0;
    window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} };
    window.__TAURI_INTERNALS__ = {
      transformCallback: () => ++cb,
      invoke: async (cmd, a) => {
        a = a || {};
        switch (cmd) {
          case 'get_app_config': return cfg;
          case 'entity_list': return a.includeDeleted ? (window.__db[a.entity] || []) : window.__list(a.entity);
          case 'entity_save': return window.__save(a.entity, a.item);
          case 'entity_save_many': return a.items.map(i => window.__save(a.entity, i));
          case 'entity_delete': return window.__del(a.entity, a.id);
          case 'get_reminders': return window.__list('reminders');
          case 'get_memories': case 'get_projects': case 'list_paired_devices': case 'get_transfer_history': case 'get_chat_sessions': return [];
          case 'get_sync_status': return { status: 'ok', pending: 0, p2p_ready: false };
          case 'server_api': return window.__nodeApi(a.method, a.path, a.body, a.query);
          case 'trigger_delta_sync': return {};
          default: return null;
        }
      },
    };
  `);
  await page.goto('http://127.0.0.1:' + server.address().port + '/');
  await page.waitForTimeout(800);
  await page.getByText('Assistant', { exact: true }).first().click();
  await page.fill('input[placeholder^="e.g. Am I free"]', 'I have a programming assignment due Friday, approximately two hours. Maybe I will read something next week.');
  await page.click('button:has-text("Send")');
  await page.click('button:has-text("Apply")');
  await page.waitForTimeout(300);
  const tasks = await page.evaluate(() => window.__list('tasks'));
  ok(tasks.length === 1 && tasks[0].estimated_minutes === 120, 'clear task added automatically');
  await page.click('button.tab:has-text("Inbox")');
  ok(/next week|Read something|read something/i.test(await page.textContent('.content-view')), 'vague item waits in the Inbox');
  await page.getByText('Planner', { exact: true }).first().click();
  await page.click('button:has-text("Plan my time")');
  await page.click('button:has-text("Accept plan")');
  await page.waitForTimeout(300);
  const blocks = await page.evaluate(() => window.__list('plan_blocks'));
  ok(blocks.length >= 1 && (await page.evaluate(() => window.__list('plan_revisions').length)) === 1, 'plan accepted with a revision');
  // Missed session -> targeted re-plan of exactly that time
  const skip = await page.$('button:has-text("Skip")');
  if (skip) {
    await skip.click();
    await page.waitForTimeout(300);
    const logs = await page.evaluate(() => window.__list('execution_logs'));
    ok(logs.some((l) => l.outcome === 'missed'), 'missed session recorded');
    ok(/Proposed plan|Accept plan/.test(await page.textContent('.content-view')), 're-plan of the missed time proposed');
  }
  await page.getByText('Assistant', { exact: true }).first().click();
  await page.click('button.tab:has-text("Insights")');
  ok(/Conflicts/.test(await page.textContent('.content-view')), 'insights render');
  await page.click('button.tab:has-text("Google")');
  await page.waitForTimeout(400);
  ok(/not set up on the server/.test(await page.textContent('.content-view')), 'Google tab reports missing server configuration honestly');
  ok(errors.length === 0, 'no console errors' + (errors.length ? ': ' + errors.join(' | ') : ''));
  await page.close();
  server.close();
}

(async () => {
  const be = await startBackend();
  const browser = await chromium.launch();
  try {
    await androidFlow(browser, be.token);
    await desktopFlow(browser, be.token);
  } catch (e) {
    console.error(e); failures++;
  } finally {
    await browser.close();
    be.proc.kill();
    fs.rmSync(be.tmp, { recursive: true, force: true });
  }
  console.log(failures ? failures + ' check(s) FAILED' : 'UI end-to-end checks passed');
  process.exit(failures ? 1 : 0);
})();
