/* Cahangir Intelligence — task analysis, duration estimation and learning, priorities,
 * availability, conflict detection, targeted rescheduling with undo, text ingestion and
 * request understanding. Deterministic and dependency-free; builds on planner.js (load it
 * first). Shared unchanged by the Android WebView and the Windows app, and runs offline.
 *
 * Nothing here calls an AI service. Every number has a documented rule (see
 * docs/INTELLIGENCE.md) and every result carries an explanation of how it was produced.
 * Inputs are the synchronized entities (tasks, events, plan_blocks, reminders,
 * execution_logs, preferences); outputs are proposals/operations that the UI shows and
 * the user confirms where the interaction policy requires it.
 */
(function (root) {
  'use strict';
  var P = root.CahangirPlanner || (typeof require === 'function' ? require('./planner.js') : null);
  if (!P) throw new Error('planner.js must be loaded before intelligence.js');
  var MIN = P.MIN, HOUR = P.HOUR, DAY = P.DAY;
  var lower = P.lower, sod = P.sod, addDays = P.addDays, fmtWhen = P.fmtWhen, fmtMinutes = P.fmtMinutes, fmtClock = P.fmtClock;

  function T(lang, en, az) { return lang === 'en' ? en : az; }
  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
  function round5(m) { return Math.max(5, Math.round(m / 5) * 5); }
  function num(v) { return v == null || v === '' || isNaN(+v) ? null : +v; }
  function jsonVal(v) { if (v == null || typeof v !== 'string') return v; try { return JSON.parse(v); } catch (e) { return null; } }
  function nowOf(now) { return now instanceof Date ? now.getTime() : (now || Date.now()); }
  function prefsOf(p) { return Object.assign({}, P.DEFAULT_PREFS, INTEL_DEFAULTS, p || {}); }

  var INTEL_DEFAULTS = {
    focusSlotMinutes: 60,        // a free interval this long counts as "suitable for focused work"
    shortSlotMinutes: 25,        // ... this long: "suitable for a short task"
    lowEffortSlotMinutes: 10,    // ... this long: "only low-effort things (a call, an email)"
    sleepStart: '23:00', sleepEnd: '07:00',
    calibrationMinSamples: 3,    // below this, history is reported but not applied
    calibrationPriorWeight: 4,   // shrinkage strength towards "your estimates are right"
    applyCalibration: true,      // schedule with learned durations (stated estimates are never overwritten)
    duplicateSimilarity: 0.6,
    maxAutoMovedBlocks: 3        // a replan moving more sessions than this needs confirmation
  };

  /* ------------------------------------------------------------------ *
   * Text helpers
   * ------------------------------------------------------------------ */
  var STOP = ' a an the my our to of for and in on at by with i we is are be do need have has must should və ilə üçün bu o bir mən biz da də ki ya is var lazımdır ';
  function tokens(s) {
    return lower(s).replace(/[^a-z0-9əıöüşçğ\s]/g, ' ').split(/\s+/).filter(function (w) {
      return w.length > 1 && STOP.indexOf(' ' + w + ' ') < 0;
    }).map(function (w) { return w.length > 5 ? w.slice(0, 5) : w; }); // crude stem: Azerbaijani suffixes
  }
  function similarity(a, b) {
    var A = tokens(a), B = tokens(b);
    if (!A.length || !B.length) return 0;
    var sa = {}, inter = 0, uni = {};
    A.forEach(function (w) { sa[w] = 1; uni[w] = 1; });
    var sb = {};
    B.forEach(function (w) { if (sa[w] && !sb[w]) inter++; sb[w] = 1; uni[w] = 1; });
    return inter / Object.keys(uni).length;
  }
  function hashStr(s) { // FNV-1a, stable across platforms
    var h = 0x811c9dc5; s = String(s);
    for (var i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0; }
    return ('0000000' + h.toString(16)).slice(-8);
  }

  /* ------------------------------------------------------------------ *
   * 1. Task analysis & complexity
   * ------------------------------------------------------------------ */
  // "Nature" of the work from the words used. high = multi-step, thinking-heavy work.
  var NATURE_HIGH = /\b(thesis|dissertation|research|programming|program|code|coding|develop|implement|project|presentation|essay|paper|report|analysis|analyse|analyze|design|exam|study|studying|revise|revision|prepare|preparation|write|writing|proposal|application|debug|algorithm|lab report)\b|dissertasiya|tədqiqat|proqram|layihə|təqdimat|esse|məqalə|hesabat|analiz|dizayn|imtahan|hazırla|yaz(?:maq|ma)|referat|kurs işi|diplom|mühazirə|oxu(?:maq|malı)/;
  var NATURE_LOW = /\b(call|phone|email|e-mail|text|message|buy|pay|send|book|order|pick up|drop off|print|sign|renew|remind|reply|check|submit form)\b|zəng|məktub|mesaj|al(?:maq|malı)|ödə|göndər|sifariş|çap|imzala|yenilə|cavab ver|yoxla/;
  var WEIGHTS = { duration: 0.35, nature: 0.35, difficulty: 0.20, dependencies: 0.10 };

  /**
   * analyzeTask(task, ctx) -> {complexity, level, cognitive_load, focus_required, energy,
   *   uncertainty, splittable, sessions, min_session_minutes, factors, explanation}
   * Complexity is a weighted sum (WEIGHTS) of: duration (log scale, 15 min -> 0, 8 h -> 1),
   * nature of the work (keywords), the user's stated difficulty (1-5) and the number of
   * prerequisites. Without a stated difficulty its weight is redistributed proportionally.
   */
  function analyzeTask(task, ctx) {
    ctx = ctx || {};
    var lang = ctx.lang || 'az', prefs = prefsOf(ctx.prefs);
    var text = (task.title || '') + ' ' + (task.description || '') + ' ' + (task.category || '');
    var lt = lower(text);
    var minutes = num(ctx.minutes != null ? ctx.minutes : task.estimated_minutes);
    var difficulty = num(task.difficulty);
    var deps = P.depsOf(task);
    var f = {};
    f.duration = minutes == null ? null : clamp(Math.log(Math.max(minutes, 15) / 15) / Math.log(32), 0, 1);
    f.nature = NATURE_HIGH.test(lt) ? 1 : NATURE_LOW.test(lt) ? 0.1 : 0.4;
    f.difficulty = difficulty == null ? null : clamp((difficulty - 1) / 4, 0, 1);
    f.dependencies = clamp(deps.length / 3, 0, 1);
    var wsum = 0, sum = 0;
    Object.keys(WEIGHTS).forEach(function (k) { if (f[k] != null) { wsum += WEIGHTS[k]; sum += WEIGHTS[k] * f[k]; } });
    var complexity = wsum ? sum / wsum : 0.4;
    var level = complexity >= 0.66 ? 'high' : complexity >= 0.33 ? 'medium' : 'low';
    var load = (difficulty != null && difficulty >= 4) || task.focus_required == 1 || (f.nature === 1 && (minutes == null || minutes >= 45)) ? 'high'
      : f.nature === 0.1 && (difficulty == null || difficulty <= 2) ? 'low' : 'medium';
    var focus = task.focus_required == 1 || load === 'high';
    // Uncertainty of the duration: unknown estimate = 1; user-stated estimates of long,
    // complex work are less certain than short routine ones.
    var uncertainty = minutes == null ? 1 : clamp((task.estimate_source === 'user' || !task.estimate_source ? 0.15 : 0.3) + 0.35 * complexity + (minutes > 240 ? 0.15 : 0), 0, 1);
    var splittable = !(task.splittable === 0 || task.splittable === '0' || task.splittable === false);
    var minSession = load === 'high' ? Math.max(prefs.minSessionMinutes, 45) : prefs.minSessionMinutes;
    var sessions = minutes == null ? null : (splittable ? Math.max(1, Math.ceil(minutes / prefs.maxSessionMinutes)) : 1);
    var why = [];
    if (minutes == null) why.push(T(lang, 'duration unknown', 'müddət məlum deyil'));
    else why.push(T(lang, 'duration ' + fmtMinutes(minutes, lang), 'müddət ' + fmtMinutes(minutes, lang)));
    why.push(f.nature === 1 ? T(lang, 'multi-step / thinking-heavy kind of work', 'çoxmərhələli, düşüncə tələb edən iş')
      : f.nature === 0.1 ? T(lang, 'routine/administrative kind of work', 'adi/inzibati iş') : T(lang, 'general work', 'ümumi iş'));
    if (difficulty != null) why.push(T(lang, 'you rated difficulty ' + difficulty + '/5', 'çətinlik ' + difficulty + '/5 (sizin qiymətiniz)'));
    if (deps.length) why.push(T(lang, deps.length + ' prerequisite(s)', deps.length + ' ilkin şərt'));
    return {
      complexity: Math.round(complexity * 100) / 100, level: level, cognitive_load: load, energy: load,
      focus_required: focus, uncertainty: Math.round(uncertainty * 100) / 100, splittable: splittable,
      sessions: sessions, min_session_minutes: minSession, factors: f, weights: WEIGHTS,
      explanation: T(lang, 'Complexity ', 'Mürəkkəblik ') + level + ' (' + Math.round(complexity * 100) + '%): ' + why.join('; ')
    };
  }

  /* ---- Decomposition: only for genuinely multi-step work, using fixed templates ---- */
  var TEMPLATES = [
    { key: 'presentation', re: /\b(presentation|slides|talk)\b|təqdimat|slayd/, steps: [
      ['Research the topic', 'Mövzunu araşdırmaq', 0.15], ['Collect reliable sources', 'Etibarlı mənbələri toplamaq', 0.1],
      ['Organise the information', 'Məlumatı strukturlaşdırmaq', 0.1], ['Plan the slide structure', 'Slaydların strukturunu hazırlamaq', 0.1],
      ['Create the slides', 'Slaydları hazırlamaq', 0.25], ['Write speaking notes', 'Danışıq qeydlərini yazmaq', 0.1],
      ['Rehearse', 'Məşq etmək', 0.12], ['Final review', 'Son yoxlama', 0.08]] },
    { key: 'writing', re: /\b(essay|paper|report|thesis|article|dissertation|lab report)\b|esse|məqalə|hesabat|referat|dissertasiya|diplom|kurs işi/, steps: [
      ['Research and collect sources', 'Araşdırma və mənbələr', 0.2], ['Outline', 'Plan (struktur) yazmaq', 0.1],
      ['Write the first draft', 'İlk qaralamanı yazmaq', 0.4], ['Revise and edit', 'Redaktə etmək', 0.2], ['Proofread and format', 'Son oxu və formatlama', 0.1]] },
    { key: 'programming', re: /\b(programming|program|code|coding|implement|app|software|assignment in|algorithm)\b|proqram|kod/, steps: [
      ['Understand the requirements', 'Tələbləri başa düşmək', 0.1], ['Design the solution', 'Həllin dizaynı', 0.15],
      ['Implement', 'Kodlaşdırmaq', 0.45], ['Test and debug', 'Test və xətaların düzəldilməsi', 0.2], ['Clean up and submit', 'Səliqəyə salmaq və təhvil vermək', 0.1]] },
    { key: 'exam', re: /\b(exam|test|midterm|final)\b|imtahan|kollokvium/, steps: [
      ['Gather material and list topics', 'Materialları toplamaq, mövzuları siyahılamaq', 0.1], ['Study the topics', 'Mövzuları öyrənmək', 0.5],
      ['Practice questions', 'Sual/məsələ həll etmək', 0.25], ['Review weak topics', 'Zəif mövzuları təkrar etmək', 0.15]] }
  ];
  /**
   * decompose(task, ctx) -> {applicable, reason, template, subtasks:[{title, estimated_minutes, order}]}
   * Applies only when the work is multi-step (matching template) AND large enough
   * (>= 120 min or complexity high). Simple work is never split into subtasks.
   */
  function decompose(task, ctx) {
    ctx = ctx || {};
    var lang = ctx.lang || 'az';
    var lt = lower((task.title || '') + ' ' + (task.description || ''));
    var tpl = null;
    for (var i = 0; i < TEMPLATES.length; i++) if (TEMPLATES[i].re.test(lt)) { tpl = TEMPLATES[i]; break; }
    var a = analyzeTask(task, ctx);
    var minutes = num(task.estimated_minutes);
    if (!tpl) return { applicable: false, reason: T(lang, 'No known multi-step structure for this kind of task.', 'Bu iş növü üçün məlum mərhələli struktur yoxdur.'), subtasks: [] };
    if ((minutes == null || minutes < 120) && a.level !== 'high')
      return { applicable: false, reason: T(lang, 'Small enough to do as one task.', 'Bir tapşırıq kimi görmək üçün kifayət qədər kiçikdir.'), subtasks: [] };
    var subs = tpl.steps.map(function (s, idx) {
      return { title: (lang === 'en' ? s[0] : s[1]) + ': ' + task.title, order: idx,
        estimated_minutes: minutes == null ? null : round5(minutes * s[2]) };
    });
    if (minutes != null) { // rounding must not change the total the user stated
      var diff = minutes - subs.reduce(function (a, x) { return a + x.estimated_minutes; }, 0);
      var big = subs.slice().sort(function (a, b) { return b.estimated_minutes - a.estimated_minutes; })[0];
      big.estimated_minutes = Math.max(5, big.estimated_minutes + diff);
    }
    return { applicable: true, template: tpl.key, subtasks: subs,
      reason: T(lang, 'Multi-step work (' + tpl.key + ')' + (minutes ? ' of ' + fmtMinutes(minutes, lang) : '') + '; split into ordered steps. Estimates are proportional suggestions — adjust them.',
        'Çoxmərhələli iş (' + tpl.key + ')' + (minutes ? ', ' + fmtMinutes(minutes, lang) : '') + '; ardıcıl addımlara bölündü. Müddətlər təklifdir — düzəldin.') };
  }
  /** Task records for an accepted decomposition: deterministic ids, ordered dependencies,
   *  the parent's deadline. The parent stays open until the user completes it. */
  function subtaskRecords(parent, dec) {
    var prev = null;
    return (dec.subtasks || []).map(function (s) {
      var id = String(parent.id) + '_s' + (s.order + 1);
      var rec = { id: id, title: s.title, description: '', category: parent.category || 'general', priority: parent.priority || 'medium',
        deadline: parent.deadline != null ? parent.deadline : null, estimated_minutes: s.estimated_minutes, status: 'todo',
        parent_id: parent.id, depends_on: prev ? JSON.stringify([prev]) : null, estimate_source: 'suggested',
        source: 'decomposition', source_ref: parent.source_ref || '', splittable: 1, focus_required: parent.focus_required || 0, difficulty: parent.difficulty != null ? parent.difficulty : null };
      prev = id;
      return rec;
    });
  }

  /* ------------------------------------------------------------------ *
   * 2. Duration prediction & learning from execution history
   * ------------------------------------------------------------------ */
  var DEFAULT_SUGGESTION = { low: 20, medium: 60, high: 120 }; // only used as a labelled suggestion

  function median(a) { if (!a.length) return null; var s = a.slice().sort(function (x, y) { return x - y; }), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; }
  function quantile(a, q) {
    if (!a.length) return null;
    var s = a.slice().sort(function (x, y) { return x - y; }), pos = (s.length - 1) * q, lo = Math.floor(pos), hi = Math.ceil(pos);
    return s[lo] + (s[hi] - s[lo]) * (pos - lo);
  }
  function prefValue(preferences, key) {
    var p = (preferences || []).filter(function (x) { return x && !x.deleted && x.key === key; }).sort(function (a, b) { return (b.updated_at || 0) - (a.updated_at || 0); })[0];
    return p ? jsonVal(p.value) : null;
  }

  /**
   * calibrate(logs, opts) -> {categories: {cat: stats}, all: stats, reset_at}
   * stats = {n, ratio, low, high, confidence, applied, outliers}
   * Uses completed records with both an estimate and an actual duration, not excluded by the
   * user and newer than the learning reset. Works on log-ratios r = ln(actual/estimate):
   * outliers beyond 3 scaled MADs are dropped (n >= 5); the mean is shrunk towards 0
   * ("estimates are right") with weight k (Bayesian prior worth k observations) so one
   * unusual day barely moves it; the ratio is capped to [0.5, 3]. A category needs
   * calibrationMinSamples records to be applied, otherwise the pooled estimate is used.
   */
  function calibrate(logs, opts) {
    opts = Object.assign({}, INTEL_DEFAULTS, opts || {});
    var resetAt = opts.resetAt || 0;
    var usable = (logs || []).filter(function (l) {
      return l && !l.deleted && !l.excluded && l.outcome === 'completed' && num(l.estimate_minutes) > 0 && num(l.actual_minutes) > 0 && (l.created_at || 0) >= resetAt;
    });
    function stats(list) {
      var r = list.map(function (l) { return Math.log(l.actual_minutes / l.estimate_minutes); });
      var outliers = 0;
      if (r.length >= 5) {
        var med = median(r), mad = Math.max(0.1, median(r.map(function (x) { return Math.abs(x - med); })) * 1.4826);
        { var kept = r.filter(function (x) { return Math.abs(x - med) <= 3 * mad; }); outliers = r.length - kept.length; r = kept; }
      }
      var n = r.length, k = opts.calibrationPriorWeight;
      if (!n) return { n: 0, ratio: 1, low: 0.8, high: 1.5, confidence: 0, applied: false, outliers: outliers };
      var mean = r.reduce(function (s, x) { return s + x; }, 0) / n;
      var sd = n > 1 ? Math.sqrt(r.reduce(function (s, x) { return s + (x - mean) * (x - mean); }, 0) / (n - 1)) : 0.5;
      var shrunk = (n * mean) / (n + k);
      var ratio = clamp(Math.exp(shrunk), 0.5, 3);
      var low = clamp(Math.exp(Math.min(shrunk, quantile(r, 0.25) * n / (n + k))), 0.4, ratio);
      var high = clamp(Math.exp(Math.max(shrunk, quantile(r, 0.9) * n / (n + k) + (n < 8 ? 0.2 : 0))), ratio, 4);
      var conf = (n / (n + k)) / (1 + sd);
      return { n: n, ratio: Math.round(ratio * 100) / 100, low: Math.round(low * 100) / 100, high: Math.round(high * 100) / 100,
        confidence: Math.round(conf * 100) / 100, sd: Math.round(sd * 100) / 100, applied: n >= opts.calibrationMinSamples, outliers: outliers };
    }
    var byCat = {};
    usable.forEach(function (l) { (byCat[l.category || 'general'] = byCat[l.category || 'general'] || []).push(l); });
    var cats = {};
    Object.keys(byCat).forEach(function (c) { cats[c] = stats(byCat[c]); });
    return { categories: cats, all: stats(usable), reset_at: resetAt, records: usable.length };
  }

  /**
   * estimateDuration(task, calib, ctx) -> {optimistic, likely, pessimistic, recommended,
   *   confidence, method, evidence, stated, explanation}
   * method: 'stated' (user estimate, no usable history), 'history' (user estimate corrected
   * by the category's calibration), 'history_pooled' (pooled calibration), 'default'
   * (no estimate: a labelled suggestion from the task's complexity — still asked about).
   */
  function estimateDuration(task, calib, ctx) {
    ctx = ctx || {};
    var lang = ctx.lang || 'az';
    var stated = num(task.estimated_minutes);
    var a = analyzeTask(task, ctx);
    if (stated == null) {
      var s = DEFAULT_SUGGESTION[a.level];
      return { optimistic: round5(s * 0.5), likely: s, pessimistic: round5(s * 2.5), recommended: null, suggestion: s,
        confidence: 0.15, method: 'default', evidence: [], stated: null,
        explanation: T(lang, 'No estimate given. A ' + a.level + '-complexity task is often around ' + fmtMinutes(s, lang) + ', but this is only a suggestion — please confirm.',
          'Müddət verilməyib. ' + a.level + ' mürəkkəblikli iş adətən ~' + fmtMinutes(s, lang) + ' çəkir, amma bu yalnız təklifdir — təsdiqləyin.') };
    }
    var cat = task.category || 'general';
    var cs = calib && calib.categories && calib.categories[cat];
    var st = cs && cs.applied ? cs : (calib && calib.all && calib.all.applied ? calib.all : null);
    var method = st ? (st === cs ? 'history' : 'history_pooled') : 'stated';
    var spreadLo = 0.85 - 0.2 * a.uncertainty, spreadHi = 1.2 + 0.6 * a.uncertainty;
    var ratio = st ? st.ratio : 1;
    var likely = stated * ratio;
    var optimistic = st ? stated * st.low : stated * spreadLo;
    var pessimistic = st ? stated * st.high : stated * spreadHi;
    var confidence = st ? clamp(0.5 + 0.5 * st.confidence, 0, 0.95) : clamp(0.6 - 0.4 * a.uncertainty, 0.1, 0.6);
    var ev = st ? [{ category: st === cs ? cat : 'all', records: st.n, ratio: st.ratio, outliers_ignored: st.outliers }] : [];
    var expl;
    if (st && Math.abs(ratio - 1) >= 0.05) {
      expl = T(lang, 'You estimated ' + fmtMinutes(stated, lang) + '. Your ' + (st === cs ? cat : '') + ' tasks have taken ' + ratio + '× the estimate (' + st.n + ' records), so ' + fmtMinutes(round5(likely), lang) + ' is more realistic.',
        'Siz ' + fmtMinutes(stated, lang) + ' demisiniz. ' + (st === cs ? cat + ' ' : '') + 'işləriniz adətən təxminin ' + ratio + ' mislini çəkib (' + st.n + ' qeyd), ona görə ' + fmtMinutes(round5(likely), lang) + ' daha realdır.');
    } else if (st) {
      expl = T(lang, 'Your estimates for this kind of task have been accurate (' + st.n + ' records).', 'Bu növ işlər üçün təxminləriniz düzgün çıxıb (' + st.n + ' qeyd).');
    } else {
      var cnt = cs ? cs.n : 0;
      expl = T(lang, 'Using your estimate of ' + fmtMinutes(stated, lang) + (cnt ? ' (only ' + cnt + ' past record(s) — not enough to adjust).' : ' (no history yet).'),
        fmtMinutes(stated, lang) + ' təxmininiz istifadə olunur' + (cnt ? ' (cəmi ' + cnt + ' keçmiş qeyd — düzəliş üçün azdır).' : ' (hələ tarixçə yoxdur).'));
    }
    return { optimistic: round5(optimistic), likely: round5(likely), pessimistic: round5(pessimistic), recommended: round5(likely),
      confidence: Math.round(confidence * 100) / 100, method: method, evidence: ev, stated: stated, explanation: expl };
  }

  /** Durations to schedule with ({taskId: minutes}) and why. Only differs from the stated
   *  estimate when calibration applies and the user has not turned it off. */
  function scheduleDurations(tasks, logs, preferences, ctx) {
    ctx = ctx || {};
    var prefs = prefsOf(ctx.prefs);
    var reset = num(prefValue(preferences, 'learning_reset_at')) || 0;
    var applyPref = prefValue(preferences, 'apply_calibration');
    var apply = applyPref == null ? prefs.applyCalibration : !!applyPref;
    var calib = calibrate(logs, { resetAt: reset });
    var out = {}, notes = {};
    if (!apply) return { durations: out, notes: notes, calibration: calib, applied: false };
    (tasks || []).forEach(function (t) {
      if (!P.isOpenTask(t) || num(t.estimated_minutes) == null) return;
      var e = estimateDuration(t, calib, ctx);
      if (e.method !== 'stated' && e.recommended !== e.stated) { out[t.id] = e.recommended; notes[t.id] = e.explanation; }
    });
    return { durations: out, notes: notes, calibration: calib, applied: true };
  }

  /** Execution record for a finished/missed session. Durations come from the user's
   *  actions (start/stop or "done"), never assumed. */
  function executionRecord(o) {
    var task = o.task || {}, block = o.block || null;
    var planned = block ? Math.round((block.end_at - block.start_at) / MIN) : null;
    var actual = num(o.actual_minutes);
    if (actual == null && o.actual_start != null && o.actual_end != null) actual = Math.round((o.actual_end - o.actual_start) / MIN);
    return {
      id: o.id || ('exe_' + hashStr((task.id || '') + '|' + (block ? block.id : '') + '|' + (o.actual_end || o.now || ''))),
      task_id: task.id || '', block_id: block ? block.id : null, category: task.category || 'general',
      outcome: o.outcome || 'completed', estimate_minutes: num(o.estimate_minutes != null ? o.estimate_minutes : (block ? planned : task.estimated_minutes)),
      planned_minutes: planned, actual_minutes: actual, planned_start: block ? block.start_at : null,
      actual_start: o.actual_start != null ? o.actual_start : null, actual_end: o.actual_end != null ? o.actual_end : null,
      interruptions: o.interruptions || 0, difficulty_reported: num(o.difficulty), delay_reason: o.delay_reason || '', excluded: 0
    };
  }

  /** Human-readable summary of what has been learned, for inspection. */
  function learningReport(logs, preferences, blocks, tasks, lang) {
    var reset = num(prefValue(preferences, 'learning_reset_at')) || 0;
    var calib = calibrate(logs, { resetAt: reset });
    var lines = [];
    Object.keys(calib.categories).sort().forEach(function (c) {
      var s = calib.categories[c];
      lines.push({ category: c, records: s.n, ratio: s.ratio, confidence: s.confidence, applied: s.applied,
        text: s.applied ? T(lang, c + ': tasks take ' + s.ratio + '× your estimate (' + s.n + ' records, confidence ' + Math.round(s.confidence * 100) + '%).',
          c + ': işlər təxminin ' + s.ratio + ' mislini çəkir (' + s.n + ' qeyd, etibarlılıq ' + Math.round(s.confidence * 100) + '%).')
          : T(lang, c + ': ' + s.n + ' record(s) — not enough to adjust estimates yet.', c + ': ' + s.n + ' qeyd — hələ düzəliş üçün kifayət deyil.') });
    });
    // Postponement pattern: share of past sessions skipped/missed, per category.
    var byTask = {}; (tasks || []).forEach(function (t) { byTask[t.id] = t; });
    var post = {};
    (logs || []).forEach(function (l) {
      if (!l || l.deleted || l.excluded || (l.created_at || 0) < reset) return;
      var c = l.category || 'general'; post[c] = post[c] || { total: 0, missed: 0 };
      post[c].total++; if (l.outcome === 'missed' || l.outcome === 'skipped') post[c].missed++;
    });
    var postponed = Object.keys(post).filter(function (c) { return post[c].total >= 3 && post[c].missed / post[c].total >= 0.4; }).map(function (c) {
      return { category: c, rate: Math.round(post[c].missed / post[c].total * 100) / 100, records: post[c].total };
    });
    return { calibration: calib, lines: lines, postponed: postponed, reset_at: reset };
  }

  /* ------------------------------------------------------------------ *
   * 3. Priority & decision engine
   * ------------------------------------------------------------------ */
  var IMPORTANCE = { urgent: 1, high: 0.75, medium: 0.5, low: 0.2 };
  var PRIO_WEIGHTS = { urgency: 0.4, importance: 0.35, blocking: 0.15, quick_win: 0.1 };

  /** Free working minutes between from and to (inside working hours, outside commitments). */
  function capacityMinutes(data, from, to, prefs) {
    if (to <= from) return 0;
    prefs = prefsOf(prefs);
    var occ = P.expandEvents(data.events, from - DAY, to, prefs).filter(function (o) { return !o.event.all_day; });
    var busy = occ.map(function (o) { return P.eventBusy(o, prefs); });
    var free = P.freeIntervals(busy, from, to, prefs);
    var perDay = {};
    free.forEach(function (f) { var d = sod(f.start); perDay[d] = (perDay[d] || 0) + Math.floor((f.end - f.start) / MIN); });
    return Object.keys(perDay).reduce(function (s, d) { return s + Math.min(perDay[d], prefs.maxWorkMinutesPerDay); }, 0);
  }

  /**
   * evaluatePriority(task, data, now, ctx) -> {score, class, hard, components, slack_minutes, explanation}
   * score = Σ PRIO_WEIGHTS·component. Hard facts are reported separately and always rank
   * first: an overdue task or one whose deadline cannot be met with the free time left.
   */
  function evaluatePriority(task, data, now, ctx) {
    ctx = ctx || {};
    var lang = ctx.lang || 'az', nowMs = nowOf(now), prefs = prefsOf(ctx.prefs);
    var minutes = num(ctx.minutes != null ? ctx.minutes : task.estimated_minutes);
    var deps = P.depsOf(task), byId = {};
    (data.tasks || []).forEach(function (t) { byId[t.id] = t; });
    var openDeps = deps.filter(function (d) { return byId[d] && P.isOpenTask(byId[d]); });
    var dependents = (data.tasks || []).filter(function (t) { return P.isOpenTask(t) && P.depsOf(t).indexOf(task.id) >= 0; });
    var comp = { importance: IMPORTANCE[task.priority] != null ? IMPORTANCE[task.priority] : 0.5, urgency: 0, blocking: clamp(dependents.length / 3, 0, 1),
      quick_win: minutes != null && minutes <= 30 ? 1 : 0 };
    var hard = null, slack = null;
    if (task.deadline != null) {
      var hours = (task.deadline - nowMs) / HOUR;
      comp.urgency = hours <= 0 ? 1 : clamp(1 / (1 + hours / 24), 0, 1);
      if (hours <= 0) hard = 'overdue';
      else if (minutes != null) {
        var cap = capacityMinutes(data, nowMs, task.deadline, prefs);
        slack = cap - minutes;
        if (slack < 0) { hard = 'deadline_infeasible'; comp.urgency = 1; }
        else comp.urgency = Math.max(comp.urgency, clamp(1 - slack / Math.max(minutes * 4, 240), 0, 1));
      }
    }
    var score = 0;
    Object.keys(PRIO_WEIGHTS).forEach(function (k) { score += PRIO_WEIGHTS[k] * comp[k]; });
    var cls;
    if (openDeps.length) cls = 'blocked';
    else if (task.priority === 'low' && task.deadline == null) cls = 'optional';
    else if (comp.urgency >= 0.5 && comp.importance >= 0.5) cls = 'urgent_important';
    else if (comp.urgency >= 0.5) cls = 'time_sensitive';
    else if (comp.importance >= 0.75) cls = 'important_not_urgent';
    else cls = 'flexible';
    var why = [];
    if (hard === 'overdue') why.push(T(lang, 'overdue', 'gecikib'));
    if (hard === 'deadline_infeasible') why.push(T(lang, 'not enough free time left before the deadline', 'son tarixə qədər kifayət qədər boş vaxt qalmayıb'));
    if (task.deadline != null && !hard) why.push(T(lang, 'due ' + fmtWhen(task.deadline, lang), 'son tarix ' + fmtWhen(task.deadline, lang)) + (slack != null ? T(lang, ', ' + fmtMinutes(Math.max(0, slack), lang) + ' spare free time', ', ' + fmtMinutes(Math.max(0, slack), lang) + ' ehtiyat boş vaxt') : ''));
    why.push(T(lang, 'priority ' + (task.priority || 'medium'), 'prioritet ' + (task.priority || 'medium')));
    if (dependents.length) why.push(T(lang, dependents.length + ' task(s) wait for it', dependents.length + ' iş bundan asılıdır'));
    if (openDeps.length) why.push(T(lang, 'waits for ' + openDeps.map(function (d) { return byId[d].title; }).join(', '), 'gözləyir: ' + openDeps.map(function (d) { return byId[d].title; }).join(', ')));
    return { task_id: task.id, score: Math.round(score * 1000) / 1000, class: cls, hard: hard, components: comp, weights: PRIO_WEIGHTS, slack_minutes: slack,
      explanation: why.join('; ') };
  }

  /** Open tasks ordered by: hard facts first, then blocked last, then score, then deadline. */
  function rankTasks(data, now, ctx) {
    var list = (data.tasks || []).filter(P.isOpenTask).map(function (t) { return { task: t, p: evaluatePriority(t, data, now, ctx) }; });
    var hardRank = { overdue: 0, deadline_infeasible: 1 };
    list.sort(function (a, b) {
      var ha = a.p.hard ? hardRank[a.p.hard] : 2, hb = b.p.hard ? hardRank[b.p.hard] : 2;
      if (ha !== hb) return ha - hb;
      var ba = a.p.class === 'blocked' ? 1 : 0, bb = b.p.class === 'blocked' ? 1 : 0;
      if (ba !== bb) return ba - bb;
      return b.p.score - a.p.score || (a.task.deadline || 9e15) - (b.task.deadline || 9e15);
    });
    return list;
  }

  /* ------------------------------------------------------------------ *
   * 4. Availability intelligence
   * ------------------------------------------------------------------ */
  /**
   * availability(data, from, to, ctx) -> {segments, totals, notes}
   * Segment kinds: busy (commitment), tentative, transition (preparation/travel/buffer
   * around commitments), planned (scheduled work session), focus / short / low_effort
   * (usable free time by length), fragment (too short to be useful), outside_hours, sleep.
   * Events with unknown length or travel time are flagged as uncertain, never filled in.
   */
  function availability(data, from, to, ctx) {
    ctx = ctx || {};
    var lang = ctx.lang || 'az', prefs = prefsOf(ctx.prefs);
    var occ = P.expandEvents(data.events, from - DAY, to + DAY, prefs).filter(function (o) { return !o.event.all_day; });
    var segs = [], notes = [];
    function seg(kind, s, e, extra) { s = Math.max(s, from); e = Math.min(e, to); if (e > s) segs.push(Object.assign({ kind: kind, start: s, end: e, minutes: Math.round((e - s) / MIN) }, extra || {})); }
    var busy = [];
    occ.forEach(function (o) {
      var b = P.eventBusy(o, prefs);
      var unknownLen = !o.event.end_at;
      var tentative = o.event.status === 'tentative';
      seg(tentative ? 'tentative' : 'busy', o.start, o.end, { title: o.event.title, event_id: o.event.id, uncertain: unknownLen, travel_unknown: !!o.event.location && o.event.travel_minutes == null });
      busy.push({ start: o.start, end: o.end });
      if (b.start < o.start) { seg('transition', b.start, o.start, { title: o.event.title, why: o.event.prep_minutes ? 'prep' : (o.event.travel_minutes ? 'travel' : 'buffer') }); busy.push({ start: b.start, end: o.start }); }
      if (b.end > o.end) { seg('transition', o.end, b.end, { title: o.event.title, why: o.event.travel_minutes ? 'travel' : 'buffer' }); busy.push({ start: o.end, end: b.end }); }
      if (o.end > from && o.start < to) {
        if (unknownLen) notes.push(T(lang, 'Length of "' + o.event.title + '" is unknown; ' + prefs.defaultEventMinutes + ' min assumed.', '"' + o.event.title + '" müddəti məlum deyil; ' + prefs.defaultEventMinutes + ' dəq götürüldü.'));
        if (o.event.location && o.event.travel_minutes == null) notes.push(T(lang, 'Travel time to "' + o.event.location + '" is unknown.', '"' + o.event.location + '" ünvanına yol vaxtı məlum deyil.'));
      }
    });
    (data.blocks || []).forEach(function (b) {
      if (b.deleted || b.status === 'skipped' || b.status === 'done' && b.end_at <= nowOf(ctx.now)) return;
      if (b.end_at <= from || b.start_at >= to) return;
      seg('planned', b.start_at, b.end_at, { block_id: b.id, task_id: b.task_id });
      busy.push({ start: b.start_at, end: b.end_at });
    });
    (ctx.unavailable || []).forEach(function (u) { seg('busy', u.start, u.end, { title: T(lang, 'Unavailable', 'Məşğul') }); busy.push(u); });
    var ds = P.hm(prefs.dayStart), de = P.hm(prefs.dayEnd), ss = P.hm(prefs.sleepStart), se = P.hm(prefs.sleepEnd);
    var merged = P.mergeIntervals(busy);
    for (var day = sod(from); day < to; day = addDays(day, 1)) {
      var ws = P.atTime(day, ds[0], ds[1]), we = P.atTime(day, de[0], de[1]);
      var sleepEndT = P.atTime(day, se[0], se[1]), sleepStartT = P.atTime(day, ss[0], ss[1]);
      seg('sleep', day, Math.min(sleepEndT, ws), {});
      if (sleepEndT < ws) seg('outside_hours', sleepEndT, ws, {});
      if (we < sleepStartT) seg('outside_hours', we, sleepStartT, {});
      seg('sleep', Math.max(sleepStartT, we), addDays(day, 1), {});
      var cur = Math.max(ws, from);
      var dayFree = [];
      merged.forEach(function (x) {
        if (x.end <= cur || x.start >= we) return;
        if (x.start > cur) dayFree.push({ start: cur, end: Math.min(x.start, we) });
        cur = Math.max(cur, x.end);
      });
      if (cur < Math.min(we, to)) dayFree.push({ start: cur, end: Math.min(we, to) });
      dayFree.forEach(function (f) {
        var m = Math.floor((f.end - f.start) / MIN);
        var kind = m >= prefs.focusSlotMinutes ? 'focus' : m >= prefs.shortSlotMinutes ? 'short' : m >= prefs.lowEffortSlotMinutes ? 'low_effort' : 'fragment';
        seg(kind, f.start, f.end, {});
      });
    }
    segs.sort(function (a, b) { return a.start - b.start || a.end - b.end; });
    var totals = { focus: 0, short: 0, low_effort: 0, fragment: 0, usable: 0 };
    segs.forEach(function (s) { if (totals[s.kind] != null) totals[s.kind] += s.minutes; });
    totals.usable = totals.focus + totals.short + totals.low_effort;
    return { from: from, to: to, segments: segs, totals: totals, notes: P.uniq(notes) };
  }

  var USABLE = { focus: 1, short: 1, low_effort: 1 };
  /** "Am I free now?" -> {free, kind, until, current, next, minutes, notes} */
  function availabilityAt(data, at, ctx) {
    ctx = ctx || {};
    var av = availability(data, sod(at), addDays(sod(at), 2), Object.assign({}, ctx, { now: at }));
    var cur = av.segments.filter(function (s) { return s.start <= at && s.end > at; });
    var blocking = cur.filter(function (s) { return !USABLE[s.kind] && s.kind !== 'fragment'; })[0];
    var free = cur.filter(function (s) { return USABLE[s.kind] || s.kind === 'fragment'; })[0];
    var next = av.segments.filter(function (s) { return s.start > at && (s.kind === 'busy' || s.kind === 'tentative' || s.kind === 'planned' || s.kind === 'transition'); })[0];
    if (blocking) return { free: false, kind: blocking.kind, current: blocking, until: blocking.end, next: next || null, minutes: 0, notes: av.notes };
    if (free) return { free: free.kind !== 'fragment', kind: free.kind, current: free, until: free.end, next: next || null, minutes: Math.floor((free.end - at) / MIN), notes: av.notes };
    return { free: false, kind: 'unknown', current: null, until: null, next: next || null, minutes: 0, notes: av.notes };
  }
  /** First interval of at least `minutes` usable time from `from` (before `before`). */
  function findSlot(data, minutes, from, ctx) {
    ctx = ctx || {};
    var to = ctx.before || addDays(sod(from), (ctx.days || 7) + 1);
    var av = availability(data, from, to, ctx);
    for (var i = 0; i < av.segments.length; i++) {
      var s = av.segments[i];
      if (USABLE[s.kind] && s.end - Math.max(s.start, from) >= minutes * MIN) return { start: Math.max(s.start, from), end: Math.max(s.start, from) + minutes * MIN, segment: s };
    }
    return null;
  }

  /* ------------------------------------------------------------------ *
   * 5. Conflict detection
   * ------------------------------------------------------------------ */
  var SEVERITY_ORDER = { critical: 0, high: 1, medium: 2, low: 3 };
  /**
   * detectConflicts(data, now, ctx) -> [{id, type, severity, message, why, affected, solutions:
   *   [{type, message, consequence, requires_confirmation}], requires_confirmation}]
   * Fixed events are never changed automatically: every solution that touches one needs
   * the user's confirmation.
   */
  function detectConflicts(data, now, ctx) {
    ctx = ctx || {};
    var lang = ctx.lang || 'az', prefs = prefsOf(ctx.prefs), nowMs = nowOf(now);
    var horizon = addDays(sod(nowMs), (ctx.days || prefs.horizonDays) + 1);
    var out = [];
    function add(c) { c.id = 'cf_' + hashStr(c.type + '|' + c.affected.join(',') + '|' + (c.at || '')); c.requires_confirmation = c.solutions.some(function (s) { return s.requires_confirmation; }); out.push(c); }
    var tasksById = {}; (data.tasks || []).forEach(function (t) { tasksById[t.id] = t; });
    var occ = P.expandEvents(data.events, nowMs, horizon, prefs).filter(function (o) { return !o.event.all_day; });

    // Events: overlap, insufficient travel or preparation time.
    for (var i = 0; i < occ.length; i++) {
      for (var j = i + 1; j < occ.length; j++) {
        var a = occ[i], b = occ[j];
        if (b.start >= a.end + 6 * HOUR) break;
        if (a.event.id === b.event.id) continue;
        if (P.overlaps(a, b)) {
          var tent = a.event.status === 'tentative' || b.event.status === 'tentative';
          add({ type: 'event_overlap', severity: tent ? 'medium' : 'high', affected: [a.event.id, b.event.id], at: b.start,
            message: T(lang, '"' + a.event.title + '" and "' + b.event.title + '" overlap (' + fmtWhen(b.start, lang) + ').', '"' + a.event.title + '" və "' + b.event.title + '" üst-üstə düşür (' + fmtWhen(b.start, lang) + ').'),
            why: T(lang, 'Both are fixed commitments at the same time.', 'İkisi də eyni vaxtda olan sabit öhdəlikdir.'),
            solutions: [
              { type: 'move_event', target: b.event.id, message: T(lang, 'Reschedule "' + b.event.title + '"', '"' + b.event.title + '" vaxtını dəyişmək'), consequence: T(lang, 'You (or the organiser) must agree a new time.', 'Yeni vaxt razılaşdırılmalıdır.'), requires_confirmation: true },
              { type: 'cancel_event', target: b.event.id, message: T(lang, 'Cancel one of them', 'Birini ləğv etmək'), consequence: T(lang, 'The cancelled commitment is missed.', 'Ləğv olunan öhdəlik buraxılır.'), requires_confirmation: true },
              { type: 'accept', message: T(lang, 'Keep both (e.g. join one partly)', 'Hər ikisini saxlamaq'), consequence: T(lang, 'Free-time calculations treat the whole span as busy.', 'Bütün aralıq məşğul sayılır.'), requires_confirmation: true }] });
          continue;
        }
        if (b.start >= a.end && sod(a.end) === sod(b.start) && b.start - a.end < 3 * HOUR) {
          var gap = Math.round((b.start - a.end) / MIN);
          var locA = lower(a.event.location || ''), locB = lower(b.event.location || '');
          var between = occ.some(function (o) { return o.start >= a.end && o.end <= b.start && o !== a && o !== b; });
          if (between) continue;
          if (b.event.travel_minutes != null && locA && locB && locA !== locB && gap < b.event.travel_minutes) {
            add({ type: 'insufficient_travel', severity: 'high', affected: [a.event.id, b.event.id], at: b.start,
              message: T(lang, 'Only ' + gap + ' min between "' + a.event.title + '" and "' + b.event.title + '", but travel takes ' + b.event.travel_minutes + ' min.', '"' + a.event.title + '" ilə "' + b.event.title + '" arasında ' + gap + ' dəq var, yol isə ' + b.event.travel_minutes + ' dəq çəkir.'),
              why: T(lang, 'Different locations and the travel time you entered is longer than the gap.', 'Fərqli ünvanlar; daxil etdiyiniz yol vaxtı aradakı vaxtdan uzundur.'),
              solutions: [{ type: 'move_event', target: b.event.id, message: T(lang, 'Move the second commitment later', 'İkinci öhdəliyi gecikdirmək'), consequence: T(lang, 'Needs the organiser\'s agreement.', 'Razılıq tələb edir.'), requires_confirmation: true },
                { type: 'leave_early', target: a.event.id, message: T(lang, 'Leave the first one early', 'Birincidən tez çıxmaq'), consequence: T(lang, 'You miss its end.', 'Sonunu buraxırsınız.'), requires_confirmation: true }] });
          } else if (locA && locB && locA !== locB && b.event.travel_minutes == null && gap < 30) {
            add({ type: 'travel_unknown', severity: 'low', affected: [a.event.id, b.event.id], at: b.start,
              message: T(lang, '"' + a.event.title + '" (' + a.event.location + ') is followed ' + gap + ' min later by "' + b.event.title + '" (' + b.event.location + '); travel time is unknown.', '"' + a.event.title + '" (' + a.event.location + ') bitəndən ' + gap + ' dəq sonra "' + b.event.title + '" (' + b.event.location + ') başlayır; yol vaxtı məlum deyil.'),
              why: T(lang, 'Different locations; Cahangir does not guess travel time.', 'Fərqli ünvanlar; Cahangir yol vaxtını təxmin etmir.'),
              solutions: [{ type: 'set_travel', target: b.event.id, message: T(lang, 'Enter the travel time', 'Yol vaxtını daxil etmək'), consequence: T(lang, 'Availability becomes accurate.', 'Boş vaxt hesabı dəqiqləşir.'), requires_confirmation: false }] });
          }
          if (b.event.prep_minutes != null && gap < b.event.prep_minutes) {
            add({ type: 'insufficient_preparation', severity: 'medium', affected: [a.event.id, b.event.id], at: b.start,
              message: T(lang, '"' + b.event.title + '" needs ' + b.event.prep_minutes + ' min preparation but only ' + gap + ' min are free after "' + a.event.title + '".', '"' + b.event.title + '" ' + b.event.prep_minutes + ' dəq hazırlıq tələb edir, "' + a.event.title + '" sonrası isə cəmi ' + gap + ' dəq var.'),
              why: T(lang, 'Preparation time you set does not fit.', 'Təyin etdiyiniz hazırlıq vaxtı sığmır.'),
              solutions: [{ type: 'prepare_earlier', target: b.event.id, message: T(lang, 'Prepare earlier in the day', 'Günün əvvəlində hazırlaşmaq'), consequence: T(lang, 'Uses earlier free time.', 'Daha erkən boş vaxt istifadə olunur.'), requires_confirmation: false }] });
          }
        }
      }
    }

    // Sessions: overlaps with events/other sessions, outside hours, after deadline, dependency order.
    var blocks = (data.blocks || []).filter(function (b) { return b && !b.deleted && b.status !== 'skipped' && b.status !== 'done' && b.end_at > nowMs; });
    var ds = P.hm(prefs.dayStart), de = P.hm(prefs.dayEnd);
    var lastEndByTask = {}, firstStartByTask = {};
    (data.blocks || []).forEach(function (b) {
      if (!b || b.deleted || b.status === 'skipped') return;
      lastEndByTask[b.task_id] = Math.max(lastEndByTask[b.task_id] || 0, b.end_at);
      firstStartByTask[b.task_id] = Math.min(firstStartByTask[b.task_id] || 9e15, b.start_at);
    });
    blocks.forEach(function (b, bi) {
      var t = tasksById[b.task_id]; var title = t ? t.title : b.task_id;
      occ.forEach(function (o) {
        if (P.overlaps({ start: b.start_at, end: b.end_at }, o)) add({ type: 'session_overlaps_event', severity: 'high', affected: [b.id, o.event.id], at: b.start_at,
          message: T(lang, 'Session "' + title + '" (' + fmtWhen(b.start_at, lang) + ') overlaps "' + o.event.title + '".', '"' + title + '" sessiyası (' + fmtWhen(b.start_at, lang) + ') "' + o.event.title + '" ilə üst-üstə düşür.'),
          why: T(lang, 'A fixed commitment occupies that time.', 'O vaxtı sabit öhdəlik tutur.'),
          solutions: [{ type: 'replan', target: b.id, message: T(lang, 'Move the session', 'Sessiyanı köçürmək'), consequence: T(lang, 'Only this session moves.', 'Yalnız bu sessiya köçür.'), requires_confirmation: !!b.locked }] });
      });
      for (var k = bi + 1; k < blocks.length; k++) {
        var c = blocks[k];
        if (P.overlaps({ start: b.start_at, end: b.end_at }, { start: c.start_at, end: c.end_at })) add({ type: 'session_overlap', severity: 'high', affected: [b.id, c.id], at: b.start_at,
          message: T(lang, 'Two work sessions overlap at ' + fmtWhen(Math.max(b.start_at, c.start_at), lang) + '.', fmtWhen(Math.max(b.start_at, c.start_at), lang) + ' iki iş sessiyası üst-üstə düşür.'),
          why: T(lang, 'You can only do one thing at a time.', 'Eyni anda yalnız bir işlə məşğul olmaq olar.'),
          solutions: [{ type: 'replan', target: c.id, message: T(lang, 'Move one session', 'Birini köçürmək'), consequence: T(lang, 'Only the moved session changes.', 'Yalnız köçürülən dəyişir.'), requires_confirmation: !!(b.locked && c.locked) }] });
      }
      var d = sod(b.start_at);
      if (b.start_at < P.atTime(d, ds[0], ds[1]) || b.end_at > P.atTime(d, de[0], de[1]) || sod(b.end_at - 1) !== d)
        add({ type: 'outside_hours', severity: 'medium', affected: [b.id], at: b.start_at,
          message: T(lang, 'Session "' + title + '" is outside your working hours (' + prefs.dayStart + '–' + prefs.dayEnd + ').', '"' + title + '" sessiyası iş saatlarınızdan (' + prefs.dayStart + '–' + prefs.dayEnd + ') kənardadır.'),
          why: T(lang, 'Probably placed manually.', 'Yəqin ki, əl ilə qoyulub.'),
          solutions: [{ type: 'keep', message: T(lang, 'Keep it (you chose it)', 'Saxlamaq'), consequence: '', requires_confirmation: false }, { type: 'replan', target: b.id, message: T(lang, 'Move into working hours', 'İş saatlarına köçürmək'), consequence: '', requires_confirmation: !!b.locked }] });
      if (t && t.deadline != null && b.end_at > t.deadline)
        add({ type: 'session_after_deadline', severity: 'high', affected: [b.id, t.id], at: b.start_at,
          message: T(lang, 'Session for "' + title + '" ends after its deadline (' + fmtWhen(t.deadline, lang) + ').', '"' + title + '" sessiyası son tarixdən (' + fmtWhen(t.deadline, lang) + ') sonra bitir.'),
          why: T(lang, 'Work after the deadline does not help meet it.', 'Son tarixdən sonrakı iş onu çatdırmağa kömək etmir.'),
          solutions: [{ type: 'replan', target: b.id, message: T(lang, 'Move it earlier', 'Daha tezə çəkmək'), consequence: '', requires_confirmation: false }, { type: 'extend_deadline', target: t.id, message: T(lang, 'Change the deadline', 'Son tarixi dəyişmək'), consequence: T(lang, 'Only if the deadline really allows it.', 'Yalnız son tarix həqiqətən imkan verirsə.'), requires_confirmation: true }] });
      if (t) P.depsOf(t).forEach(function (dep) {
        var dt = tasksById[dep];
        if (!dt || !P.isOpenTask(dt)) return;
        if (lastEndByTask[dep] && b.start_at < lastEndByTask[dep] && firstStartByTask[t.id] === b.start_at)
          add({ type: 'dependency_order', severity: 'high', affected: [b.id, dep], at: b.start_at,
            message: T(lang, '"' + title + '" starts before its prerequisite "' + dt.title + '" is finished.', '"' + title + '" ilkin şərti "' + dt.title + '" bitməmiş başlayır.'),
            why: T(lang, 'The task depends on the other one.', 'Bu iş digərindən asılıdır.'),
            solutions: [{ type: 'replan', target: t.id, message: T(lang, 'Re-plan in dependency order', 'Asılılıq ardıcıllığı ilə yenidən planlaşdırmaq'), consequence: '', requires_confirmation: false }] });
      });
    });

    // Impossible deadlines and dependency cycles.
    var parentOf = {}; (data.tasks || []).forEach(function (t) { if (t && !t.deleted && t.parent_id) parentOf[t.parent_id] = 1; });
    (data.tasks || []).filter(P.isOpenTask).forEach(function (t) {
      if (parentOf[t.id]) return;
      var mins = num(t.estimated_minutes);
      if (t.deadline != null && t.deadline > nowMs && mins != null) {
        var plannedDone = (data.blocks || []).filter(function (b) { return !b.deleted && b.task_id === t.id && b.status === 'done'; }).reduce(function (s, b) { return s + Math.round((b.end_at - b.start_at) / MIN); }, 0);
        var need = mins - plannedDone, cap = capacityMinutes(data, nowMs, t.deadline, prefs);
        if (need > cap) add({ type: 'impossible_deadline', severity: 'critical', affected: [t.id], at: t.deadline,
          message: T(lang, '"' + t.title + '" needs ' + fmtMinutes(need, lang) + ' but only ' + fmtMinutes(cap, lang) + ' of free working time remain before ' + fmtWhen(t.deadline, lang) + '.', '"' + t.title + '" ' + fmtMinutes(need, lang) + ' tələb edir, ' + fmtWhen(t.deadline, lang) + ' qədər isə cəmi ' + fmtMinutes(cap, lang) + ' boş iş vaxtı qalıb.'),
          why: T(lang, 'Even with no other work the deadline cannot be met within your working hours.', 'Başqa iş olmasa belə, iş saatlarınız daxilində son tarix çatdırıla bilmir.'),
          solutions: [{ type: 'extend_day', message: T(lang, 'Work longer days', 'Günləri uzatmaq'), consequence: T(lang, 'Less recovery time.', 'İstirahət azalır.'), requires_confirmation: true },
            { type: 'reduce_scope', target: t.id, message: T(lang, 'Reduce the scope / estimate', 'Həcmi/təxmini azaltmaq'), consequence: '', requires_confirmation: true },
            { type: 'extend_deadline', target: t.id, message: T(lang, 'Ask for more time', 'Əlavə vaxt istəmək'), consequence: '', requires_confirmation: true }] });
      }
    });
    var visiting = {}, visited = {}, cyc = {};
    function dfs(id, stack) {
      if (visiting[id]) { stack.slice(stack.indexOf(id)).forEach(function (x) { cyc[x] = 1; }); return; }
      if (visited[id] || !tasksById[id]) return;
      visiting[id] = 1; stack.push(id);
      P.depsOf(tasksById[id]).forEach(function (d) { dfs(d, stack); });
      stack.pop(); visiting[id] = 0; visited[id] = 1;
    }
    (data.tasks || []).filter(P.isOpenTask).forEach(function (t) { dfs(t.id, []); });
    if (Object.keys(cyc).length) add({ type: 'dependency_cycle', severity: 'high', affected: Object.keys(cyc).sort(),
      message: T(lang, 'Circular prerequisites: ' + Object.keys(cyc).map(function (x) { return tasksById[x].title; }).join(' → '), 'Dövri asılılıq: ' + Object.keys(cyc).map(function (x) { return tasksById[x].title; }).join(' → ')),
      why: T(lang, 'None of these can start first.', 'Heç biri birinci başlaya bilmir.'),
      solutions: [{ type: 'edit_dependencies', message: T(lang, 'Remove one prerequisite', 'Bir asılılığı silmək'), consequence: '', requires_confirmation: true }] });

    // Unrealistic workload per day (planned work + commitments).
    var load = {};
    blocks.forEach(function (b) { var d = sod(b.start_at); load[d] = (load[d] || 0) + Math.round((b.end_at - b.start_at) / MIN); });
    Object.keys(load).forEach(function (d) {
      if (load[d] > prefs.maxWorkMinutesPerDay) add({ type: 'overloaded_day', severity: 'medium', affected: ['day_' + d], at: +d,
        message: T(lang, fmtWhen(+d, lang).split(' ').slice(0, 2).join(' ') + ': ' + fmtMinutes(load[d], lang) + ' of planned work (limit ' + fmtMinutes(prefs.maxWorkMinutesPerDay, lang) + ').', fmtWhen(+d, lang).split(' ').slice(0, 2).join(' ') + ': ' + fmtMinutes(load[d], lang) + ' planlı iş (hədd ' + fmtMinutes(prefs.maxWorkMinutesPerDay, lang) + ').'),
        why: T(lang, 'More than a realistic day of work.', 'Real gündəlik həddən çoxdur.'),
        solutions: [{ type: 'lighter_plan', message: T(lang, 'Spread the work over other days', 'İşi başqa günlərə yaymaq'), consequence: '', requires_confirmation: false }] });
    });

    // Possible duplicates (never merged automatically).
    var open = (data.tasks || []).filter(function (t) { return t && !t.deleted && t.status !== 'cancelled'; });
    for (var x = 0; x < open.length; x++) for (var y = x + 1; y < open.length; y++) {
      var A = open[x], B = open[y];
      if (A.parent_id === B.id || B.parent_id === A.id || (A.parent_id && A.parent_id === B.parent_id)) continue;
      var sameDay = A.deadline == null || B.deadline == null || sod(A.deadline) === sod(B.deadline);
      if (sameDay && similarity(A.title, B.title) >= prefs.duplicateSimilarity)
        add({ type: 'possible_duplicate', severity: 'low', affected: [A.id, B.id],
          message: T(lang, '"' + A.title + '" and "' + B.title + '" may be the same task.', '"' + A.title + '" və "' + B.title + '" eyni tapşırıq ola bilər.'),
          why: T(lang, 'Very similar titles and deadlines. Not merged automatically.', 'Adlar və son tarixlər çox oxşardır. Avtomatik birləşdirilmir.'),
          solutions: [{ type: 'merge', message: T(lang, 'Keep one, delete the other', 'Birini saxlayıb digərini silmək'), consequence: '', requires_confirmation: true }, { type: 'keep', message: T(lang, 'They are different', 'Fərqlidirlər'), consequence: '', requires_confirmation: false }] });
    }
    out.sort(function (a, b) { return SEVERITY_ORDER[a.severity] - SEVERITY_ORDER[b.severity] || (a.at || 0) - (b.at || 0); });
    return out;
  }

  /* ------------------------------------------------------------------ *
   * 6. Targeted rescheduling, revisions and undo
   * ------------------------------------------------------------------ */
  /**
   * replan(change, data, now, ctx) -> {plan, affected, revision, requires_confirmation, reasons, summary}
   * change.type: event_added | event_changed | event_cancelled | task_added | task_changed |
   *   task_cancelled | task_done | session_missed | session_overrun | unavailable | release | full
   * Only sessions affected by the change are released for re-planning; every other
   * session is kept exactly as it is.
   */
  function replan(change, data, now, ctx) {
    ctx = ctx || {};
    var lang = ctx.lang || 'az', prefs = prefsOf(ctx.prefs), nowMs = nowOf(now);
    var blocks = (data.blocks || []).filter(function (b) { return b && !b.deleted; });
    var future = blocks.filter(function (b) { return b.end_at > nowMs && b.status !== 'done' && b.status !== 'skipped'; });
    var tasks = (data.tasks || []).slice();
    var events = (data.events || []).slice();
    var release = {}, extraUnavailable = (ctx.unavailable || []).slice(), reasons = [];
    var ids = change.ids || (change.id ? [change.id] : []);
    function dependentsOf(id, acc) {
      acc = acc || {};
      tasks.forEach(function (t) { if (P.depsOf(t).indexOf(id) >= 0 && !acc[t.id]) { acc[t.id] = 1; dependentsOf(t.id, acc); } });
      return acc;
    }
    function releaseTask(id) { future.forEach(function (b) { if (b.task_id === id && !b.locked) release[b.id] = 1; }); }
    var blocksOut = blocks;
    switch (change.type) {
      case 'event_added': case 'event_changed': case 'unavailable': {
        var span = [];
        if (change.type === 'unavailable') { span = [{ start: change.start, end: change.end }]; extraUnavailable.push({ start: change.start, end: change.end }); }
        else P.expandEvents(events.filter(function (e) { return ids.indexOf(e.id) >= 0; }), nowMs - DAY, addDays(sod(nowMs), prefs.horizonDays + 1), prefs)
          .forEach(function (o) { span.push(P.eventBusy(o, prefs)); });
        future.forEach(function (b) {
          if (!b.locked && span.some(function (s) { return P.overlaps({ start: b.start_at, end: b.end_at + prefs.breakMinutes * MIN }, s); })) release[b.id] = 1;
        });
        reasons.push(T(lang, 'Sessions that now clash are moved; everything else stays.', 'Toqquşan sessiyalar köçürülür; qalanları dəyişmir.'));
        break;
      }
      case 'event_cancelled':
        reasons.push(T(lang, 'The cancelled commitment frees time; existing sessions are kept (nothing has to move).', 'Ləğv olunan öhdəlik vaxt boşaldır; mövcud sessiyalar saxlanılır.'));
        break;
      case 'release':
        reasons.push(T(lang, 'Only the sessions you chose are moved.', 'Yalnız seçdiyiniz sessiyalar köçürülür.'));
        break;
      case 'task_added':
        reasons.push(T(lang, 'Only the new task is placed into free time.', 'Yalnız yeni tapşırıq boş vaxta yerləşdirilir.'));
        break;
      case 'task_changed':
        ids.forEach(function (id) { releaseTask(id); Object.keys(dependentsOf(id)).forEach(releaseTask); });
        reasons.push(T(lang, 'Sessions of the changed task and of tasks depending on it are re-planned.', 'Dəyişən tapşırığın və ondan asılı işlərin sessiyaları yenidən planlaşdırılır.'));
        break;
      case 'task_cancelled': case 'task_done':
        reasons.push(T(lang, 'Its remaining sessions are removed.', 'Qalan sessiyaları silinir.'));
        break;
      case 'session_missed': {
        blocksOut = blocks.map(function (b) { return ids.indexOf(b.id) >= 0 ? Object.assign({}, b, { status: 'skipped' }) : b; });
        reasons.push(T(lang, 'The missed time is re-planned for the same task; other sessions stay.', 'Buraxılan vaxt eyni tapşırıq üçün yenidən planlaşdırılır; digərləri dəyişmir.'));
        break;
      }
      case 'session_overrun': {
        // change: {ids:[blockId], actual_end, extra_minutes (additional work still needed)}
        var b0 = blocks.filter(function (b) { return ids.indexOf(b.id) >= 0; })[0];
        if (b0 && change.actual_end) {
          var overrunSpan = { start: b0.end_at, end: change.actual_end + prefs.breakMinutes * MIN };
          future.forEach(function (b) { if (b.id !== b0.id && !b.locked && P.overlaps({ start: b.start_at, end: b.end_at }, overrunSpan)) release[b.id] = 1; });
          blocksOut = blocks.map(function (b) { return b.id === b0.id ? Object.assign({}, b, { status: 'done', end_at: change.actual_end }) : b; });
          if (change.extra_minutes) tasks = tasks.map(function (t) {
            if (t.id !== b0.task_id) return t;
            var done = blocksOut.filter(function (b) { return b.task_id === t.id && b.status === 'done'; }).reduce(function (s, b) { return s + Math.round((b.end_at - b.start_at) / MIN); }, 0);
            var futureMins = future.filter(function (b) { return b.task_id === t.id && b.id !== b0.id; }).reduce(function (s, b) { return s + Math.round((b.end_at - b.start_at) / MIN); }, 0);
            return Object.assign({}, t, { estimated_minutes: Math.max(t.estimated_minutes || 0, done + futureMins + change.extra_minutes) });
          });
        }
        reasons.push(T(lang, 'The overrun pushed into following sessions; only those move.', 'Uzanma sonrakı sessiyalara keçdi; yalnız onlar köçür.'));
        break;
      }
      default:
        future.forEach(function (b) { if (!b.locked) release[b.id] = 1; });
        reasons.push(T(lang, 'Full re-plan of unpinned future sessions.', 'Sabitlənməmiş gələcək sessiyaların tam yenidən planı.'));
    }
    var dur = ctx.durations || {};
    var plan = P.schedule({ tasks: tasks, events: events, blocks: blocksOut, now: nowMs, prefs: prefs, lang: lang,
      release: Object.keys(release).concat(ctx.release || []), allowLate: ctx.allowLate || [], boost: ctx.boost || [], durations: dur, unavailable: extraUnavailable });
    var byId = {}; blocks.forEach(function (b) { byId[b.id] = b; });
    // Re-adding a released block at the same time is not a change.
    var removedSet = {}; plan.remove.forEach(function (id) { removedSet[id] = 1; });
    plan.add = plan.add.filter(function (b) {
      var old = byId[b.id];
      if (old && removedSet[b.id] && old.start_at === b.start_at && old.end_at === b.end_at) { delete removedSet[b.id]; return false; }
      return true;
    });
    plan.remove = Object.keys(removedSet);
    var updated = [];
    if (change.type === 'session_missed' || change.type === 'session_overrun')
      blocksOut.forEach(function (b) { var o = byId[b.id]; if (o && (o.status !== b.status || o.end_at !== b.end_at)) updated.push({ before: o, after: b }); });
    var removedBlocks = plan.remove.map(function (id) { return byId[id]; }).filter(Boolean);
    var deadlineRisk = plan.conflicts.filter(function (c) { return c.type === 'deadline_at_risk' || c.type === 'block_overlaps_event'; });
    var movedSoon = removedBlocks.filter(function (b) { return b.start_at - nowMs < DAY; });
    var needsConfirm = deadlineRisk.length > 0 || removedBlocks.length > prefs.maxAutoMovedBlocks || removedBlocks.some(function (b) { return b.locked; });
    var why = [];
    if (deadlineRisk.length) why.push(T(lang, 'a deadline is at risk', 'son tarix risk altındadır'));
    if (removedBlocks.length > prefs.maxAutoMovedBlocks) why.push(T(lang, removedBlocks.length + ' sessions would move', removedBlocks.length + ' sessiya köçəcək'));
    var summary = T(lang, removedBlocks.length + ' session(s) moved/removed, ' + plan.add.length + ' added.', removedBlocks.length + ' sessiya köçürülür/silinir, ' + plan.add.length + ' əlavə olunur.') + (movedSoon.length ? T(lang, ' ' + movedSoon.length + ' within the next 24 h.', ' ' + movedSoon.length + ' növbəti 24 saatda.') : '');
    var revision = { id: 'rev_' + hashStr(change.type + '|' + ids.join(',') + '|' + nowMs + '|' + plan.add.map(function (b) { return b.id; }).join(',')),
      trigger: change.type + (ids.length ? ':' + ids.join(',') : ''), summary: summary, reverted: 0,
      changes: JSON.stringify({ added: plan.add, removed: removedBlocks, updated: updated }) };
    return { plan: plan, released: Object.keys(release), revision: revision, requires_confirmation: needsConfirm, confirmation_reasons: why, reasons: reasons, summary: summary,
      updated_blocks: updated.map(function (u) { return u.after; }) };
  }

  /** Operations that undo a revision: delete what it added (unless already worked on),
   *  restore what it removed, revert status changes. Returns {deletes, upserts, skipped}. */
  function undoRevision(revision, currentBlocks) {
    var ch = jsonVal(revision.changes) || {};
    var cur = {}; (currentBlocks || []).forEach(function (b) { cur[b.id] = b; });
    var deletes = [], upserts = [], skipped = [];
    (ch.added || []).forEach(function (b) {
      var c = cur[b.id];
      if (!c || c.deleted) return;
      if (c.status === 'done' || c.locked && !b.locked) skipped.push({ id: b.id, reason: 'modified_after_plan' }); else deletes.push(b.id);
    });
    (ch.removed || []).forEach(function (b) { if (b) upserts.push(Object.assign({}, b, { deleted: 0 })); });
    (ch.updated || []).forEach(function (u) { if (u && u.before) upserts.push(Object.assign({}, u.before, { deleted: 0 })); });
    return { deletes: deletes, upserts: upserts, skipped: skipped };
  }

  /* ------------------------------------------------------------------ *
   * 7. Text ingestion (typed text, TXT files, voice transcripts)
   * ------------------------------------------------------------------ */
  var VAGUE_INTENT = /\b(maybe|perhaps|might|if i have time|a bit|a little|some time|probably)\b|bəlkə|bir az|vaxt olsa|vaxtım olsa|ola bilər|gərək ki|işləyərəm|baxaram|edərəm/;
  /**
   * ingestText(text, source, existing, now, ctx) -> {candidates, questions, notes, lang}
   * candidate: {kind: task|event|intention, item, confidence, ambiguity:[...],
   *   duplicate_of, match: exact|possible|null, fingerprint, auto_ok, source_excerpt}
   * Never commits anything; the caller stores candidates as proposals or asks the user.
   */
  function ingestText(text, source, existing, now, ctx) {
    ctx = ctx || {};
    var nowMs = nowOf(now), prefs = prefsOf(ctx.prefs);
    var clean = String(text || '').replace(/\r\n?/g, '\n').replace(/^﻿/, '').replace(/^[ \t]*(?:[-*•·]|\d{1,2}[.)])[ \t]+/gm, '').slice(0, 100000);
    var parsed = P.parse(clean, nowMs, { lang: ctx.lang });
    var lang = parsed.lang;
    existing = existing || {};
    var cands = [];
    function fp(kind, title, when) { return hashStr(kind + '|' + tokens(title).sort().join(' ') + '|' + (when != null ? sod(when) : '')); }
    function dupCheck(kind, item) {
      var best = null, bestSim = 0;
      if (kind === 'event') (existing.events || []).forEach(function (e) {
        if (e.deleted || e.status === 'cancelled') return;
        var sim = similarity(item.title, e.title);
        if (Math.abs((e.start_at || 0) - item.start_at) <= 30 * MIN && sim > bestSim) { best = e; bestSim = sim; }
      });
      else (existing.tasks || []).forEach(function (t) {
        if (t.deleted || t.status === 'cancelled') return;
        var sim = similarity(item.title, t.title);
        var sameDay = item.deadline == null || t.deadline == null || sod(item.deadline) === sod(t.deadline);
        if (sameDay && sim > bestSim) { best = t; bestSim = sim; }
      });
      if (!best) return null;
      if (bestSim >= 0.99) return { id: best.id, match: 'exact', similarity: 1 };
      if (bestSim >= (kind === 'event' ? 0.4 : prefs.duplicateSimilarity)) return { id: best.id, match: 'possible', similarity: Math.round(bestSim * 100) / 100 };
      return null;
    }
    var qByIdx = {};
    parsed.questions.forEach(function (q) { var k = q.item + ':' + q.index; (qByIdx[k] = qByIdx[k] || []).push(q); });
    parsed.tasks.forEach(function (t, i) {
      var amb = [], conf = 0.9;
      var qs = qByIdx['task:' + i] || [];
      if (qs.some(function (q) { return q.kind === 'deadline'; })) { amb.push('vague_date'); conf -= 0.35; }
      if (t.estimated_minutes == null) { amb.push('missing_duration'); conf -= 0.1; }
      if (t.deadline != null && t.deadline < nowMs) { amb.push('past_deadline'); conf -= 0.3; }
      if (parsed.notes.some(function (n) { return n.indexOf(t.deadline_text || '\u0000') >= 0; })) { amb.push('assumed_date'); conf -= 0.2; }
      if (t.title.length < 4) { amb.push('unclear_title'); conf -= 0.3; }
      var kind = 'task';
      if (VAGUE_INTENT.test(lower(t.source_text || '')) && t.deadline == null) { kind = 'intention'; amb.push('vague_intention'); conf -= 0.3; t.priority = 'low'; }
      if (t.deadline == null && kind === 'task') amb.push('no_deadline');
      var dup = dupCheck('task', t);
      if (dup) { amb.push(dup.match === 'exact' ? 'duplicate' : 'possible_duplicate'); conf -= dup.match === 'exact' ? 0.5 : 0.2; }
      cands.push({ kind: kind, item: t, confidence: Math.round(clamp(conf, 0.05, 0.95) * 100) / 100, ambiguity: amb, duplicate_of: dup ? dup.id : null, match: dup ? dup.match : null,
        fingerprint: fp(kind, t.title, t.deadline), source_excerpt: t.source_text, questions: qs.map(function (q) { return q.text; }) });
    });
    parsed.events.forEach(function (e, i) {
      var amb = [], conf = 0.9;
      var qs = qByIdx['event:' + i] || [];
      if (e.duration_minutes == null) { amb.push('missing_duration'); conf -= 0.1; }
      if (e.start_at < nowMs) { amb.push('past_time'); conf -= 0.4; }
      var dup = dupCheck('event', e);
      if (dup) { amb.push(dup.match === 'exact' ? 'duplicate' : 'possible_duplicate'); conf -= dup.match === 'exact' ? 0.5 : 0.2; }
      cands.push({ kind: 'event', item: e, confidence: Math.round(clamp(conf, 0.05, 0.95) * 100) / 100, ambiguity: amb, duplicate_of: dup ? dup.id : null, match: dup ? dup.match : null,
        fingerprint: fp('event', e.title, e.start_at), source_excerpt: e.source_text, questions: qs.map(function (q) { return q.text; }) });
    });
    // Auto-commit policy: only clear, non-duplicate items. Missing duration of an event is
    // acceptable (a default is used for free-time calculations and asked about).
    var BLOCKING = { vague_date: 1, past_deadline: 1, past_time: 1, assumed_date: 1, unclear_title: 1, vague_intention: 1, duplicate: 1, possible_duplicate: 1 };
    cands.forEach(function (c) { c.auto_ok = c.confidence >= 0.75 && !c.ambiguity.some(function (a) { return BLOCKING[a]; }); });
    // Same item twice in one input (e.g. repeated line) -> keep the first.
    var seen = {};
    cands = cands.filter(function (c) { if (seen[c.fingerprint]) return false; seen[c.fingerprint] = 1; return true; });
    var sourceId = source && source.id ? source.id : null;
    cands.forEach(function (c, i) { c.proposal_id = 'prp_' + (sourceId ? hashStr(sourceId) : hashStr(clean)) + '_' + c.fingerprint; c.index = i; });
    return { candidates: cands, questions: parsed.questions, notes: parsed.notes, lang: lang };
  }

  /** Proposal records (synced entity) for candidates that need confirmation. */
  function proposalRecords(result, source) {
    return result.candidates.map(function (c) {
      return { id: c.proposal_id, kind: c.kind === 'intention' ? 'task' : c.kind, status: 'pending', payload: JSON.stringify(c.item),
        source_id: source && source.id || '', source_type: source && source.source_type || 'text', source_ref: source && source.external_ref || '',
        excerpt: String(c.source_excerpt || '').slice(0, 4000), confidence: c.confidence, classification: c.kind,
        match_kind: c.match === 'exact' ? 'duplicate' : c.match === 'possible' ? 'uncertain' : 'new', match_entity_id: c.duplicate_of,
        reasons: JSON.stringify({ ambiguity: c.ambiguity, questions: c.questions }), fingerprint: c.fingerprint };
    });
  }

  /* ------------------------------------------------------------------ *
   * 8. Request understanding (orchestrator front door)
   * ------------------------------------------------------------------ */
  var INTENTS = [
    ['availability_now', /\b(am i free|are you free|free right now|free now|busy now)\b|(bu saat|indi|hazırda)\s+(boşam|məşğulam|boş vaxtım)/],
    ['can_fit', /\b(can i (?:do|fit)|do i have time for|room for (?:a )?new|is there time for)\b|(?:\d+|bir|yarım|on beş|iyirmi|otuz|qırx)\s*(?:dəqiqəlik|saatlıq)\s+(?:iş|tapşırıq).*(?:bilərəm|olar|varmı)|yeni tapşırıq üçün (?:yer|vaxt)/],
    ['availability_week', /\b(free time this week|how much free time)\b|bu həftə.*(?:boş vaxt|nə qədər boş)/],
    ['availability_day', /\bwhen am i free\b|nə vaxt boşam|(?:sabah|bu gün|cümə|şənbə|bazar).*boş vaxtım/],
    ['most_important', /\b(most important|top priority|what first)\b|ən vacib|birinci nə(?:yi)? etməli/],
    ['week_deliverables', /\b(due this week|what do i (?:have to )?deliver|deadlines this week)\b|bu həftə nələr? (?:çatdırmalı|təhvil|bitirməli)|bu həftənin son tarixləri/],
    ['agenda_tomorrow', /\b(tomorrow'?s plan|plan for tomorrow|what.*tomorrow)\b|sabahkı plan|sabah nə etməli/],
    ['agenda_today', /\b(what should i do today|today'?s plan|plan for today|my day)\b|bu gün nə etməli|bugünkü plan|bu günün planı/],
    ['lighter_plan', /\b(lighter plan|easier day|less work today|lighter day)\b|(?:daha )?yüngül plan|bu gün az iş/],
    ['reschedule', /\b(move|reschedule|postpone|push back)\b|başqa vaxta keçir|təxirə sal|keçir(?:t)?\b|ertələ/],
    ['complete', /\b(i finished|i'?m done with|mark .* (?:as )?done|completed)\b|bitirdim|tamamladım|hazırdır|oldu$/]
  ];
  function classifyIntent(text) {
    var t = lower(text).trim();
    if (!t) return { intent: 'empty' };
    for (var i = 0; i < INTENTS.length; i++) if (INTENTS[i][1].test(t)) return { intent: INTENTS[i][0] };
    if (/\?\s*$/.test(t)) return { intent: 'question' };
    return { intent: 'add' };
  }
  function findTaskByText(text, tasks) {
    var best = null, bs = 0;
    (tasks || []).filter(P.isOpenTask).forEach(function (t) { var s = similarity(text, t.title); if (s > bs) { bs = s; best = t; } });
    return bs >= 0.25 ? { task: best, similarity: bs } : null;
  }

  /**
   * respond(text, data, now, ctx) -> {intent, text, items?, operation?, requires_confirmation, question?}
   * Answers come from the stored plan (data), so what is said always matches what is shown.
   * Operations are structured and validated; the UI executes them (after confirmation when
   * requires_confirmation is true). Nothing is executed here.
   */
  function respond(text, data, now, ctx) {
    ctx = ctx || {};
    var nowMs = nowOf(now), prefs = prefsOf(ctx.prefs);
    var lang = ctx.lang || (/[əıöüşçğ]/i.test(text) ? 'az' : 'en');
    var c = Object.assign({}, ctx, { lang: lang, prefs: prefs, now: nowMs });
    var it = classifyIntent(text).intent;
    var t = lower(text);
    function agenda(day) {
      var a = P.dayAgenda(data, day, prefs);
      var lines = a.items.filter(function (x) { return x.type !== 'reminder' || !x.done; }).map(function (x) {
        var when = x.type === 'deadline' ? T(lang, 'due ', 'son tarix ') + fmtClock(x.start) : fmtClock(x.start) + (x.end > x.start ? '–' + fmtClock(x.end) : '');
        return when + ' ' + x.title + (x.type === 'block' && x.status === 'done' ? ' ✓' : '');
      });
      return { a: a, lines: lines };
    }
    switch (it) {
      case 'availability_now': {
        var r = availabilityAt(data, nowMs, c);
        var msg = r.free ? T(lang, 'Yes, you are free until ' + fmtClock(r.until) + ' (' + fmtMinutes(r.minutes, lang) + ', ' + r.kind.replace('_', ' ') + ' slot).', 'Bəli, ' + fmtClock(r.until) + '-dək boşsunuz (' + fmtMinutes(r.minutes, lang) + ').')
          : r.current && r.current.title ? T(lang, 'No — "' + r.current.title + '" (' + r.kind + ') until ' + fmtClock(r.until) + '.', 'Xeyr — "' + r.current.title + '" ' + fmtClock(r.until) + '-dək.')
          : r.kind === 'planned' ? T(lang, 'You have a planned work session until ' + fmtClock(r.until) + '.', fmtClock(r.until) + '-dək planlı iş sessiyanız var.')
          : T(lang, 'This is outside your working hours.', 'Bu, iş saatlarınızdan kənardır.');
        return { intent: it, text: msg + (r.notes.length ? ' ' + r.notes.join(' ') : ''), data: r, requires_confirmation: false };
      }
      case 'availability_day': {
        var d = /sabah|tomorrow/.test(t) ? addDays(sod(nowMs), 1) : sod(nowMs);
        var from = Math.max(d, nowMs);
        var av = availability(data, from, addDays(d, 1), c);
        var free = av.segments.filter(function (s) { return USABLE[s.kind]; });
        var msg2 = free.length ? free.map(function (s) { return fmtClock(s.start) + '–' + fmtClock(s.end) + ' (' + T(lang, s.kind === 'focus' ? 'good for focused work' : s.kind === 'short' ? 'short tasks' : 'only small things', s.kind === 'focus' ? 'ciddi iş üçün' : s.kind === 'short' ? 'qısa işlər üçün' : 'yalnız kiçik işlər') + ')'; }).join('; ')
          : T(lang, 'No usable free time.', 'İstifadə edilə bilən boş vaxt yoxdur.');
        return { intent: it, text: msg2 + (av.notes.length ? ' ' + av.notes.join(' ') : ''), data: av, requires_confirmation: false };
      }
      case 'availability_week': {
        var ws = Math.max(nowMs, P.startOfWeek(nowMs)), we = addDays(P.startOfWeek(nowMs), 7);
        var aw = availability(data, ws, we, c);
        return { intent: it, text: T(lang, 'Rest of this week: ' + fmtMinutes(aw.totals.usable, lang) + ' usable free time (' + fmtMinutes(aw.totals.focus, lang) + ' in blocks of an hour or more).',
          'Bu həftənin qalanı: ' + fmtMinutes(aw.totals.usable, lang) + ' istifadə edilə bilən boş vaxt (' + fmtMinutes(aw.totals.focus, lang) + ' bir saatdan uzun bloklarda).') + (aw.notes.length ? ' ' + aw.notes.join(' ') : ''), data: aw, requires_confirmation: false };
      }
      case 'can_fit': {
        var dm = P.findDuration(text);
        var mins = dm ? dm.minutes : null;
        if (mins == null) return { intent: it, text: T(lang, 'How long would the new task take?', 'Yeni iş nə qədər vaxt aparacaq?'), question: 'duration', requires_confirmation: false };
        var nowR = availabilityAt(data, nowMs, c);
        var today = /\bnow\b|indi|bu saat/.test(t);
        if (today) return { intent: it, text: nowR.free && nowR.minutes >= mins ? T(lang, 'Yes — ' + fmtMinutes(nowR.minutes, lang) + ' free until ' + fmtClock(nowR.until) + '.', 'Bəli — ' + fmtClock(nowR.until) + '-dək ' + fmtMinutes(nowR.minutes, lang) + ' boş vaxt var.')
          : T(lang, 'Not now.', 'İndi yox.') + (function () { var s = findSlot(data, mins, nowMs, c); return s ? T(lang, ' Next ' + fmtMinutes(mins, lang) + ' slot: ' + fmtWhen(s.start, lang) + '.', ' Növbəti ' + fmtMinutes(mins, lang) + ' boşluq: ' + fmtWhen(s.start, lang) + '.') : ''; })(), data: nowR, requires_confirmation: false };
        var slot = findSlot(data, mins, nowMs, Object.assign({}, c, { before: addDays(sod(nowMs), 1) }));
        return { intent: it, text: slot ? T(lang, 'Yes: ' + fmtClock(slot.start) + '–' + fmtClock(slot.end) + ' today.', 'Bəli: bu gün ' + fmtClock(slot.start) + '–' + fmtClock(slot.end) + '.') : T(lang, 'There is no ' + fmtMinutes(mins, lang) + ' free slot left today.', 'Bu gün ' + fmtMinutes(mins, lang) + ' boş yer qalmayıb.'), data: slot, requires_confirmation: false };
      }
      case 'most_important': {
        var ranked = rankTasks(data, nowMs, c);
        if (!ranked.length) return { intent: it, text: T(lang, 'You have no open tasks.', 'Açıq tapşırığınız yoxdur.'), requires_confirmation: false };
        var top = ranked[0];
        return { intent: it, text: T(lang, 'Most important: "' + top.task.title + '" — ' + top.p.explanation + '.', 'Ən vacib: "' + top.task.title + '" — ' + top.p.explanation + '.'),
          items: ranked.slice(0, 5).map(function (x) { return { task_id: x.task.id, title: x.task.title, class: x.p.class, score: x.p.score, why: x.p.explanation }; }), requires_confirmation: false };
      }
      case 'week_deliverables': {
        var wEnd = addDays(P.startOfWeek(nowMs), 7);
        var due = P.upcomingDeadlines(data.tasks, nowMs, Math.ceil((wEnd - nowMs) / DAY)).filter(function (x) { return x.deadline < wEnd; });
        var od = P.overdueTasks(data.tasks, nowMs);
        var lines = due.map(function (x) { return fmtWhen(x.deadline, lang) + ' — ' + x.title; });
        return { intent: it, text: (lines.length ? lines.join('\n') : T(lang, 'No deadlines this week.', 'Bu həftə son tarix yoxdur.')) + (od.length ? '\n' + T(lang, 'Overdue: ', 'Gecikmiş: ') + od.map(function (x) { return x.title; }).join(', ') : ''), items: due, requires_confirmation: false };
      }
      case 'agenda_today': case 'agenda_tomorrow': {
        var day = it === 'agenda_tomorrow' ? addDays(sod(nowMs), 1) : sod(nowMs);
        var ag = agenda(day);
        return { intent: it, text: ag.lines.length ? ag.lines.join('\n') + '\n' + T(lang, 'Free: ', 'Boş: ') + fmtMinutes(ag.a.free_minutes, lang) : T(lang, 'Nothing planned.', 'Heç nə planlaşdırılmayıb.'), data: ag.a, requires_confirmation: false };
      }
      case 'lighter_plan': {
        var light = lighterPlan(data, nowMs, c);
        return { intent: it, text: light.summary, operation: { op: 'apply_plan', plan: light.plan, revision: light.revision }, requires_confirmation: true };
      }
      case 'reschedule': {
        var m = findTaskByText(text.replace(/başqa vaxta keçir|təxirə sal|ertələ|reschedule|postpone|move|push back/gi, ''), data.tasks);
        if (!m) return { intent: it, text: T(lang, 'Which task should I move?', 'Hansı tapşırığı köçürüm?'), question: 'which_task', requires_confirmation: false };
        var rp = replan({ type: 'task_changed', ids: [m.task.id] }, data, nowMs, Object.assign({}, c, { release: (data.blocks || []).filter(function (b) { return b.task_id === m.task.id && !b.locked && b.end_at > nowMs && b.start_at < addDays(sod(nowMs), 1); }).map(function (b) { return b.id; }),
          unavailable: [{ start: nowMs, end: addDays(sod(nowMs), 1) }] }));
        return { intent: it, text: T(lang, 'Move "' + m.task.title + '" off today: ', '"' + m.task.title + '" bu gündən köçürülsün: ') + rp.summary, operation: { op: 'apply_plan', plan: rp.plan, revision: rp.revision, task_id: m.task.id }, requires_confirmation: true };
      }
      case 'complete': {
        var mc = findTaskByText(text.replace(/bitirdim|tamamladım|hazırdır|i finished|i'?m done with|completed|mark|as done|done/gi, ''), data.tasks);
        if (!mc) return { intent: it, text: T(lang, 'Which task did you finish?', 'Hansı tapşırığı bitirdiniz?'), question: 'which_task', requires_confirmation: false };
        return { intent: it, text: T(lang, 'Mark "' + mc.task.title + '" as done?', '"' + mc.task.title + '" tamamlandı kimi qeyd edilsin?'), operation: { op: 'complete_task', task_id: mc.task.id }, requires_confirmation: mc.similarity < 0.6 };
      }
      case 'add': {
        var ing = ingestText(text, { id: null, source_type: 'text' }, data, nowMs, c);
        var clear = ing.candidates.filter(function (x) { return x.auto_ok; });
        var unclear = ing.candidates.filter(function (x) { return !x.auto_ok; });
        if (!ing.candidates.length) return { intent: 'unknown', text: T(lang, 'I did not recognise a task or commitment. Could you say it differently?', 'Tapşırıq və ya öhdəlik tanımadım. Başqa cür yaza bilərsiniz?'), requires_confirmation: false };
        var q = unclear.length ? (unclear[0].questions[0] || describeAmbiguity(unclear[0], lang)) : (ing.questions[0] ? ing.questions[0].text : null);
        return { intent: it, text: T(lang, clear.length + ' clear item(s)' + (unclear.length ? ', ' + unclear.length + ' need(s) checking' : '') + '.', clear.length + ' aydın' + (unclear.length ? ', ' + unclear.length + ' dəqiqləşdirilməli' : '') + ' qeyd.'),
          operation: { op: 'create', candidates: ing.candidates }, question: q, requires_confirmation: unclear.length > 0, data: ing };
      }
      default:
        return { intent: it, text: T(lang, 'I can answer questions about your plan and availability, or add tasks and commitments.', 'Planınız və boş vaxtınız barədə suallara cavab verə, tapşırıq və öhdəlik əlavə edə bilərəm.'), requires_confirmation: false };
    }
  }
  function describeAmbiguity(c, lang) {
    var a = c.ambiguity;
    var title = c.item.title;
    if (a.indexOf('duplicate') >= 0 || a.indexOf('possible_duplicate') >= 0) return T(lang, '"' + title + '" looks like something you already have. Add it anyway?', '"' + title + '" artıq mövcud olana oxşayır. Yenə də əlavə edilsin?');
    if (a.indexOf('vague_intention') >= 0) return T(lang, '"' + title + '" sounds like an intention rather than a commitment. Should I add it as an optional task?', '"' + title + '" öhdəlikdən çox niyyət kimi səslənir. İstəyə bağlı tapşırıq kimi əlavə edim?');
    if (a.indexOf('past_deadline') >= 0 || a.indexOf('past_time') >= 0) return T(lang, 'The date for "' + title + '" is in the past. Which date did you mean?', '"' + title + '" üçün tarix keçmişdədir. Hansı tarixi nəzərdə tutursunuz?');
    if (a.indexOf('assumed_date') >= 0) return T(lang, 'Which exact day is "' + title + '" due?', '"' + title + '" dəqiq hansı gün olmalıdır?');
    return T(lang, 'Please check "' + title + '".', '"' + title + '" yoxlayın.');
  }

  /** A lighter plan for today: caps today's work at 60% of what is planned, deferring
   *  sessions of tasks whose deadlines allow it. Needs confirmation. */
  function lighterPlan(data, now, ctx) {
    var nowMs = nowOf(now), lang = ctx.lang || 'az', prefs = prefsOf(ctx.prefs);
    var d1 = addDays(sod(nowMs), 1);
    var tasksById = {}; (data.tasks || []).forEach(function (t) { tasksById[t.id] = t; });
    var today = (data.blocks || []).filter(function (b) { return !b.deleted && b.status !== 'done' && b.status !== 'skipped' && b.start_at >= nowMs && b.start_at < d1 && !b.locked; });
    var plannedMins = today.reduce(function (s, b) { return s + Math.round((b.end_at - b.start_at) / MIN); }, 0);
    var target = Math.round(plannedMins * 0.6), kept = 0, release = [];
    today.sort(function (a, b) {
      var ta = tasksById[a.task_id] || {}, tb = tasksById[b.task_id] || {};
      return (ta.deadline || 9e15) - (tb.deadline || 9e15) || (IMPORTANCE[tb.priority] || 0.5) - (IMPORTANCE[ta.priority] || 0.5);
    }).forEach(function (b) {
      var t = tasksById[b.task_id] || {};
      var mins = Math.round((b.end_at - b.start_at) / MIN);
      var mustToday = t.deadline != null && t.deadline < addDays(d1, 1);
      if (mustToday || kept + mins <= target) kept += mins; else release.push(b.id);
    });
    var chosen = replan({ type: 'release' }, data, nowMs, Object.assign({}, ctx, { release: release, unavailable: [{ start: nowMs, end: d1 }] }));
    return { plan: chosen.plan, revision: chosen.revision, released: release,
      summary: release.length ? T(lang, 'Lighter day: ' + release.length + ' session(s) moved to later days (' + fmtMinutes(plannedMins - kept, lang) + '); sessions needed for deadlines stay.', 'Yüngül gün: ' + release.length + ' sessiya sonrakı günlərə köçürülür (' + fmtMinutes(plannedMins - kept, lang) + '); son tarix üçün lazım olanlar qalır.')
        : T(lang, 'Today is already light or everything planned is needed for deadlines.', 'Bu gün artıq yüngüldür və ya planlananların hamısı son tarixlər üçün lazımdır.') };
  }

  /* ------------------------------------------------------------------ *
   * 9. Plan quality metrics
   * ------------------------------------------------------------------ */
  /** Measurable plan quality: hard violations must be 0. */
  function evaluatePlan(data, now, ctx) {
    ctx = ctx || {};
    var prefs = prefsOf(ctx.prefs), nowMs = nowOf(now);
    var conflicts = detectConflicts(data, nowMs, Object.assign({}, ctx, { prefs: prefs }));
    var HARD = { session_overlaps_event: 1, session_overlap: 1, session_after_deadline: 1, dependency_order: 1 };
    var tasksById = {}; (data.tasks || []).forEach(function (t) { tasksById[t.id] = t; });
    var blocks = (data.blocks || []).filter(function (b) { return !b.deleted && b.status !== 'skipped'; });
    var perTask = {}, perDay = {}, switches = {};
    blocks.slice().sort(function (a, b) { return a.start_at - b.start_at; }).forEach(function (b, i, arr) {
      perTask[b.task_id] = (perTask[b.task_id] || 0) + 1;
      var d = sod(b.start_at); perDay[d] = (perDay[d] || 0) + Math.round((b.end_at - b.start_at) / MIN);
      if (i && sod(arr[i - 1].start_at) === d && arr[i - 1].task_id !== b.task_id) switches[d] = (switches[d] || 0) + 1;
    });
    var withDl = (data.tasks || []).filter(function (t) { return P.isOpenTask(t) && t.deadline != null && t.estimated_minutes; });
    var met = withDl.filter(function (t) {
      var mins = blocks.filter(function (b) { return b.task_id === t.id && b.end_at <= t.deadline; }).reduce(function (s, b) { return s + Math.round((b.end_at - b.start_at) / MIN); }, 0);
      return mins >= t.estimated_minutes;
    });
    // Fragments: sessions shorter than the minimum useful length, for tasks that are not
    // themselves that short (a 10-minute task in one 10-minute session is fine).
    var short = blocks.filter(function (b) {
      var t = tasksById[b.task_id];
      return (b.end_at - b.start_at) / MIN < prefs.minSessionMinutes && !(t && t.estimated_minutes != null && t.estimated_minutes <= prefs.minSessionMinutes);
    }).length;
    var days = Object.keys(perDay);
    return {
      hard_violations: conflicts.filter(function (c) { return HARD[c.type]; }).length,
      conflicts_by_type: conflicts.reduce(function (m, c) { m[c.type] = (m[c.type] || 0) + 1; return m; }, {}),
      deadline_compliance: withDl.length ? Math.round(met.length / withDl.length * 100) / 100 : 1,
      sessions_per_task: Object.keys(perTask).length ? Math.round(blocks.length / Object.keys(perTask).length * 100) / 100 : 0,
      fragments: short,
      max_daily_minutes: days.length ? Math.max.apply(null, days.map(function (d) { return perDay[d]; })) : 0,
      context_switches_per_day: days.length ? Math.round(Object.keys(switches).reduce(function (s, d) { return s + switches[d]; }, 0) / days.length * 100) / 100 : 0
    };
  }


  /* ------------------------------------------------------------------ *
   * 10. Operation builders (shared by both apps; storage-agnostic)
   * Every user action becomes {upsert: {entity: [rows]}, remove: {entity: [ids]}}; the
   * app applies it to its local store (which then syncs). Keeping this here means the
   * Windows and Android apps cannot drift apart in what an action does.
   * ------------------------------------------------------------------ */
  function newOps() { return { upsert: {}, remove: {} }; }
  function up(ops, entity, row) { (ops.upsert[entity] = ops.upsert[entity] || []).push(row); return ops; }
  function rm(ops, entity, id) { (ops.remove[entity] = ops.remove[entity] || []).push(id); return ops; }
  function safeId(s) { return String(s).replace(/[^A-Za-z0-9_-]/g, ''); }

  /** Accepting a plan: blocks + reminders + a revision record (for undo). */
  function planOps(plan, tasks, ctx) {
    ctx = ctx || {};
    var prefs = prefsOf(ctx.prefs), lang = ctx.lang || 'az', nowMs = nowOf(ctx.now);
    var byId = {}; (tasks || []).forEach(function (t) { byId[t.id] = t; });
    var ops = newOps();
    var removedBlocks = (ctx.blocks || []).filter(function (b) { return plan.remove.indexOf(b.id) >= 0; });
    plan.remove.forEach(function (id) { rm(ops, 'plan_blocks', id); rm(ops, 'reminders', 'rem_blk_' + safeId(id)); });
    var touched = {};
    plan.add.forEach(function (b) {
      up(ops, 'plan_blocks', b);
      var r = P.blockReminder(b, byId[b.task_id], prefs, lang);
      if (r.due > nowMs) up(ops, 'reminders', r);
      touched[b.task_id] = 1;
    });
    Object.keys(touched).forEach(function (id) { if (byId[id]) P.deadlineReminders(byId[id], nowMs, prefs, lang).forEach(function (r) { up(ops, 'reminders', r); }); });
    var rev = ctx.revision || { id: 'rev_' + hashStr('plan|' + nowMs + '|' + plan.add.map(function (b) { return b.id; }).join(',')), trigger: 'plan', reverted: 0,
      summary: T(lang, plan.add.length + ' session(s) planned, ' + plan.remove.length + ' moved/removed.', plan.add.length + ' sessiya planlaşdırıldı, ' + plan.remove.length + ' köçürüldü/silindi.'),
      changes: JSON.stringify({ added: plan.add, removed: removedBlocks, updated: [] }) };
    if (plan.add.length || plan.remove.length || (ctx.updated_blocks || []).length) {
      (ctx.updated_blocks || []).forEach(function (b) { up(ops, 'plan_blocks', b); });
      up(ops, 'plan_revisions', rev);
    }
    return ops;
  }

  /** Undo a revision (see undoRevision) including reminders of restored sessions. */
  function undoOps(revision, blocks, tasks, ctx) {
    ctx = ctx || {};
    var prefs = prefsOf(ctx.prefs), lang = ctx.lang || 'az', nowMs = nowOf(ctx.now);
    var byId = {}; (tasks || []).forEach(function (t) { byId[t.id] = t; });
    var u = undoRevision(revision, blocks);
    var ops = newOps();
    u.deletes.forEach(function (id) { rm(ops, 'plan_blocks', id); rm(ops, 'reminders', 'rem_blk_' + safeId(id)); });
    u.upserts.forEach(function (b) {
      up(ops, 'plan_blocks', b);
      var r = P.blockReminder(b, byId[b.task_id], prefs, lang);
      if (b.status !== 'done' && b.status !== 'skipped' && r.due > nowMs) up(ops, 'reminders', r);
    });
    up(ops, 'plan_revisions', { id: revision.id, reverted: 1 });
    ops.skipped = u.skipped;
    return ops;
  }

  /** A work session was done: marks it and records how long it really took. */
  function completeSessionOps(block, task, o) {
    o = o || {};
    var ops = newOps(), nowMs = nowOf(o.now);
    var actualEnd = o.actual_end != null ? o.actual_end : null, actualStart = o.actual_start != null ? o.actual_start : null;
    up(ops, 'plan_blocks', { id: block.id, status: 'done' });
    rm(ops, 'reminders', 'rem_blk_' + safeId(block.id));
    // Duration is recorded only if the user said it (minutes, or start/stop). Otherwise
    // the record is kept for completion statistics but not used for duration learning.
    var rec = executionRecord({ task: task, block: block, outcome: o.outcome || 'completed', actual_minutes: o.actual_minutes,
      actual_start: actualStart, actual_end: actualEnd, interruptions: o.interruptions, difficulty: o.difficulty, delay_reason: o.delay_reason, now: nowMs });
    up(ops, 'execution_logs', rec);
    return ops;
  }
  function missSessionOps(block, task, o) {
    o = o || {};
    var ops = newOps();
    up(ops, 'plan_blocks', { id: block.id, status: 'skipped' });
    rm(ops, 'reminders', 'rem_blk_' + safeId(block.id));
    up(ops, 'execution_logs', executionRecord({ task: task, block: block, outcome: 'missed', delay_reason: o.reason || '', now: nowOf(o.now) }));
    return ops;
  }
  /** Completing a task: status, its reminders done, its future sessions removed. */
  function completeTaskOps(task, data, o) {
    o = o || {};
    var nowMs = nowOf(o.now), ops = newOps();
    up(ops, 'tasks', { id: task.id, status: 'done', completed_at: nowMs });
    (data.reminders || []).forEach(function (r) { if (r.task_id === task.id && !r.done && !r.deleted) up(ops, 'reminders', { id: r.id, done: 1 }); });
    (data.blocks || []).forEach(function (b) { if (b.task_id === task.id && !b.deleted && b.status !== 'done' && b.start_at > nowMs && !b.locked) { rm(ops, 'plan_blocks', b.id); rm(ops, 'reminders', 'rem_blk_' + safeId(b.id)); } });
    if (o.actual_minutes != null) up(ops, 'execution_logs', executionRecord({ task: task, outcome: 'completed', actual_minutes: o.actual_minutes, estimate_minutes: task.estimated_minutes, now: nowMs }));
    return ops;
  }

  /** New proposals from an ingestion result (existing proposals are never reset). */
  function ingestOps(result, source, existingProposals) {
    var have = {}; (existingProposals || []).forEach(function (p) { have[p.id] = 1; have['fp:' + p.fingerprint] = 1; });
    var ops = newOps();
    if (source && source.id) up(ops, 'sources', { id: source.id, status: 'parsed', detail: result.candidates.length + ' candidate(s)' });
    proposalRecords(result, source).forEach(function (p) { if (!have[p.id] && !have['fp:' + p.fingerprint]) up(ops, 'proposals', p); });
    return ops;
  }

  /** Accepting a task/event proposal locally (deterministic ids: accepting the same
   *  proposal on two devices yields one item). Changes to existing commitments and
   *  Gmail cancellations go through the server (needs_server). */
  function acceptProposalOps(proposal, overrides, ctx) {
    ctx = ctx || {};
    var prefs = prefsOf(ctx.prefs), lang = ctx.lang || 'az', nowMs = nowOf(ctx.now);
    var payload = Object.assign({}, jsonVal(proposal.payload) || {}, overrides || {});
    var ops = newOps();
    if (proposal.kind !== 'task' && proposal.kind !== 'event') return { needs_server: true, ops: ops };
    var src = { source: proposal.source_type || 'text', source_ref: proposal.source_ref || proposal.source_id || '', confidence: proposal.confidence };
    var id;
    if (proposal.kind === 'task') {
      if (!String(payload.title || '').trim()) return { error: 'title', ops: ops };
      id = 'tsk_' + hashStr(proposal.id) + hashStr('t' + proposal.id);
      var t = Object.assign({ id: id, title: payload.title, description: payload.description || '', category: payload.category || 'general', priority: payload.priority || 'medium',
        deadline: payload.deadline != null ? payload.deadline : null, estimated_minutes: payload.estimated_minutes != null ? payload.estimated_minutes : null, status: 'todo' }, src);
      up(ops, 'tasks', t);
      P.deadlineReminders(t, nowMs, prefs, lang).forEach(function (r) { up(ops, 'reminders', r); });
    } else {
      if (!payload.start_at) return { error: 'start_at', ops: ops };
      id = 'evt_' + hashStr(proposal.id) + hashStr('e' + proposal.id);
      var end = payload.end_at || (payload.duration_minutes ? payload.start_at + payload.duration_minutes * MIN : null);
      var e = Object.assign({ id: id, title: payload.title, start_at: payload.start_at, end_at: end, all_day: payload.all_day || 0, location: payload.location || '',
        recurrence: payload.recurrence ? (typeof payload.recurrence === 'string' ? payload.recurrence : JSON.stringify(payload.recurrence)) : null,
        confirmed: 1, status: 'confirmed', ical_uid: payload.ical_uid || '' }, src);
      up(ops, 'events', e);
      P.eventReminders(e, nowMs, prefs, lang).forEach(function (r) { up(ops, 'reminders', r); });
    }
    up(ops, 'proposals', { id: proposal.id, status: 'accepted', resolved_entity_id: id });
    return { ops: ops, entity_id: id };
  }
  function rejectProposalOps(proposal) { return up(newOps(), 'proposals', { id: proposal.id, status: 'rejected' }); }

  /** Inspectable, resettable learning: preference rows. */
  function preferenceOps(key, value) { return up(newOps(), 'preferences', { id: 'prf_' + safeId(key), key: key, value: JSON.stringify(value) }); }

  var api = {
    planOps: planOps, undoOps: undoOps, completeSessionOps: completeSessionOps, missSessionOps: missSessionOps, completeTaskOps: completeTaskOps,
    ingestOps: ingestOps, acceptProposalOps: acceptProposalOps, rejectProposalOps: rejectProposalOps, preferenceOps: preferenceOps,
    INTEL_DEFAULTS: INTEL_DEFAULTS, WEIGHTS: WEIGHTS, PRIO_WEIGHTS: PRIO_WEIGHTS,
    analyzeTask: analyzeTask, decompose: decompose, subtaskRecords: subtaskRecords,
    calibrate: calibrate, estimateDuration: estimateDuration, scheduleDurations: scheduleDurations, executionRecord: executionRecord, learningReport: learningReport,
    evaluatePriority: evaluatePriority, rankTasks: rankTasks, capacityMinutes: capacityMinutes,
    availability: availability, availabilityAt: availabilityAt, findSlot: findSlot,
    detectConflicts: detectConflicts, replan: replan, undoRevision: undoRevision, lighterPlan: lighterPlan,
    ingestText: ingestText, proposalRecords: proposalRecords, classifyIntent: classifyIntent, respond: respond, describeAmbiguity: describeAmbiguity,
    evaluatePlan: evaluatePlan, similarity: similarity, hashStr: hashStr, prefValue: prefValue
  };
  root.CahangirIntelligence = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
