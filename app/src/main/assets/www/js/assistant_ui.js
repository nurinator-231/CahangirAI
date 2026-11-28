/* assistant_ui.js — "Köməkçi" view for the Android WebView: questions about the plan,
 * the inbox of extracted commitments (TXT, audio, Gmail, calendar changes), insights
 * (conflicts, priorities, availability, learning), import, Google connection and plan
 * history with undo. Every action is built by the shared engine (intelligence.js) —
 * the same code the Windows app runs — and applied to native SQLite. */
(function (root) {
  'use strict';
  const P = root.CahangirPlanner, I = root.CahangirIntelligence;
  const $ = id => document.getElementById(id);
  const toast = m => (root.toast ? root.toast(m) : console.log(m));
  const L = 'az';
  const D = () => root.__cgData;
  const S = { tab: 'ask', answer: null, preview: null, google: null, auth: null, stt: null, q: '' };
  const pj = s => { try { return typeof s === 'string' ? JSON.parse(s) : s; } catch (e) { return null; } };
  const esc = s => D().esc(s);
  const ctx = () => ({ prefs: D().prefs(), lang: L });

  async function server(method, path, body) {
    if (!D().NATIVE) throw new Error('Server qoşulmayıb');
    const r = await root.nativeAsync('serverApi', method, path, body ? JSON.stringify(body) : '');
    if (r.status >= 400) throw new Error((r.body && r.body.detail && (r.body.detail.message || r.body.detail)) || ('HTTP ' + r.status));
    return r.body;
  }
  async function safe(fn) { try { await fn(); } catch (e) { toast('Xəta: ' + (e.message || e)); } render(); }

  /* ---------------- render ---------------- */
  function render() {
    const body = $('asBody'); if (!body) return;
    const d = D().data();
    const pending = d.proposals.filter(p => p.status === 'pending' && !p.deleted).sort((a, b) => b.created_at - a.created_at);
    const cnt = $('asstCount'); if (cnt) { cnt.textContent = pending.length; cnt.classList.toggle('hide', !pending.length); }
    document.querySelectorAll('#asTabs [data-as]').forEach(b => b.classList.toggle('primary', b.dataset.as === S.tab));
    renderPreview(d);
    let h = '';
    if (S.tab === 'ask') {
      h += '<div class="card sec"><textarea id="asQ" rows="2" placeholder="Məs: Bu saat boşam? · Sabah nə vaxt boşam? · Ən vacib işim hansıdır? · Bu gün üçün daha yüngül plan hazırla">' + esc(S.q) + '</textarea>' +
        '<button class="btn primary" id="asSend" type="button">Göndər</button></div>';
      const a = S.answer;
      if (a) {
        h += '<div class="card sec"><div style="white-space:pre-wrap">' + esc(a.text) + '</div>';
        if (a.question) h += '<div class="conflict">❓ ' + esc(a.question) + '</div>';
        if (a.intent === 'most_important' && a.items) a.items.forEach(x => { h += '<div class="meta">• ' + esc(x.title) + ' — ' + esc(x.why) + '</div>'; });
        if (a.operation && a.operation.op === 'create') a.data.candidates.forEach(c => {
          h += '<div class="it"><div class="tx"><b>' + esc(c.item.title) + '</b> <span class="meta">' + esc(c.kind) + ' · etibarlılıq ' + Math.round(c.confidence * 100) + '%' +
            (c.ambiguity.length ? ' · ' + esc(c.ambiguity.join(', ')) : '') + '</span></div>' + (c.auto_ok ? '✓' : '?') + '</div>';
        });
        if (a.operation) h += '<button class="btn primary" id="asRun" type="button">' + (a.operation.op === 'create' ? 'Tətbiq et' : 'Təsdiqlə') + '</button>' + (a.requires_confirmation ? ' <span class="meta">Təsdiq tələb olunur</span>' : '');
        h += '</div>';
      }
    } else if (S.tab === 'inbox') {
      if (!pending.length) h += '<div class="empty">Təsdiq gözləyən heç nə yoxdur.</div>';
      pending.forEach(p => {
        const pl = pj(p.payload) || {}, rs = pj(p.reasons) || {};
        h += '<div class="it" data-pid="' + esc(p.id) + '"><div class="tx"><b>' + esc(pl.title || p.excerpt) + '</b>' +
          '<span class="meta">' + esc(p.classification || p.kind) + ' · mənbə: ' + esc(p.source_type) + ' · etibarlılıq ' + Math.round(p.confidence * 100) + '% · uyğunluq: ' + esc(p.match_kind) + '</span>' +
          (p.excerpt ? '<span class="meta"><i>“' + esc(p.excerpt.slice(0, 240)) + '”</i></span>' : '') +
          (rs.questions || []).map(q => '<div class="conflict">❓ ' + esc(q) + '</div>').join('') +
          ((rs.ambiguity || rs.uncertain || []).length ? '<span class="meta">⚠ ' + esc((rs.ambiguity || rs.uncertain).join(', ')) + '</span>' : '');
        if (p.kind === 'task') h += '<label>Son tarix <input type="datetime-local" class="pe-dl" value="' + D().toInput(pl.deadline) + '"></label><label>Müddət (dəq) <input type="number" class="pe-est" min="5" step="5" value="' + (pl.estimated_minutes || '') + '"></label>';
        if (p.kind === 'event') h += '<label>Başlama <input type="datetime-local" class="pe-start" value="' + D().toInput(pl.start_at) + '"></label>';
        h += '</div><div class="acts"><button type="button" data-acc="' + esc(p.id) + '">' + (p.classification === 'calendar_change' ? '🔁' : '✓') + '</button><button type="button" data-rej="' + esc(p.id) + '">✕</button></div></div>';
      });
    } else if (S.tab === 'insights') {
      const now = Date.now();
      const cs = I.detectConflicts(d, now, ctx());
      h += '<h3>Ziddiyyətlər</h3>' + (cs.length ? '' : '<div class="empty">Ziddiyyət yoxdur.</div>');
      cs.slice(0, 20).forEach(c => {
        h += '<div class="conflict' + (c.severity === 'critical' || c.severity === 'high' ? ' bad' : '') + '"><b>' + esc(c.severity) + '</b> ' + esc(c.message) + '<div class="meta">' + esc(c.why) + '</div>' +
          c.solutions.map(s => '<div class="meta">→ ' + esc(s.message) + (s.requires_confirmation ? ' ✋' : '') + '</div>').join('') + '</div>';
      });
      h += '<h3>Prioritetlər</h3>';
      I.rankTasks(d, now, ctx()).slice(0, 7).forEach(x => { h += '<div class="it"><div class="tx"><b>' + esc(x.task.title) + '</b><span class="meta">' + esc(x.p.class) + ' — ' + esc(x.p.explanation) + '</span></div></div>'; });
      const av = I.availability(d, now, P.addDays(P.sod(now), 1), Object.assign(ctx(), { now }));
      h += '<h3>Bu günün boş vaxtı</h3><div class="meta">ciddi iş ' + P.fmtMinutes(av.totals.focus, L) + ' · qısa ' + P.fmtMinutes(av.totals.short, L) + ' · kiçik işlər ' + P.fmtMinutes(av.totals.low_effort, L) + '</div>';
      av.notes.forEach(n => { h += '<div class="meta">ℹ ' + esc(n) + '</div>'; });
      const lr = I.learningReport(d.execution_logs, d.preferences, d.blocks, d.tasks, L);
      const applyCal = (() => { const v = I.prefValue(d.preferences, 'apply_calibration'); return v == null ? true : !!v; })();
      h += '<h3>Öyrənilənlər</h3>' + (lr.lines.length ? lr.lines.map(l => '<div class="meta">• ' + esc(l.text) + '</div>').join('') : '<div class="meta">—</div>');
      const ln = D().learned().notes; Object.keys(ln).forEach(id => { const tk = d.tasks.find(x => x.id === id); h += '<div class="meta">⏱ ' + esc(tk ? tk.title : id) + ': ' + esc(ln[id]) + '</div>'; });
      h += '<label class="row"><span>Planlaşdırarkən öyrənilmiş müddətləri istifadə et</span><input type="checkbox" id="asCal"' + (applyCal ? ' checked' : '') + '></label>' +
        '<button class="btn small" id="asReset" type="button">Öyrənilənləri sıfırla</button>';
      const q = I.evaluatePlan(d, now, ctx());
      h += '<h3>Plan keyfiyyəti</h3><div class="meta">sərt pozuntu ' + q.hard_violations + ' · son tarixlər ' + Math.round(q.deadline_compliance * 100) + '% · parçalar ' + q.fragments + ' · gündəlik maks. ' + P.fmtMinutes(q.max_daily_minutes, L) + '</div>';
    } else if (S.tab === 'import') {
      h += '<div class="card sec"><label>TXT faylı <input type="file" id="asTxt" accept=".txt,text/plain"></label>' +
        '<label>Audio (MP3) <input type="file" id="asAudio" accept="audio/*,.mp3"></label>' +
        '<p class="note">Nitqin tanınması: ' + (S.stt ? (S.stt.available ? esc(S.stt.backend + ' (' + S.stt.model + ')') : 'əlçatmaz — ' + esc(S.stt.detail)) : '…') + '</p>' +
        '<p class="note">Səsli əmrlər üçün söhbət bölməsindəki mikrofon cihazın öz nitq tanımasından istifadə edir.</p></div>';
    } else if (S.tab === 'google') {
      const g = S.google;
      if (!g) h += '<div class="empty">Yüklənir…</div>';
      else if (g.error) h += '<div class="conflict bad">' + esc(g.error) + '</div>';
      else if (!g.configured) h += '<div class="empty">Serverdə Google inteqrasiyası qurulmayıb (CAHANGIR_GOOGLE_CLIENT_ID).</div>';
      else if (!g.connected) {
        h += '<div class="card sec">' + (g.status === 'revoked' ? '<div class="conflict bad">' + esc(g.status_detail) + '</div>' : '') +
          '<label class="row"><span>Cahangir Google Calendar-a yaza bilsin (istəyə bağlı)</span><input type="checkbox" id="asGWrite"></label>' +
          '<button class="btn primary" id="asGConnect" type="button">Google hesabını qoş</button>';
        if (S.auth) h += '<p class="note">İcazə verdikdən sonra brauzer açıla bilməyən səhifəyə keçəcək — ünvan sətrindəki tam URL-i bura yapışdırın:</p><input type="text" id="asGRedirect"><button class="btn primary" id="asGFinish" type="button">Qoşulmanı tamamla</button>';
        h += '</div>';
      } else {
        h += '<div class="card sec"><b>Qoşulub:</b> ' + esc(g.email) + (g.calendar_write ? ' · təqvimə yazma ✓' : ' · yalnız oxuma') +
          '<div class="meta">Calendar: ' + esc(g.mode.calendar) + ' · Gmail: ' + esc(g.mode.gmail) + '</div><h3>Təqvimlər</h3>';
        g.calendars.forEach(c => { h += '<label class="row"><span>' + esc(c.summary) + (c.primary_cal ? ' ★' : '') + '</span><input type="checkbox" data-cal="' + esc(c.calendar_id) + '"' + (c.selected ? ' checked' : '') + '></label>'; });
        h += '<label class="row"><span>Gmail təhlili</span><input type="checkbox" id="asGmail"' + (g.gmail_enabled ? ' checked' : '') + '></label>' +
          '<div class="two"><button class="btn" id="asGSync" type="button">İndi sinxron et</button><button class="btn ghost" id="asGDisc" type="button">Ayır</button></div></div>';
      }
    } else if (S.tab === 'history') {
      const revs = d.plan_revisions.filter(r => !r.deleted).sort((a, b) => b.created_at - a.created_at).slice(0, 30);
      if (!revs.length) h += '<div class="empty">Plan dəyişikliyi yoxdur.</div>';
      revs.forEach(r => { h += '<div class="it"><div class="tx"><b>' + esc(r.summary) + '</b><span class="meta">' + esc(P.fmtWhen(r.created_at, L)) + ' · ' + esc(r.trigger) + (r.reverted ? ' · geri alınıb' : '') + '</span></div>' + (r.reverted ? '' : '<div class="acts"><button type="button" data-undo="' + esc(r.id) + '">↶</button></div>') + '</div>'; });
    }
    body.innerHTML = h;
  }

  function renderPreview(d) {
    const box = $('asPreview'); if (!box) return;
    const pv = S.preview;
    if (!pv) { box.classList.add('hide'); box.innerHTML = ''; return; }
    const byId = Object.fromEntries(d.tasks.map(t => [t.id, t]));
    let h = '<h3>' + esc(pv.title) + '</h3>' + (pv.reasons || []).map(r => '<p class="note">ℹ ' + esc(r) + '</p>').join('');
    pv.plan.remove.forEach(id => { const b = d.blocks.find(x => x.id === id); if (b) h += '<div class="meta">− ' + esc(P.fmtWhen(b.start_at, L)) + ' ' + esc((byId[b.task_id] || {}).title) + '</div>'; });
    pv.plan.add.forEach(b => { h += '<div>+ ' + esc(P.fmtWhen(b.start_at, L)) + '–' + P.fmtClock(b.end_at) + ' ' + esc((byId[b.task_id] || {}).title) + ' <span class="meta">(' + esc(b.reason) + ')</span></div>'; });
    pv.plan.conflicts.forEach(c => { h += '<div class="conflict bad">' + esc(c.message) + '</div>'; });
    h += '<div class="two"><button class="btn ghost" id="asPvNo" type="button">İmtina</button><button class="btn primary" id="asPvYes" type="button">✓ Tətbiq et</button></div>';
    box.innerHTML = h; box.classList.remove('hide');
  }

  /* ---------------- actions ---------------- */
  function ask() {
    S.q = ($('asQ') || {}).value || '';
    if (!S.q.trim()) return;
    S.answer = I.respond(S.q, D().data(), Date.now(), ctx());
    render();
  }
  function runOp() {
    const a = S.answer, op = a.operation, d = D().data();
    if (op.op === 'create') {
      const src = { id: 'src_text_' + I.hashStr(S.q + Date.now()), source_type: 'text', title: S.q.slice(0, 80), content: S.q, status: 'parsed' };
      const ops = I.ingestOps(a.data, src, d.proposals);
      ops.upsert.sources = [src];
      D().applyOps(ops);
      let n = 0;
      a.data.candidates.filter(c => c.auto_ok).forEach(c => {
        const p = (ops.upsert.proposals || []).find(x => x.id === c.proposal_id);
        if (p) { D().applyOps(I.acceptProposalOps(p, {}, Object.assign(ctx(), { now: Date.now() })).ops); n++; }
      });
      toast(n + ' əlavə olundu, ' + (a.data.candidates.length - n) + ' dəqiqləşdirmə gözləyir');
      S.answer = null; S.q = '';
    } else if (op.op === 'apply_plan') {
      S.preview = { title: a.text, plan: op.plan, revision: op.revision };
    } else if (op.op === 'complete_task') {
      const t = d.tasks.find(x => x.id === op.task_id);
      if (t) D().applyOps(I.completeTaskOps(t, d, { now: Date.now() }));
      S.answer = null; S.q = '';
    }
    render();
  }
  function applyPreview() {
    const pv = S.preview, d = D().data();
    D().applyOps(I.planOps(pv.plan, d.tasks, Object.assign(ctx(), { now: Date.now(), blocks: d.blocks, revision: pv.revision })));
    if (pv.proposalId) D().applyOps({ upsert: { proposals: [{ id: pv.proposalId, status: 'accepted' }] }, remove: {} });
    S.preview = null; S.answer = null;
    toast('Hazırdır');
    render();
  }
  function accept(pid, row) {
    const d = D().data(), p = d.proposals.find(x => x.id === pid); if (!p) return;
    if (p.classification === 'calendar_change') {
      const pl = pj(p.payload) || {};
      const r = I.replan({ type: pl.change === 'cancelled' || pl.change === 'deleted' ? 'event_cancelled' : 'event_changed', id: pl.event_id }, d, Date.now(), ctx());
      S.preview = { title: p.excerpt, plan: r.plan, revision: r.revision, reasons: r.reasons, proposalId: p.id };
      return render();
    }
    const ov = {};
    const dl = row && row.querySelector('.pe-dl'), est = row && row.querySelector('.pe-est'), st = row && row.querySelector('.pe-start');
    if (dl && dl.value) ov.deadline = D().fromInput(dl.value);
    if (est && est.value) ov.estimated_minutes = +est.value;
    if (st && st.value) ov.start_at = D().fromInput(st.value);
    const local = I.acceptProposalOps(p, ov, Object.assign(ctx(), { now: Date.now() }));
    if (local.error) return toast(local.error === 'start_at' ? 'Əvvəlcə vaxt əlavə edin.' : 'Ad lazımdır.');
    if (local.needs_server) {
      if (!root.confirm('Mövcud öhdəlik dəyişəcək: ' + p.excerpt + '\nTəsdiq edirsiniz?')) return;
      return safe(async () => { await server('POST', '/api/proposals/' + encodeURIComponent(pid) + '/accept', { confirm: true, overrides: ov }); await root.nativeAsync('syncNow'); });
    }
    D().applyOps(local.ops);
    toast('Hazırdır');
    render();
  }
  function readFile(file, asText) {
    return new Promise((res, rej) => {
      const r = new FileReader();
      r.onload = () => res(r.result); r.onerror = () => rej(r.error);
      if (asText) r.readAsText(file, 'utf-8'); else r.readAsDataURL(file);
    });
  }
  async function importTxt(file) {
    if (file.size > 512 * 1024) throw new Error('Fayl çox böyükdür (maks. 512 KB)');
    const text = await readFile(file, true);
    const b = await server('POST', '/api/ingest/text', { text: String(text), title: file.name, kind: 'txt', filename: file.name });
    finishImport(b);
  }
  async function importAudio(file) {
    if (file.size > 25 * 1024 * 1024) throw new Error('Fayl çox böyükdür (maks. 25 MB)');
    const url = String(await readFile(file, false));
    const r = await root.nativeAsync('ingestAudio', file.name, url.slice(url.indexOf(',') + 1));
    if (r.status >= 400) throw new Error((r.body && r.body.detail && (r.body.detail.message || r.body.detail)) || ('HTTP ' + r.status));
    finishImport(r.body);
  }
  function finishImport(b) {
    const d = D().data();
    const res = I.ingestText(b.text, b.source, d, Date.now(), ctx());
    D().applyOps(I.ingestOps(res, b.source, d.proposals));
    toast(res.candidates.length + ' namizəd Gələnlərə əlavə olundu');
    S.tab = 'inbox';
  }
  async function loadGoogle() {
    try { S.google = await server('GET', '/api/google/status'); } catch (e) { S.google = { error: e.message || String(e) }; }
    render();
  }

  function bind() {
    document.addEventListener('click', ev => {
      const t = ev.target.closest('button, [data-as]'); if (!t || !t.closest('#v-asst')) return;
      if (t.dataset.as) {
        S.tab = t.dataset.as;
        if (S.tab === 'google') loadGoogle();
        if (S.tab === 'import') server('GET', '/api/ingest/stt').then(s => { S.stt = s; render(); }).catch(e => { S.stt = { available: false, detail: e.message }; render(); });
        return render();
      }
      if (t.id === 'asSend') return ask();
      if (t.id === 'asRun') return runOp();
      if (t.id === 'asPvYes') return applyPreview();
      if (t.id === 'asPvNo') { S.preview = null; return render(); }
      if (t.dataset.acc) return accept(t.dataset.acc, t.closest('.it'));
      if (t.dataset.rej) { const p = D().data().proposals.find(x => x.id === t.dataset.rej); if (p) D().applyOps(I.rejectProposalOps(p)); return render(); }
      if (t.dataset.undo) {
        const d = D().data(), rev = d.plan_revisions.find(r => r.id === t.dataset.undo); if (!rev) return;
        const ops = I.undoOps(rev, d.blocks, d.tasks, Object.assign(ctx(), { now: Date.now() }));
        D().applyOps(ops);
        if (ops.skipped && ops.skipped.length) toast(ops.skipped.length + ' üzərində işlənmiş sessiya saxlanıldı');
        return render();
      }
      if (t.id === 'asReset' && root.confirm('Öyrənilənlər sıfırlansın?')) { D().applyOps(I.preferenceOps('learning_reset_at', Date.now())); return render(); }
      if (t.id === 'asGConnect') return safe(async () => { S.auth = await server('POST', '/api/google/connect/start', { calendar_write: !!($('asGWrite') || {}).checked }); root.CahangirBridge.openGoogleConsent(S.auth.auth_url); });
      if (t.id === 'asGFinish') return safe(async () => { await server('POST', '/api/google/connect/finish', { redirect_url: $('asGRedirect').value, state: S.auth.state }); S.auth = null; await loadGoogle(); });
      if (t.id === 'asGSync') return safe(async () => { await server('POST', '/api/google/sync'); await root.nativeAsync('syncNow'); await loadGoogle(); });
      if (t.id === 'asGDisc' && root.confirm('Google hesabı ayrılsın?')) {
        const del = root.confirm('İdxal olunan məlumatlar da silinsin?');
        return safe(async () => { await server('POST', '/api/google/disconnect', { confirm: true, revoke: true, delete_imported: del }); await loadGoogle(); });
      }
    });
    document.addEventListener('change', ev => {
      const t = ev.target; if (!t.closest || !t.closest('#v-asst')) return;
      if (t.id === 'asCal') { D().applyOps(I.preferenceOps('apply_calibration', t.checked)); return render(); }
      if (t.id === 'asTxt' && t.files[0]) return safe(() => importTxt(t.files[0]));
      if (t.id === 'asAudio' && t.files[0]) return safe(() => importAudio(t.files[0]));
      if (t.dataset.cal) return safe(async () => { await server('PUT', '/api/google/calendars/' + encodeURIComponent(t.dataset.cal), { selected: t.checked }); await loadGoogle(); });
      if (t.id === 'asGmail') return safe(async () => { await server('PUT', '/api/google/settings', { gmail_enabled: t.checked }); await loadGoogle(); });
    });
    document.addEventListener('keydown', ev => { if (ev.target && ev.target.id === 'asQ' && ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); ask(); } });
  }

  root.CgAssistant = { render };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => setTimeout(bind, 300)); else setTimeout(bind, 300);
})(typeof window !== 'undefined' ? window : globalThis);
