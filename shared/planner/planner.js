/* Cahangir Planner — shared, dependency-free planning engine.
 *
 * Used unchanged by the Android WebView UI and the Windows (Tauri/React) UI, so task
 * understanding and scheduling behave identically on every device and work offline.
 * The canonical copy lives in shared/planner/planner.js; scripts/sync-shared.sh copies
 * it into the Android assets and a test fails if the copies ever differ.
 *
 * Entity shapes match the synchronized database columns:
 *   task  {id,title,description,category,priority,deadline,estimated_minutes,status,completed_at}
 *   event {id,title,start_at,end_at,all_day,recurrence,confirmed,
 *          time_behavior,participation,valid_from,valid_until,exceptions}   (schema 6, all optional)
 *   block {id,task_id,start_at,end_at,status,locked,reason}
 * All times are epoch milliseconds; calendar arithmetic uses the device's local zone.
 */
(function (root) {
  'use strict';

  var MIN = 60000, HOUR = 3600000, DAY = 86400000;

  var DEFAULT_PREFS = {
    dayStart: '08:00',        // earliest time work may be scheduled
    dayEnd: '22:00',          // latest end of scheduled work
    workDays: [0, 1, 2, 3, 4, 5, 6],
    breakMinutes: 10,         // gap kept after every work session
    maxSessionMinutes: 90,    // long tasks are split into sessions of at most this
    minSessionMinutes: 25,    // never create a fragment shorter than this (unless it finishes the task)
    maxTaskMinutesPerDay: 180,
    horizonDays: 14,
    eventBufferMinutes: 10,   // travel/transition buffer around fixed commitments
    defaultEventMinutes: 60,  // used for availability when an event's length is unknown
    granularityMinutes: 15,
    deadlineReminderHours: [24, 2],
    blockReminderMinutes: 10,
    eventReminderMinutes: 15,
    // Optional (off by default so schedule() behaves as before; plan() turns them on):
    reservePercent: 0,        // keep this share of each day's free working time unplanned (flexibility)
    maxDeepMinutesInRow: 0,   // after this much demanding work in a row, take a long break (0 = off)
    longBreakMinutes: 20,
    peakStart: null,          // 'HH:MM': demanding work prefers this window on its day (energy)
    peakEnd: null,
    orderBy: 'deadline'       // 'deadline' (classic) or 'score' (explainable priority score, see priorityScore)
  };

  var PRIORITY_WEIGHT = { urgent: 3, high: 2, medium: 1, low: 0 };
  var PRIORITY_SHIFT_MS = { urgent: 3 * DAY, high: DAY, medium: 0, low: -DAY };

  /* ------------------------------------------------------------------ *
   * Small helpers
   * ------------------------------------------------------------------ */
  // 'I' maps to 'i' (not Azerbaijani dotless 'ı') so English input like "I have" matches.
  function lower(s) { return String(s || '').replace(/İ/g, 'i').toLowerCase(); }
  function lowerEn(s) { return String(s || '').toLowerCase(); }
  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function sod(ms) { var d = new Date(ms); d.setHours(0, 0, 0, 0); return d.getTime(); }
  function addDays(ms, n) { var d = new Date(ms); d.setDate(d.getDate() + n); return d.getTime(); }
  function atTime(dayMs, h, m) { var d = new Date(dayMs); d.setHours(h, m || 0, 0, 0); return d.getTime(); }
  function hm(str) { var p = String(str).split(':'); return [parseInt(p[0], 10) || 0, parseInt(p[1], 10) || 0]; }
  function ceilTo(ms, minutes) { var g = minutes * MIN; return Math.ceil(ms / g) * g; }
  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
  // Azerbaijani casing is spelled out instead of using toLocaleUpperCase('az'): engines without
  // full locale data (Rhino on Android) would turn 'i' into 'I' instead of 'İ'.
  function upperFirst(ch, lang) {
    if (lang === 'az') { if (ch === 'i') return 'İ'; if (ch === 'ı') return 'I'; }
    return ch.toUpperCase();
  }
  function cap(s, lang) { s = String(s || '').trim(); return s ? upperFirst(s.charAt(0), lang) + s.slice(1) : s; }
  function uniq(arr) { var seen = {}; return arr.filter(function (x) { if (seen[x]) return false; seen[x] = 1; return true; }); }
  function fmtClock(ms) { var d = new Date(ms); return pad(d.getHours()) + ':' + pad(d.getMinutes()); }
  var WD_EN = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  var WD_AZ = ['Bazar', 'B.e.', 'Ç.a.', 'Çərş.', 'C.a.', 'Cümə', 'Şənbə'];
  function fmtWhen(ms, lang) {
    var d = new Date(ms);
    return (lang === 'en' ? WD_EN : WD_AZ)[d.getDay()] + ' ' + d.getDate() + '.' + pad(d.getMonth() + 1) + ' ' + fmtClock(ms);
  }
  function fmtMinutes(m, lang) {
    var h = Math.floor(m / 60), r = m % 60;
    if (lang === 'en') return (h ? h + ' h' : '') + (h && r ? ' ' : '') + (r ? r + ' min' : '') || '0 min';
    return (h ? h + ' saat' : '') + (h && r ? ' ' : '') + (r ? r + ' dəq' : '') || '0 dəq';
  }

  function parseRepeat(rep) {
    if (!rep) return null;
    if (typeof rep === 'object') return rep;
    try { return JSON.parse(rep); } catch (e) { return null; }
  }

  /** Next occurrence of a repeating reminder strictly after nowMs (same semantics as
   *  nlp.js / Kotlin / Rust implementations). */
  function nextDue(due, repeat, nowMs) {
    repeat = parseRepeat(repeat);
    if (!repeat || due == null) return null;
    var d = new Date(due), guard = 0;
    if (repeat.type === 'yearly') {
      // Same month/day/time every year in local time; 29 Feb falls on 28 Feb in other years (birthdays, anniversaries).
      var o = new Date(due), k = 0, y;
      do {
        k++; y = o.getFullYear() + k;
        var last = new Date(y, o.getMonth() + 1, 0).getDate();
        d = new Date(y, o.getMonth(), Math.min(o.getDate(), last), o.getHours(), o.getMinutes(), o.getSeconds(), o.getMilliseconds());
      } while (d.getTime() <= nowMs && k < 1000);
      return d.getTime();
    }
    do {
      if (repeat.type === 'daily') d.setDate(d.getDate() + 1);
      else if (repeat.type === 'weekly') d.setDate(d.getDate() + 7);
      else if (repeat.type === 'interval') d = new Date(d.getTime() + Math.max(60000, repeat.ms || 60000));
      else return null;
      guard++;
    } while (d.getTime() <= nowMs && guard < 100000);
    return d.getTime();
  }

  /* ------------------------------------------------------------------ *
   * Natural-language understanding (English + Azerbaijani), rule based
   * ------------------------------------------------------------------ */
  var NUM_WORDS = {
    one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8, nine: 9, ten: 10, eleven: 11, twelve: 12,
    fifteen: 15, twenty: 20, thirty: 30, forty: 40, 'forty-five': 45, fortyfive: 45, sixty: 60, ninety: 90,
    a: 1, an: 1, bir: 1, iki: 2, 'üç': 3, 'dörd': 4, 'beş': 5, 'altı': 6, yeddi: 7, 'səkkiz': 8, doqquz: 9, on: 10,
    'on beş': 15, iyirmi: 20, otuz: 30, qırx: 40, 'qırx beş': 45, 'altmış': 60
  };
  var NUM_ALT = 'forty-five|fortyfive|eleven|twelve|fifteen|twenty|thirty|forty|sixty|ninety|one|two|three|four|five|six|seven|eight|nine|ten|an|a|qırx beş|on beş|iyirmi|otuz|qırx|altmış|bir|iki|üç|dörd|beş|altı|yeddi|səkkiz|doqquz|on';
  function toNum(s) {
    s = lower(s).replace(',', '.').trim();
    if (/^\d+(\.\d+)?$/.test(s)) return parseFloat(s);
    return NUM_WORDS[s] != null ? NUM_WORDS[s] : null;
  }

  var MONTHS = [
    ['january', 'jan', 'yanvar'], ['february', 'feb', 'fevral'], ['march', 'mar', 'mart'], ['april', 'apr', 'aprel'],
    ['may', 'may'], ['june', 'jun', 'iyun'], ['july', 'jul', 'iyul'], ['august', 'aug', 'avqust'],
    ['september', 'sep', 'sept', 'sentyabr'], ['october', 'oct', 'oktyabr'], ['november', 'nov', 'noyabr'], ['december', 'dec', 'dekabr']
  ];
  var MONTH_RE = MONTHS.map(function (m) { return m.join('|'); }).join('|');
  function monthIndex(word) {
    word = lower(word);
    for (var i = 0; i < MONTHS.length; i++) for (var j = 0; j < MONTHS[i].length; j++) if (word.indexOf(MONTHS[i][j]) === 0) return i;
    return -1;
  }

  // Order matters: multi-word Azerbaijani names first ("cümə axşamı" is Thursday).
  // JS \b does not treat ə/ş/ç... as word characters, so use explicit boundaries.
  var LB = '(?<![a-z0-9əıöüşçğ])', SUF = '[a-zəıöüşçğ]*';
  function wre(word) { return new RegExp(LB + word + SUF + '(?:\\s+gün' + SUF + ')?'); }
  var WEEKDAY_PATTERNS = [
    [wre('bazar ertəsi'), 1], [wre('çərşənbə axşamı'), 2], [wre('cümə axşamı'), 4],
    [wre('çərşənbə'), 3], [wre('cümə'), 5], [wre('şənbə'), 6], [wre('bazar'), 0],
    [/\bmondays?\b|\bmon\b/, 1], [/\btuesdays?\b|\btue\b|\btues\b/, 2], [/\bwednesdays?\b|\bwed\b/, 3],
    [/\bthursdays?\b|\bthu\b|\bthurs\b/, 4], [/\bfridays?\b|\bfri\b/, 5], [/\bsaturdays?\b|\bsat\b/, 6], [/\bsundays?\b|\bsun\b/, 0]
  ];

  var DEADLINE_MARKERS = /\b(due|by|before|deadline|until|till|no later than|submit|hand in|turn in)\b|qədər|-dək|\bdək\b|son tarix|son gün|təhvil|vaxtı bitir/;
  var EVENT_WORDS = /\b(lesson|lessons|class|classes|lecture|meeting|appointment|call|interview|exam|training|practice|session|dinner|lunch|party|flight|game|match|tutoring|shift|seminar|webinar)\b|dərs|görüş|iclas|toplant|həkim|qəbul|imtahan|məşq|zəng|nahar|şam yeməyi|ad günü|uçuş|növbə/;
  var TASK_LEADS = /^(?:(?:and|also|plus|then|and also|həmçinin|həm də|bir də)\s+)*(?:(?:i|we)\s+(?:also\s+)?(?:have|has|need|needs|must|should|want|gotta|got)(?:\s+to)?\s+|(?:i'?ve got|i'?ll|i will|please|remind me to|don'?t forget to|need to|have to|must|should|todo:?|task:?)\s+|there(?:'s| is| are)\s+|mənim\s+|məndə\s+|lazımdır\s+|gərək\s+)+/;
  var ARTICLES = /^(?:a|an|the|my|our|some|bir)\s+/;
  var TRAILING_FILLER = /\s+(?:var|lazımdır|olmalıdır|edilməlidir|etməliyəm|bitirməliyəm|yazmalıyam|that is|which is|which|that|and|also|too|həmçinin|də|da)$/;

  var CATEGORY_RULES = [
    ['study', /\b(assignment|homework|essay|exam|study|lecture|lesson|lessons|class|course|thesis|project report|quiz|revision|reading|programming|coursework|lab)\b|dərs|tapşırıq|imtahan|ev işi|kurs|oxu|referat|mühazirə|proqramlaşdırma/],
    ['work', /\b(meeting|report|client|deploy|presentation|email|emails|invoice|review|deadline|sprint|code|ticket|interview|office|work)\b|iş\b|iclas|hesabat|müştəri|təqdimat|ofis|toplant/],
    ['health', /\b(gym|doctor|dentist|workout|run|running|exercise|medicine|pill|pills|therapy|yoga|training)\b|həkim|idman|dərman|məşq|stomatoloq|qaçış/],
    ['finance', /\b(bill|bills|pay|payment|rent|tax|taxes|bank|budget|insurance)\b|ödəniş|kirayə|vergi|bank|büdcə|kommunal/],
    ['home', /\b(clean|cleaning|laundry|cook|cooking|groceries|grocery|shopping|repair|dishes|garden)\b|təmizlik|yemək|alış-veriş|bazarlıq|təmir|paltar/],
    ['social', /\b(party|birthday|friend|friends|family|dinner|wedding|visit)\b|qonaq|toy|dost|ailə|ad günü/],
    ['personal', /\b(call|book|appointment|passport|haircut|renew)\b|zəng|pasport|bərbər/]
  ];
  function categorize(text) {
    var t = lower(text);
    for (var i = 0; i < CATEGORY_RULES.length; i++) if (CATEGORY_RULES[i][1].test(t)) return CATEGORY_RULES[i][0];
    return 'general';
  }
  function priorityOf(text) {
    var t = lower(text);
    if (/\b(urgent|urgently|asap|as soon as possible|critical|immediately)\b|təcili|dərhal|çox vacib/.test(t)) return 'urgent';
    if (/\b(low priority|not urgent|whenever|someday|no rush|optional)\b|vacib deyil|tələsmə|vaxt olanda/.test(t)) return 'low';
    if (/\b(important|high priority|high-priority|must not forget)\b|vacib|mühüm|önəmli/.test(t)) return 'high';
    return null;
  }

  function splitClauses(text) {
    var t = String(text || '').replace(/\r/g, '');
    // Protect decimals and clock times ("1.5 hours", "10.30") from sentence splitting.
    t = t.replace(/(\d)\.(\d)/g, '$1\u0000$2');
    var parts = t.split(/[.!?;\n]+(?=\s|$)|\n+/);
    var out = [];
    parts.forEach(function (p) {
      p = p.replace(/\u0000/g, '.').trim();
      if (!p) return;
      // Split on "also"/"and also"/"həmçinin" when they introduce a new item mid-sentence.
      p.split(/,?\s+(?:and also|and then|plus|həmçinin|bundan əlavə)\s+|,\s+(?:and\s+)?(?=i (?:also )?(?:have|need|must)\b)/i).forEach(function (q) {
        q = q.trim(); if (q) out.push(q);
      });
    });
    return out;
  }

  /** Finds a duration ("approximately two hours", "90 min", "1.5h", "2 saat", "yarım saat"). */
  function findDuration(clause) {
    var t = lower(clause);
    var m;
    var approx = '(?:(?:approximately|approx\\.?|about|around|roughly|maybe|~|təxminən|təqribən|azı|ən azı)\\s+)?';
    m = t.match(new RegExp(approx + '(?:an?\\s+)?hour and a half|' + approx + 'bir yarım saat|' + approx + '1,5 saat'));
    if (m) return { minutes: 90, text: m[0] };
    m = t.match(new RegExp(approx + '(?:half an hour|yarım saat)'));
    if (m) return { minutes: 30, text: m[0] };
    m = t.match(/(\d+)\s*h(?:ours?)?\s*(\d+)\s*m(?:in(?:utes?)?)?\b/);
    if (m) return { minutes: parseInt(m[1], 10) * 60 + parseInt(m[2], 10), text: m[0] };
    var UNIT = '(hours?|hrs?|h|minutes?|mins?|m|saat|saatlıq|dəqiqə|dəqiqəlik|dəq)(?![a-z0-9əıöüşçğ])';
    var WUNIT = '(hours?|hrs?|minutes?|mins?|saat|saatlıq|dəqiqə|dəqiqəlik|dəq)(?![a-z0-9əıöüşçğ])';
    var re = new RegExp(approx + '(?<![a-z0-9əıöüşçğ.,])(\\d+(?:[.,]\\d+)?)\\s*-?\\s*' + UNIT);
    m = t.match(re);
    if (!m) {
      var reW = new RegExp(approx + '(?<![a-z0-9əıöüşçğ])(' + NUM_ALT + ')\\s+' + WUNIT);
      m = t.match(reW);
    }
    if (m) {
      // "saat 10" means "at 10 o'clock" in Azerbaijani; a duration needs the number first,
      // and "10 saat" right after "saat" ("saat 10 saat") is not plausible, so this is safe.
      var n = toNum(m[1]);
      if (n == null || n <= 0) return null;
      var unit = m[2];
      var minutes = /^(h|hours?|hrs?|saat|saatlıq)$/.test(unit) ? Math.round(n * 60) : Math.round(n);
      if (/^m$/.test(unit) && n > 600) return null;
      if (minutes <= 0 || minutes > 14 * 24 * 60) return null;
      return { minutes: minutes, text: m[0] };
    }
    return null;
  }

  /** Time of day: "at 10 AM", "10:30", "3pm", "saat 10-da", "axşam 7", "noon". */
  function findTime(clause) {
    var t = lower(clause), m;
    if ((m = t.match(/\b(?:at\s+)?noon\b|\bgünorta\b/))) return { h: 12, m: 0, text: m[0] };
    if ((m = t.match(/\b(?:at\s+)?midnight\b|gecəyarısı/))) return { h: 23, m: 59, text: m[0] };
    m = t.match(/\b(?:at\s+|@\s*)?(\d{1,2})(?:[:.](\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])/);
    if (m) {
      var h = parseInt(m[1], 10) % 12, mm = parseInt(m[2] || '0', 10);
      if (/p/.test(m[3])) h += 12;
      if (h < 24 && mm < 60) return { h: h, m: mm, text: m[0] };
    }
    m = t.match(/(?:\bsaat\s+)(\d{1,2})(?:[:.](\d{2}))?(?:\s*-?\s*(?:da|də|ta|tə|dan|dən|a|ə|ya|yə|radək|dək))?/);
    if (m) {
      var hh = parseInt(m[1], 10), mi = parseInt(m[2] || '0', 10);
      var ctx = t.slice(Math.max(0, m.index - 12), m.index);
      if (/(axşam|gecə)\s*$/.test(ctx) && hh < 12) hh += 12;
      if (/günorta\s*$/.test(ctx) && hh < 7) hh += 12;
      if (hh < 24 && mi < 60) return { h: hh, m: mi, text: (/(axşam|səhər|gecə|günorta)\s*$/.test(ctx) ? ctx.match(/(axşam|səhər|gecə|günorta)\s*$/)[0] : '') + m[0] };
    }
    m = t.match(/\b(?:at\s+|@\s*)(\d{1,2})(?:[:.](\d{2}))?\b(?!\s*(?:hours?|h\b|min|saat|dəq|days?|gün|%))/);
    if (m) {
      var h2 = parseInt(m[1], 10), m2 = parseInt(m[2] || '0', 10);
      var after = t.slice(m.index + m[0].length, m.index + m[0].length + 20);
      if (/^\s*(in the evening|tonight|in the afternoon)/.test(after) && h2 < 12) h2 += 12;
      else if (h2 >= 1 && h2 <= 6 && !m[2]) h2 += 12; // "at 3" almost always means 15:00
      if (h2 < 24 && m2 < 60) return { h: h2, m: m2, text: m[0] };
    }
    m = t.match(/(?:^|\s)(\d{1,2}):(\d{2})(?!\d)(?:\s*-?\s*(?:da|də|ta|tə))?/);
    if (m) {
      var h3 = parseInt(m[1], 10), m3 = parseInt(m[2], 10);
      if (h3 < 24 && m3 < 60) return { h: h3, m: m3, text: m[0].trim() };
    }
    m = t.match(/\b(axşam|səhər)\s+(\d{1,2})(?:[:.](\d{2}))?(?:\s*-?\s*(?:da|də|ta|tə))?/);
    if (m) {
      var h4 = parseInt(m[2], 10), m4 = parseInt(m[3] || '0', 10);
      if (m[1] === 'axşam' && h4 < 12) h4 += 12;
      if (h4 < 24 && m4 < 60) return { h: h4, m: m4, text: m[0] };
    }
    return null;
  }

  /** Date: today/tomorrow/weekday/"15 May"/"2026-11-20"/"20.11"/"in 3 days". */
  function findDate(clause, nowMs) {
    var t = lower(clause), m, today = sod(nowMs);
    if ((m = t.match(/\bday after tomorrow\b|birisi\s?gün\w*|biri\s?gün\w*/))) return { day: addDays(today, 2), text: m[0] };
    if ((m = t.match(/\btomorrow\b|\btmrw\b|\bsabah(?!\s+saat\s+\d+\s*(?:-?da|-?də)?\s*$)\w*/))) {
      // Azerbaijani "sabah" also means "morning"; "sabah" is overwhelmingly "tomorrow" in this context.
      return { day: addDays(today, 1), text: m[0] };
    }
    if ((m = t.match(/\btoday\b|\btonight\b|\bthis (?:morning|afternoon|evening)\b|\bbu\s?gün\w*|\bbu axşam\b|\bbu səhər\b/))) return { day: today, text: m[0], tonight: /tonight|evening|axşam/.test(m[0]) };
    if ((m = t.match(/\bin (\d+|a|one|two|three|four|five|six|seven) (day|days|week|weeks)\b|(\d+|bir|iki|üç|dörd|beş) (gün|həftə) sonra/))) {
      var n = toNum(m[1] || m[3]) || 1, unit = m[2] || m[4];
      return { day: addDays(today, /week|həftə/.test(unit) ? n * 7 : n), text: m[0] };
    }
    if ((m = t.match(/\b(\d{4})-(\d{2})-(\d{2})\b/))) {
      return { day: new Date(+m[1], +m[2] - 1, +m[3]).getTime(), text: m[0] };
    }
    var dm = t.match(new RegExp('\\b(\\d{1,2})(?:st|nd|rd|th)?\\s+(?:of\\s+)?(' + MONTH_RE + ')[a-zəıöüşçğ]*', 'i')) ||
      t.match(new RegExp('\\b(' + MONTH_RE + ')[a-z]*\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?\\b', 'i'));
    if (dm) {
      var dayN, mon;
      if (/^\d/.test(dm[1])) { dayN = +dm[1]; mon = monthIndex(dm[2]); } else { mon = monthIndex(dm[1]); dayN = +dm[2]; }
      if (mon >= 0 && dayN >= 1 && dayN <= 31) {
        var y = new Date(nowMs).getFullYear(), cand = new Date(y, mon, dayN).getTime();
        if (cand < today) cand = new Date(y + 1, mon, dayN).getTime();
        return { day: cand, text: dm[0] };
      }
    }
    if ((m = t.match(/\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\b/)) && !/\d[.:]\d{2}\s*(am|pm|da|də)/.test(m[0])) {
      var d1 = +m[1], mo = +m[2] - 1, yy = m[3] ? (+m[3] < 100 ? 2000 + +m[3] : +m[3]) : new Date(nowMs).getFullYear();
      if (d1 >= 1 && d1 <= 31 && mo >= 0 && mo < 12 && +m[2] > 0) {
        var cd = new Date(yy, mo, d1).getTime();
        if (!m[3] && cd < today) cd = new Date(yy + 1, mo, d1).getTime();
        // Only accept "20.11" style if it is not a clock time ("10.30").
        if (!(+m[1] < 24 && +m[2] >= 13)) return { day: cd, text: m[0] };
      }
    }
    for (var i = 0; i < WEEKDAY_PATTERNS.length; i++) {
      var wm = t.match(WEEKDAY_PATTERNS[i][0]);
      if (!wm) continue;
      var wd = WEEKDAY_PATTERNS[i][1];
      var before = t.slice(Math.max(0, wm.index - 12), wm.index);
      var nowWd = new Date(nowMs).getDay();
      var diff = (wd - nowWd + 7) % 7;
      var text = wm[0];
      if (/\bnext\s+$|gələn\s+$|növbəti\s+$/.test(before)) { if (diff === 0) diff = 7; else diff += 7; text = before.match(/(next|gələn|növbəti)\s+$/)[0] + wm[0]; }
      else if (/\bthis\s+$|bu\s+$/.test(before)) { text = before.match(/(this|bu)\s+$/)[0] + wm[0]; }
      else if (/\bon\s+$/.test(before)) { text = 'on ' + wm[0]; }
      // A weekday name with an Azerbaijani "evening" suffix must not be confused: handled by ordering.
      return { day: addDays(today, diff), text: text, weekday: wd };
    }
    if ((m = t.match(/\b(?:end of (?:the |this )?week|this weekend)\b|həftə(?:nin)? sonu\w*/))) {
      var diffSun = (7 - new Date(nowMs).getDay()) % 7;
      return { day: addDays(today, diffSun), text: m[0], assumed: true };
    }
    return null;
  }

  function findVague(clause) {
    var m = lower(clause).match(/\bnext week\b|\bnext month\b|\bsoon\b|\blater\b|\bsometime\b|gələn həftə|gələn ay|tezliklə|sonra(?!\s)/);
    return m ? m[0] : null;
  }

  function findRecurrence(clause, weekday) {
    var t = lower(clause);
    if (/\bevery ?day\b|\bdaily\b|hər gün/.test(t)) return { type: 'daily' };
    if (/\bevery (?:mon|tue|wed|thu|fri|sat|sun)|\bon (?:mon|tue|wed|thu|fri|sat|sun)[a-z]*days\b|hər (?:bazar|çərşənbə|cümə|şənbə)/.test(t) && weekday != null) return { type: 'weekly', wday: weekday };
    if (/\bevery week\b|\bweekly\b|hər həftə/.test(t) && weekday != null) return { type: 'weekly', wday: weekday };
    return null;
  }

  function cleanTitle(clause, spans, lang) {
    var t = ' ' + clause + ' ';
    spans.filter(Boolean).sort(function (a, b) { return b.length - a.length; }).forEach(function (s) {
      var idx = lower(t).indexOf(lower(s));
      if (idx >= 0) t = t.slice(0, idx) + ' ' + t.slice(idx + s.length);
    });
    t = t.replace(/\b(due|by|before|until|till|deadline|on|at|for|in|approximately|approx|about|around|roughly|which takes|that takes|it takes|it will take|will take|takes|take|i need|need|it'?ll take)\s*$/i, ' ');
    t = t.replace(/\s+(due|by|before|until|till|on|at|for|in)\s+(?=$|[,.])/gi, ' ');
    // Azerbaijani postpositions/verbs that only carried the deadline or duration.
    t = t.replace(/(^|[\s,])(?:qədər|-?dək|kimi|ərzində|çəkəcək|çəkər|çəkir|vaxt aparacaq|lazımdır)(?=[\s,.]|$)/gi, '$1');
    t = t.replace(/\s+/g, ' ').trim();
    var low = lower(t);
    var lead = low.match(TASK_LEADS);
    if (lead) { t = t.slice(lead[0].length); low = lower(t); }
    var art = low.match(ARTICLES);
    if (art) { t = t.slice(art[0].length); }
    for (var i = 0; i < 3; i++) {
      t = t.replace(/[\s,;:.!-]+$/, '');
      var tf = lower(t).match(TRAILING_FILLER);
      if (tf) t = t.slice(0, t.length - tf[0].length);
      t = t.replace(/\s+(due|by|before|until|on|at|for|and|also|too|which|that|which takes|it takes)$/i, '');
    }
    t = t.replace(/^[\s,:;-]+|[\s,:;-]+$/g, '').replace(/\s*-\s*(?:da|də|ta|tə)\b/g, '');
    return cap(t, lang);
  }

  function isDurationOnly(clause, dur) {
    if (!dur) return false;
    var rest = lower(clause).replace(lower(dur.text), ' ');
    rest = rest.replace(/\b(i|we|it|this|that|will|would|should|need|needs|take|takes|probably|approximately|about|around|roughly|maybe|for|to|finish|complete|do|it'?ll|i'?ll|and|also|the|whole|thing|task|bunun|bu|üçün|lazımdır|lazım|çəkəcək|çəkir|vaxt|təxminən|olar)\b/g, ' ');
    return rest.replace(/[\s,.;:!?'"-]+/g, '').length === 0;
  }

  /**
   * parse(text, now) -> { tasks, events, questions, notes }
   * Never invents a deadline, time or duration: anything not stated is left null and
   * either asked about (questions) or reported (notes).
   */
  // Birthdays and anniversaries: a yearly reminder at 00:00 local time on the day (not a task with a deadline).
  var SPECIAL_DATE_RE = /\bbirthday\b|\bb-?day\b|\banniversary\b|\bad g[uü]n|\bild[oö]n[uü]m/; // also typed without Azerbaijani letters
  var SPECIAL_JUNK_RE = /(?:,?\s*(?:please\s+)?(?:remind me\s+)?every year|,?\s*hər il(?:\s+xatırlat\S*)?|,?\s*xatırlat\S*)/g;
  function specialTitle(clause, date, lang) {
    var t = cleanTitle(clause, [date.text], lang).replace(SPECIAL_JUNK_RE, ' ');
    var prev;
    do { // trailing copula / prepositions left after removing the date ("is", "on", "-sidir", "-dır")
      prev = t;
      t = t.replace(/[\s,;:.-]+$/, '').replace(/\s+(?:is|on|at|in)$/i, '').replace(/\s*-?(?:s[iıuü])?d[iıuü]r$/i, '');
    } while (t !== prev);
    t = t.replace(/^\s*(?:remember that|note that|qeyd et ki)\s+/i, '').trim();
    return t.charAt(0).toUpperCase() + t.slice(1);
  }

  function parse(text, now, opts) {
    opts = opts || {};
    var nowMs = now instanceof Date ? now.getTime() : (now || Date.now());
    var lang = opts.lang || (/[əıöüşçğ]/i.test(text) ? 'az' : 'en');
    var clauses = splitClauses(text);
    var tasks = [], events = [], questions = [], notes = [], intents = [], reminders = [];
    var globalPriority = priorityOf(text);
    var last = null;

    clauses.forEach(function (clause) {
      var intent = detectIntent(clause);
      if (intent) { intents.push(intent); last = null; return; }
      var dur = findDuration(clause);
      if (isDurationOnly(clause, dur) && last) {
        if (last.kind === 'task' && last.item.estimated_minutes == null) last.item.estimated_minutes = dur.minutes;
        else if (last.kind === 'event' && last.item.duration_minutes == null) { last.item.duration_minutes = dur.minutes; last.item.end_at = last.item.start_at + dur.minutes * MIN; }
        return;
      }
      var date = findDate(clause, nowMs);
      if (date && SPECIAL_DATE_RE.test(lower(clause))) {
        var occ = atTime(date.day, 0, 0);
        if (occ < sod(nowMs)) occ = nextDue(occ, { type: 'yearly' }, sod(nowMs) - 1);
        var st = specialTitle(clause, date, lang);
        if (st.length >= 2) {
          var rem = { text: st, due: occ, repeat: { type: 'yearly' }, kind: /anniversary|ild[oö]n[uü]m/.test(lower(clause)) ? 'anniversary' : 'birthday', source_text: clause };
          reminders.push(rem); last = null;
          return;
        }
      }
      var time = findTime(clause);
      var vague = findVague(clause);
      var low = lower(clause);
      var hasDeadlineMarker = DEADLINE_MARKERS.test(low);
      var looksEvent = EVENT_WORDS.test(low) || /^(?:i|we)\s+(?:also\s+)?have\b.*\b(at|@)\s*\d/.test(lowerEn(clause)) || /\bvar\b/.test(low) && !!time;
      var prio = priorityOf(clause) || null;
      var spans = [dur && dur.text, date && date.text, time && time.text];
      var recurrence = findRecurrence(clause, date ? date.weekday : null);
      if (recurrence) spans.push((low.match(/\bevery ?day\b|\bdaily\b|\bevery week\b|\bweekly\b|hər gün|hər həftə|\bevery\b/) || [])[0]);
      var prioWords = low.match(/\b(urgent|urgently|asap|as soon as possible|important|high priority|low priority|not urgent)\b|təcili|vacib deyil|vacib|mühüm/);
      if (prioWords) spans.push(prioWords[0]);
      var title = cleanTitle(clause, spans, lang);
      if (!title || title.length < 2) return;

      if (time && !hasDeadlineMarker && (looksEvent || date)) {
        var day = date ? date.day : sod(nowMs);
        var start = atTime(day, time.h, time.m);
        if (!date && start < nowMs) start = addDays(start, 1);
        var ev = {
          title: title, start_at: start, end_at: dur ? start + dur.minutes * MIN : null,
          duration_minutes: dur ? dur.minutes : null, recurrence: recurrence, all_day: 0, confirmed: 1,
          category: categorize(clause), source_text: clause
        };
        events.push(ev); last = { kind: 'event', item: ev };
        return;
      }

      var deadline = null, deadlineText = null;
      if (date) {
        deadlineText = date.text;
        if (time) deadline = atTime(date.day, time.h, time.m);
        else deadline = atTime(date.day, 23, 59);
        if (date.assumed) notes.push((lang === 'en' ? 'Interpreted "' : '"') + date.text + (lang === 'en' ? '" as ' : '" bu kimi başa düşüldü: ') + fmtWhen(deadline, lang));
      } else if (time && hasDeadlineMarker) {
        deadline = atTime(sod(nowMs), time.h, time.m);
        if (deadline < nowMs) deadline = addDays(deadline, 1);
        deadlineText = time.text;
      }
      var task = {
        title: title, description: '', category: categorize(clause),
        priority: prio || globalPriority || 'medium',
        deadline: deadline, deadline_text: deadlineText,
        estimated_minutes: dur ? dur.minutes : null,
        status: 'todo', source_text: clause
      };
      if (vague && !date) {
        questions.push({ kind: 'deadline', item: 'task', index: tasks.length,
          text: lang === 'en' ? 'When exactly is "' + title + '" due? You said "' + vague + '".' : '"' + title + '" dəqiq nə vaxta qədər olmalıdır? ("' + vague + '" dediniz)' });
      }
      tasks.push(task); last = { kind: 'task', item: task };
    });

    tasks.forEach(function (t, i) {
      if (t.estimated_minutes == null) questions.push({ kind: 'estimate', item: 'task', index: i,
        text: lang === 'en' ? 'About how long will "' + t.title + '" take?' : '"' + t.title + '" təxminən nə qədər vaxt aparacaq?' });
      if (t.deadline != null && t.deadline < nowMs) notes.push(lang === 'en' ? '"' + t.title + '" deadline is already in the past.' : '"' + t.title + '" üçün son tarix artıq keçib.');
    });
    events.forEach(function (e, i) {
      if (e.duration_minutes == null) questions.push({ kind: 'duration', item: 'event', index: i,
        text: lang === 'en' ? 'How long is "' + e.title + '"? (I will assume ' + DEFAULT_PREFS.defaultEventMinutes + ' min when finding free time.)'
          : '"' + e.title + '" nə qədər davam edir? (Boş vaxt hesablanarkən ' + DEFAULT_PREFS.defaultEventMinutes + ' dəq. götürüləcək.)' });
    });
    // 'intents' only when a command was found, so results for ordinary input stay exactly as before.
    var out = { tasks: tasks, events: events, questions: questions, notes: notes, lang: lang, intents: intents.length ? intents : undefined };
    if (reminders.length) out.reminders = reminders; // only when present, so ordinary results stay exactly as before
    return out;
  }

  /* ------------------------------------------------------------------ *
   * Calendar helpers
   * ------------------------------------------------------------------ */
  function eventEnd(ev, prefs) {
    if (ev.end_at && ev.end_at > ev.start_at) return ev.end_at;
    // An all-day commitment the user marked as busy fills its day (legacy all-day rows keep the old length).
    if (ev.all_day && ev.time_behavior === 'BUSY') return addDays(sod(ev.start_at), 1);
    return ev.start_at + (prefs || DEFAULT_PREFS).defaultEventMinutes * MIN;
  }

  /**
   * Does this event occupy time? time_behavior: BUSY blocks; ALL_DAY_INFO and FREE never block (birthdays,
   * holidays: shown, not subtracted); OPTIONAL_BUSY blocks only once participation is 'going'.
   * Rows without time_behavior keep the old rule: timed events block, all-day events do not.
   */
  function blocksTime(ev) {
    if (!ev) return false;
    switch (ev.time_behavior) {
      case 'BUSY': return true;
      case 'OPTIONAL_BUSY': return ev.participation === 'going';
      case 'ALL_DAY_INFO': case 'FREE': return false;
      default: return !ev.all_day;
    }
  }

  function jsonish(v) {
    if (v == null || typeof v !== 'string') return v;
    try { return JSON.parse(v); } catch (e) { return null; }
  }

  /** The waking window of a day: prefs.waking {"default": [s, e], "1".."7" (ISO weekday): [s, e] | null}, else dayStart/dayEnd. */
  function windowFor(dayMs, prefs) {
    var w = prefs.waking, iso = new Date(dayMs).getDay() || 7;
    if (w && Object.prototype.hasOwnProperty.call(w, String(iso))) {
      var v = w[String(iso)];
      return v ? [hm(v[0]), hm(v[1])] : null;
    }
    if (w && w['default']) return [hm(w['default'][0]), hm(w['default'][1])];
    return [hm(prefs.dayStart), hm(prefs.dayEnd)];
  }

  /** Expands recurring events into concrete occurrences overlapping [from, to). */
  function expandEvents(events, from, to, prefs) {
    var out = [];
    (events || []).forEach(function (ev) {
      if (!ev || ev.deleted) return;
      var rec = parseRepeat(ev.recurrence);
      var len = eventEnd(ev, prefs) - ev.start_at;
      if (!rec) {
        if (ev.start_at < to && ev.start_at + len > from) out.push({ event: ev, start: ev.start_at, end: ev.start_at + len });
        return;
      }
      // Schedule versions and one-off changes (timetables): validity range, cancelled and moved occurrences.
      var exc = jsonish(ev.exceptions) || {}, cancelled = {}, moved = {};
      (exc.cancelled || []).forEach(function (c) { cancelled[c] = true; });
      (exc.moved || []).forEach(function (m) { if (m && m.from != null) moved[m.from] = m; });
      var s = ev.start_at, guard = 0;
      if (s < from - len) { var n = nextDue(s, rec, from - len); if (n != null) s = n; }
      while (s < to && guard++ < 1000) {
        var valid = (ev.valid_from == null || s >= ev.valid_from) && (ev.valid_until == null || s <= ev.valid_until);
        if (valid && moved[s]) {
          var mv = moved[s];
          if (mv.start < to && mv.end > from) out.push({ event: ev, start: mv.start, end: mv.end, recurring: true, moved: true });
        } else if (valid && !cancelled[s] && s + len > from) out.push({ event: ev, start: s, end: s + len, recurring: true });
        var nx = nextDue(s, rec, s);
        if (nx == null || nx <= s) break;
        s = nx;
      }
    });
    return out.sort(function (a, b) { return a.start - b.start; });
  }

  function mergeIntervals(list) {
    var s = list.filter(function (x) { return x.end > x.start; }).sort(function (a, b) { return a.start - b.start; });
    var out = [];
    s.forEach(function (x) {
      var l = out[out.length - 1];
      if (l && x.start <= l.end) l.end = Math.max(l.end, x.end); else out.push({ start: x.start, end: x.end });
    });
    return out;
  }

  /** Free intervals inside working hours between from and to, excluding busy intervals. */
  function freeIntervals(busy, from, to, prefs) {
    prefs = Object.assign({}, DEFAULT_PREFS, prefs || {});
    var windows = [];
    for (var day = sod(from); day < to; day = addDays(day, 1)) {
      if (prefs.workDays.indexOf(new Date(day).getDay()) < 0) continue;
      var win = windowFor(day, prefs);
      if (!win) continue;
      var ds = win[0], de = win[1];
      var ws = Math.max(atTime(day, ds[0], ds[1]), from), we = Math.min(atTime(day, de[0], de[1]), to);
      if (we > ws) windows.push({ start: ws, end: we });
    }
    var b = mergeIntervals(busy);
    var free = [];
    windows.forEach(function (w) {
      var cur = w.start;
      b.forEach(function (x) {
        if (x.end <= cur || x.start >= w.end) return;
        if (x.start > cur) free.push({ start: cur, end: Math.min(x.start, w.end) });
        cur = Math.max(cur, x.end);
      });
      if (cur < w.end) free.push({ start: cur, end: w.end });
    });
    return free.filter(function (f) { return f.end - f.start >= MIN; });
  }

  /* ------------------------------------------------------------------ *
   * What an item is in real life (activity kind) and when it can happen.
   * A barber, a doctor or a bank only works in its usual opening hours, a call
   * is not made at night, and an errand given only a day ("barber tomorrow") is
   * done on that day, in the daytime, never at 23:59. Titles are matched after
   * Azerbaijani folding (ə->e, ş->s, ...), so text typed without Azerbaijani
   * letters works too. Mirrors backend app/intelligence/smart/activities.py
   * (fixture: fixtures/smart.json "activities").
   * ------------------------------------------------------------------ */
  var ACTIVITY_KINDS = [
    { kind: 'call', re: /\bzeng\w* (?:et|ed|vur|ele)|\bcall\b/, minutes: 15, from: '09:00', to: '21:00', days: null, outside: false, az: 'Zəng', en: 'Call' },
    { kind: 'barber', re: /berber|serti?ras|\bsac\w* (?:kesdir|qirxdir|duzeltdir|vurdur)|haircut|barber/, minutes: 45, from: '10:00', to: '19:00', days: null, outside: true, az: 'Bərbər', en: 'Barber' },
    { kind: 'doctor', re: /hekim|stomatoloq|poliklinika|xestexana|klinika|\bdoctor|dentist|clinic/, minutes: 60, from: '09:00', to: '17:00', days: [1, 2, 3, 4, 5, 6], outside: true, az: 'Həkim', en: 'Doctor' },
    { kind: 'office', re: /\bbank|\bpoct|asan xidmet|notarius|post office|notary/, minutes: 45, from: '09:30', to: '17:30', days: [1, 2, 3, 4, 5, 6], outside: true, az: 'İdarə', en: 'Office' },
    { kind: 'shopping', re: /\bmarket(?!inq|ing)|magaza|bazarliq|alis-?veris|aptek|\bshop(?:ping)?\b|grocer|pharmacy/, minutes: 40, from: '09:00', to: '21:00', days: null, outside: true, az: 'Alış-veriş', en: 'Shopping' },
    { kind: 'sport', re: /idman|\bzal(?:a|da)?\b|qacis|uzguculuk|\bgym\b|workout|\brunning\b|\bswim/, minutes: 60, from: '07:00', to: '21:00', days: null, outside: true, az: 'İdman', en: 'Sport' }
  ];
  var PREFERRED_WINDOWS = { morning: ['06:00', '12:00'], afternoon: ['12:00', '17:00'], evening: ['17:00', '22:00'] };
  function activityOf(title) {
    var s = foldAz(title);
    for (var i = 0; i < ACTIVITY_KINDS.length; i++) if (ACTIVITY_KINDS[i].re.test(s)) return ACTIVITY_KINDS[i];
    return null;
  }
  /** Plain description of a title's activity kind (or null): {kind, minutes, from, to, days, outside}. */
  function activityKind(title) {
    var k = activityOf(title);
    return k ? { kind: k.kind, minutes: k.minutes, from: k.from, to: k.to, days: k.days, outside: k.outside } : null;
  }
  /** A deadline stored as 23:59 local means "that day" (no time was given). */
  function isDayOnly(ms) {
    if (ms == null) return false;
    var d = new Date(ms);
    return d.getHours() === 23 && d.getMinutes() === 59;
  }
  function minuteOf(str) { var x = hm(str); return x[0] * 60 + x[1]; }
  /**
   * The usual minute of the day the user does this kind of thing (or this subject), from history
   * entries carrying start_minute (finished sessions and past events). Needs 2+ samples; the
   * median of the last 10, rounded to 15 minutes. Returns {minute, samples} or null.
   */
  function learnedTimeFor(history, t, kind) {
    kind = kind === undefined ? activityOf(t.title) : kind;
    var subj = kind ? '' : subjectKey(t.title);
    if (!kind && !subj) return null;
    var mins = (history || []).filter(function (h) {
      if (!h || h.start_minute == null || h.start_minute < 0) return false;
      if (kind) { var hk = activityOf(h.title || ''); return !!hk && hk.kind === kind.kind; }
      // A lesson on the calendar is not when the user studies that subject: subjects learn from sessions only.
      return !h.from_event && (h.subject || subjectKey(h.title)) === subj;
    }).slice(-10).map(function (h) { return h.start_minute; }).sort(function (a, b) { return a - b; });
    if (mins.length < 2) return null;
    var median = mins.length % 2 ? mins[(mins.length - 1) / 2] : (mins[mins.length / 2 - 1] + mins[mins.length / 2]) / 2;
    return { minute: Math.round(median / 15) * 15, samples: mins.length };
  }
  /**
   * When a task may happen: {from, to} minutes of the day (null = any time of the waking day),
   * days (getDay() numbers or null), notBefore (ms), preferMinute (soft preferred start) and the
   * reasons behind them. Sources: the activity kind, task.preferred_time ('morning' | 'afternoon' |
   * 'evening' | 'HH:MM'), task.earliest_start, prefs.homeBy (+ prefs.travelMinutes, default 30) for
   * things done outside, and the learned usual time.
   */
  function timeRules(t, history, prefs, lang) {
    var en = lang === 'en', kind = activityOf(t.title), r = { from: null, to: null, days: null, notBefore: 0, preferMinute: null, notes: [] };
    if (kind) {
      r.from = minuteOf(kind.from); r.to = minuteOf(kind.to); r.days = kind.days;
      r.notes.push(en ? kind.en + ': usually possible ' + kind.from + '–' + kind.to : kind.az + ': adətən ' + kind.from + '–' + kind.to + ' arası mümkündür');
      if (kind.outside && prefs && prefs.homeBy) {
        var back = minuteOf(prefs.homeBy) - (prefs.travelMinutes != null ? prefs.travelMinutes : 30);
        if (back > r.from) r.to = Math.min(r.to, back);
      }
    }
    var pt = t.preferred_time ? String(t.preferred_time) : '';
    if (PREFERRED_WINDOWS[pt]) {
      var pf = minuteOf(PREFERRED_WINDOWS[pt][0]), pto = minuteOf(PREFERRED_WINDOWS[pt][1]);
      var lo = Math.max(r.from != null ? r.from : 0, pf), hi = Math.min(r.to != null ? r.to : 24 * 60, pto);
      if (hi - lo >= 15) { r.from = lo; r.to = hi; r.notes.push(en ? 'you asked for the ' + pt : ({ morning: 'səhər', afternoon: 'günorta', evening: 'axşam' })[pt] + ' istədin'); }
    } else if (/^\d{1,2}:\d{2}$/.test(pt)) {
      r.preferMinute = minuteOf(pt);
    }
    if (r.preferMinute == null) {
      var lt = learnedTimeFor(history, t, kind);
      if (lt) { r.preferMinute = lt.minute; r.learned = lt; }
    }
    if (r.preferMinute != null && ((r.from != null && r.preferMinute < r.from) || (r.to != null && r.preferMinute >= r.to))) { r.preferMinute = null; r.learned = null; }
    if (r.learned) r.notes.push(en ? 'you usually do it at ' + pad(Math.floor(r.preferMinute / 60)) + ':' + pad(r.preferMinute % 60) : 'adətən ' + pad(Math.floor(r.preferMinute / 60)) + ':' + pad(r.preferMinute % 60) + '-da edirsən');
    if (t.earliest_start) r.notBefore = t.earliest_start;
    // "Barber tomorrow" (a day, no time): done on that day, not earlier.
    if (kind && isDayOnly(t.deadline)) {
      r.notBefore = Math.max(r.notBefore, sod(t.deadline));
      r.notes.push(en ? 'on the day you named' : 'dediyin gündə');
    }
    return r;
  }
  /** Free intervals limited to the task's allowed hours and days. */
  function clipFree(free, r) {
    if (r.from == null && r.to == null && !r.days) return free;
    var lo = r.from != null ? r.from : 0, hi = r.to != null ? r.to : 24 * 60, out = [];
    free.forEach(function (f) {
      for (var day = sod(f.start); day < f.end; day = addDays(day, 1)) {
        if (r.days && r.days.indexOf(new Date(day).getDay()) < 0) continue;
        var s = Math.max(f.start, atTime(day, Math.floor(lo / 60), lo % 60));
        var e = Math.min(f.end, atTime(day, Math.floor(hi / 60), hi % 60));
        if (e - s >= MIN) out.push({ start: s, end: e });
      }
    });
    return out;
  }

  /* ------------------------------------------------------------------ *
   * Scheduling engine
   * ------------------------------------------------------------------ */
  function isOpenTask(t) { return t && !t.deleted && t.status !== 'done' && t.status !== 'cancelled'; }
  function blockId(taskId, start) { return 'blk_' + String(taskId).replace(/[^A-Za-z0-9_-]/g, '') + '_' + Math.round(start / MIN); }
  function overlaps(a, b) { return a.start < b.end && b.start < a.end; }

  /**
   * schedule(input) -> plan
   * input: { tasks, events, blocks, now, prefs, lang, allowLate: [taskId], extendMinutes,
   *          release: [blockId] (unlocked blocks the user agreed to move), boost: [taskId] (schedule first) }
   * plan: {
   *   add:    new blocks to create (status 'confirmed' once the user accepts),
   *   remove: ids of existing unlocked blocks to delete (moved / obsolete),
   *   keep:   existing blocks left untouched,
   *   conflicts: [{type, task_id|event_id|block_id, message, alternatives:[...]}],
   *   unscheduled: [{task_id, reason, message}],
   *   explanations: {blockId: text}
   * }
   * Existing blocks that are locked (manually edited/pinned) are never moved.
   * Confirmed commitments (events) are never changed by the scheduler.
   */
  function schedule(input) {
    var prefs = Object.assign({}, DEFAULT_PREFS, input.prefs || {});
    var lang = input.lang || 'az';
    var nowMs = input.now instanceof Date ? input.now.getTime() : (input.now || Date.now());
    var start = ceilTo(nowMs, prefs.granularityMinutes);
    var horizonEnd = addDays(sod(nowMs), prefs.horizonDays + 1);
    var tasks = (input.tasks || []).filter(isOpenTask);
    var taskById = {}; (input.tasks || []).forEach(function (t) { taskById[t.id] = t; });
    var allowLate = {}; (input.allowLate || []).forEach(function (id) { allowLate[id] = true; });
    var release = {}; (input.release || []).forEach(function (id) { release[id] = true; });
    var boost = {}; (input.boost || []).forEach(function (id) { boost[id] = true; });
    var notBefore = input.notBefore || {}; // taskId -> earliest start (e.g. "move unfinished to tomorrow")
    // Extra busy time that is not an event (an overrunning session, "I'm not available 14-16"): treated like a commitment.
    var extraBusy = (input.busy || []).filter(function (x) { return x && x.end > x.start; }).map(function (x) {
      return { start: x.start, end: x.end, event: { id: x.id || 'busy', title: x.label || (lang === 'en' ? 'busy' : 'məşğul') } };
    });
    tasks = tasks.map(function (t) { return boost[t.id] ? Object.assign({}, t, { priority: 'urgent', _boosted: true }) : t; });
    if (input.extendMinutes) {
      var de = hm(prefs.dayEnd), total = Math.min(23 * 60 + 59, de[0] * 60 + de[1] + input.extendMinutes);
      prefs.dayEnd = pad(Math.floor(total / 60)) + ':' + pad(total % 60);
    }
    var occ = expandEvents(input.events, sod(nowMs) - DAY, horizonEnd, prefs).filter(function (o) { return blocksTime(o.event); });
    var buf = prefs.eventBufferMinutes * MIN;
    var busy = occ.map(function (o) { return { start: o.start - buf, end: o.end + buf, label: o.event.title, kind: 'event' }; });
    extraBusy.forEach(function (x) { busy.push({ start: x.start, end: x.end, label: x.event.title, kind: 'busy' }); });
    var fixedIv = occ.concat(extraBusy);
    // Free working minutes per day before any task work (for the optional daily reserve).
    var dayFree = {}, dayTotal = {};
    if (prefs.reservePercent > 0) freeIntervals(busy, start, horizonEnd, prefs).forEach(function (f) {
      dayFree[sod(f.start)] = (dayFree[sod(f.start)] || 0) + Math.floor((f.end - f.start) / MIN);
    });
    var conflicts = [], remove = [], keep = [], add = [], explanations = {}, unscheduled = [];

    // Overlapping fixed commitments.
    for (var i = 0; i < occ.length; i++) for (var j = i + 1; j < occ.length; j++) {
      if (occ[j].start >= occ[i].end) break;
      if (occ[i].event.id !== occ[j].event.id && overlaps(occ[i], occ[j]) && occ[i].end > nowMs) {
        conflicts.push({ type: 'event_overlap', event_id: occ[i].event.id, other_event_id: occ[j].event.id,
          message: lang === 'en' ? '"' + occ[i].event.title + '" overlaps "' + occ[j].event.title + '" (' + fmtWhen(occ[j].start, lang) + ').'
            : '"' + occ[i].event.title + '" ilə "' + occ[j].event.title + '" üst-üstə düşür (' + fmtWhen(occ[j].start, lang) + ').', alternatives: [] });
      }
    }

    // Existing blocks: keep done/locked/confirmed ones; displaced or obsolete unlocked ones are removed.
    var planned = {}; // task_id -> minutes already covered by kept blocks
    (input.blocks || []).forEach(function (b) {
      if (!b || b.deleted) return;
      var t = taskById[b.task_id];
      var iv = { start: b.start_at, end: b.end_at };
      var mins = Math.max(0, Math.round((b.end_at - b.start_at) / MIN));
      if (b.status === 'done') { planned[b.task_id] = (planned[b.task_id] || 0) + mins; keep.push(b); return; }
      if (b.status === 'skipped') { keep.push(b); return; }
      var future = b.end_at > nowMs;
      if (release[b.id] && !b.locked && future) { remove.push(b.id); return; } // user chose to move it
      if (!t || !isOpenTask(t)) {
        if (future && !b.locked) remove.push(b.id); else keep.push(b);
        return;
      }
      if (!future) {
        // A past confirmed session that was not marked done: assume it happened only if user marks it.
        keep.push(b); return;
      }
      var clash = fixedIv.filter(function (o) { return overlaps(iv, o); });
      if (clash.length) {
        if (b.locked) {
          keep.push(b); busy.push({ start: b.start_at, end: b.end_at + prefs.breakMinutes * MIN, kind: 'block' });
          planned[b.task_id] = (planned[b.task_id] || 0) + mins;
          conflicts.push({ type: 'block_overlaps_event', block_id: b.id, task_id: b.task_id, event_id: clash[0].event.id,
            message: lang === 'en' ? 'Pinned session for "' + t.title + '" overlaps "' + clash[0].event.title + '". It was not moved because you pinned it.'
              : '"' + t.title + '" üçün sabitlənmiş vaxt "' + clash[0].event.title + '" ilə üst-üstə düşür. Siz sabitlədiyiniz üçün dəyişdirilmədi.',
            alternatives: [] });
        } else {
          remove.push(b.id); // will be re-planned below
          conflicts.push({ type: 'block_moved', block_id: b.id, task_id: b.task_id, event_id: clash[0].event.id,
            message: lang === 'en' ? 'Session for "' + t.title + '" at ' + fmtWhen(b.start_at, lang) + ' clashes with "' + clash[0].event.title + '"; a new time is proposed.'
              : '"' + t.title + '" üçün ' + fmtWhen(b.start_at, lang) + ' vaxtı "' + clash[0].event.title + '" ilə toqquşur; yeni vaxt təklif olunur.', alternatives: [] });
        }
        return;
      }
      keep.push(b); busy.push({ start: b.start_at, end: b.end_at + prefs.breakMinutes * MIN, kind: 'block' });
      planned[b.task_id] = (planned[b.task_id] || 0) + mins;
      dayTotal[sod(b.start_at)] = (dayTotal[sod(b.start_at)] || 0) + mins;
    });

    function sortKey(t) {
      var d = t.deadline != null ? t.deadline : nowMs + (prefs.horizonDays + 30) * DAY;
      return d - (PRIORITY_SHIFT_MS[t.priority] || 0);
    }
    var byScore = prefs.orderBy === 'score';
    var queue = orderByDependencies(tasks.slice().sort(function (a, b) {
      if (byScore && (b._score || 0) !== (a._score || 0)) return (b._score || 0) - (a._score || 0);
      return sortKey(a) - sortKey(b) || (PRIORITY_WEIGHT[b.priority] || 1) - (PRIORITY_WEIGHT[a.priority] || 1) || (a.created_at || 0) - (b.created_at || 0);
    }), taskById);
    var deepDone = []; // demanding sessions placed so far (for long breaks)
    function deepRunBefore(ms) { // minutes of demanding work ending right before ms (short breaks do not interrupt a run)
      var run = 0, cur = ms, gap = (prefs.breakMinutes + prefs.granularityMinutes) * MIN, changed = true;
      while (changed) {
        changed = false;
        for (var q = 0; q < deepDone.length; q++) if (deepDone[q].end <= cur && cur - deepDone[q].end <= gap) {
          run += (deepDone[q].end - deepDone[q].start) / MIN; cur = deepDone[q].start; changed = true; break;
        }
      }
      return run;
    }

    var dayUse = {}; // task_id|day -> minutes
    function dayKey(id, ms) { return id + '|' + sod(ms); }
    queue.forEach(function (t) {
      if (t.estimated_minutes == null || t.estimated_minutes <= 0) {
        unscheduled.push({ task_id: t.id, reason: 'needs_estimate',
          message: lang === 'en' ? 'Add an estimated duration to schedule "' + t.title + '".' : '"' + t.title + '" planlaşdırmaq üçün təxmini müddət əlavə edin.' });
        return;
      }
      var remaining = t.estimated_minutes - (planned[t.id] || 0);
      if (remaining <= 0) return;
      // Dependencies: start only after every open prerequisite's last session.
      var depEnd = 0, blockedBy = null;
      (t.depends_on || []).forEach(function (d) {
        var dt = taskById[d];
        if (!dt || !isOpenTask(dt) || blockedBy) return;
        var ends = add.concat(keep).filter(function (b) { return b.task_id === d && b.status !== 'skipped'; }).map(function (b) { return b.end_at; });
        if (!ends.length) blockedBy = dt; else depEnd = Math.max(depEnd, Math.max.apply(null, ends));
      });
      if (blockedBy) {
        unscheduled.push({ task_id: t.id, reason: 'blocked', depends_on: blockedBy.id,
          message: lang === 'en' ? '"' + t.title + '" waits for "' + blockedBy.title + '", which is not scheduled yet.'
            : '"' + t.title + '" "' + blockedBy.title + '" tapşırığını gözləyir, o isə hələ planlaşdırılmayıb.' });
        return;
      }
      var rules = timeRules(t, input.history, prefs, lang);
      var tStart = Math.max(start, depEnd ? ceilTo(depEnd + prefs.breakMinutes * MIN, prefs.granularityMinutes) : 0, notBefore[t.id] || 0,
        rules.notBefore ? ceilTo(rules.notBefore, prefs.granularityMinutes) : 0);
      var deep = !!t._deep;
      var overdue = t.deadline != null && t.deadline <= nowMs;
      var limit = (t.deadline != null && !allowLate[t.id] && !overdue) ? Math.min(t.deadline, horizonEnd) : horizonEnd;
      var sessions = 0, placedBlocks = [];
      var guard = 0;
      // How long a session of t could be in free interval f when starting at 'from' (0 = it does not fit).
      var fitMinutes = function (f, from) {
        var used = dayUse[dayKey(t.id, from)] || 0;
        var dayCap = prefs.maxTaskMinutesPerDay - used;
        if (prefs.reservePercent > 0) dayCap = Math.min(dayCap, Math.floor((dayFree[sod(from)] || 0) * (1 - prefs.reservePercent / 100)) - (dayTotal[sod(from)] || 0));
        if (dayCap < Math.min(prefs.minSessionMinutes, remaining)) return 0;
        var avail = Math.floor((f.end - from) / MIN);
        var l = Math.min(prefs.maxSessionMinutes, remaining, avail, dayCap);
        if (l < Math.min(prefs.minSessionMinutes, remaining)) return 0;
        // Avoid leaving a useless tiny remainder.
        if (remaining - l > 0 && remaining - l < prefs.minSessionMinutes && l - (prefs.minSessionMinutes - (remaining - l)) >= prefs.minSessionMinutes) {
          l -= prefs.minSessionMinutes - (remaining - l);
        }
        return l;
      };
      while (remaining > 0 && guard++ < 500) {
        var free = clipFree(freeIntervals(busy, tStart, limit, prefs), rules);
        var placed = false;
        for (var k = 0; k < free.length; k++) {
          var f = free[k], bs = f.start, len = fitMinutes(f, bs);
          if (!len) continue;
          // Energy: demanding work prefers the peak window of the same day, if a session fits there.
          if (deep && prefs.peakStart && prefs.peakEnd) {
            var ps = hm(prefs.peakStart), pe = hm(prefs.peakEnd), day0 = sod(bs);
            var peakS = atTime(day0, ps[0], ps[1]), peakE = atTime(day0, pe[0], pe[1]);
            if (bs < peakS || bs >= peakE) {
              for (var k2 = k; k2 < free.length && sod(free[k2].start) === day0; k2++) {
                var cand = Math.max(free[k2].start, peakS);
                if (cand >= peakE || cand >= free[k2].end) continue;
                var l2 = fitMinutes(free[k2], cand);
                if (l2 >= Math.min(len, remaining)) { bs = cand; len = l2; break; }
              }
            }
          }
          // The time the user asked for or usually picks, when it is free on that day (soft).
          if (rules.preferMinute != null) {
            var dayP = sod(bs), want = atTime(dayP, Math.floor(rules.preferMinute / 60), rules.preferMinute % 60);
            if (bs < want) for (var k3 = k; k3 < free.length && sod(free[k3].start) === dayP; k3++) {
              if (free[k3].end <= want) continue;
              var c3 = Math.max(free[k3].start, want), l3 = fitMinutes(free[k3], c3);
              if (l3 >= Math.min(len, remaining)) { bs = c3; len = l3; break; }
            }
          }
          var be = bs + len * MIN;
          var blk = { id: blockId(t.id, bs), task_id: t.id, start_at: bs, end_at: be, status: 'confirmed', locked: 0, reason: '' };
          placedBlocks.push(blk);
          var brk = prefs.breakMinutes;
          if (deep && prefs.maxDeepMinutesInRow > 0 && deepRunBefore(bs) + len >= prefs.maxDeepMinutesInRow) brk = Math.max(brk, prefs.longBreakMinutes);
          if (deep) deepDone.push({ start: bs, end: be });
          busy.push({ start: bs, end: be + brk * MIN, kind: 'block' });
          dayUse[dayKey(t.id, bs)] = (dayUse[dayKey(t.id, bs)] || 0) + len;
          dayTotal[sod(bs)] = (dayTotal[sod(bs)] || 0) + len;
          remaining -= len; sessions++; placed = true;
          break;
        }
        if (!placed) break;
      }
      placedBlocks.forEach(function (b, idx) {
        b.reason = explain(t, b, idx, placedBlocks.length, occ, nowMs, prefs, lang, overdue) + (rules.notes.length ? '; ' + rules.notes.join('; ') : '');
        explanations[b.id] = b.reason;
        add.push(b);
      });
      if (remaining > 0) {
        var alts = input._noAlternatives ? [] : alternativesFor(t, remaining, input, prefs, nowMs, lang, add, keep, taskById);
        if (t.deadline != null && !allowLate[t.id] && !overdue) {
          conflicts.push({ type: 'deadline_at_risk', task_id: t.id,
            message: lang === 'en' ? 'Only ' + fmtMinutes(t.estimated_minutes - remaining, lang) + ' of ' + fmtMinutes(t.estimated_minutes, lang) + ' for "' + t.title + '" fit before its deadline (' + fmtWhen(t.deadline, lang) + ').'
              : '"' + t.title + '" üçün ' + fmtMinutes(t.estimated_minutes, lang) + ' vaxtın yalnız ' + fmtMinutes(t.estimated_minutes - remaining, lang) + ' son tarixə (' + fmtWhen(t.deadline, lang) + ') qədər yerləşir.',
            short_minutes: remaining, alternatives: alts });
        } else {
          unscheduled.push({ task_id: t.id, reason: 'no_free_time', short_minutes: remaining,
            message: lang === 'en' ? 'No free time left in the next ' + prefs.horizonDays + ' days for ' + fmtMinutes(remaining, lang) + ' of "' + t.title + '".'
              : 'Növbəti ' + prefs.horizonDays + ' gündə "' + t.title + '" üçün ' + fmtMinutes(remaining, lang) + ' boş vaxt qalmayıb.', alternatives: alts });
        }
      }
      if (overdue) {
        conflicts.push({ type: 'overdue', task_id: t.id,
          message: lang === 'en' ? '"' + t.title + '" is overdue (was due ' + fmtWhen(t.deadline, lang) + '); scheduled as soon as possible.'
            : '"' + t.title + '" gecikib (son tarix ' + fmtWhen(t.deadline, lang) + '); ən tez vaxta planlaşdırıldı.', alternatives: [] });
      }
    });

    add.sort(function (a, b) { return a.start_at - b.start_at; });
    return { add: add, remove: uniq(remove), keep: keep, conflicts: conflicts, unscheduled: unscheduled, explanations: explanations, prefs: prefs };
  }

  function explain(t, b, idx, n, occ, nowMs, prefs, lang, overdue) {
    var parts = [];
    var en = lang === 'en';
    if (overdue) parts.push(en ? 'Overdue — earliest free time' : 'Gecikib — ən yaxın boş vaxt');
    else if (t.deadline != null) parts.push(en ? 'Earliest free time before the deadline (' + fmtWhen(t.deadline, lang) + ')' : 'Son tarixdən (' + fmtWhen(t.deadline, lang) + ') əvvəlki ən yaxın boş vaxt');
    else parts.push(en ? 'Earliest free time (no deadline)' : 'Ən yaxın boş vaxt (son tarix yoxdur)');
    if (t.priority === 'urgent' || t.priority === 'high') parts.push(en ? t.priority + ' priority' : (t.priority === 'urgent' ? 'təcili' : 'yüksək prioritet'));
    if (n > 1) parts.push(en ? 'session ' + (idx + 1) + ' of ' + n + ' (split into ≤' + prefs.maxSessionMinutes + ' min with ' + prefs.breakMinutes + ' min breaks)'
      : (idx + 1) + '/' + n + ' sessiya (≤' + prefs.maxSessionMinutes + ' dəq hissələrə bölündü, ' + prefs.breakMinutes + ' dəq fasilə)');
    var prev = null, next = null;
    occ.forEach(function (o) {
      if (o.end <= b.start_at && (!prev || o.end > prev.end)) prev = o;
      if (o.start >= b.end_at && (!next || o.start < next.start)) next = o;
    });
    if (prev && b.start_at - prev.end <= (prefs.eventBufferMinutes + prefs.granularityMinutes) * MIN && sod(prev.end) === sod(b.start_at))
      parts.push(en ? 'after "' + prev.event.title + '"' : '"' + prev.event.title + '" bitəndən sonra');
    else if (next && next.start - b.end_at <= (prefs.eventBufferMinutes + prefs.granularityMinutes) * MIN && sod(next.start) === sod(b.end_at))
      parts.push(en ? 'before "' + next.event.title + '"' : '"' + next.event.title + '" başlamazdan əvvəl');
    return parts.join('; ');
  }

  function alternativesFor(t, shortMin, input, prefs, nowMs, lang, add, keep, taskById) {
    var en = lang === 'en', alts = [];
    if (t.deadline != null && t.deadline > nowMs && !input._noAlternatives) {
      // 1. Longer working days before the deadline (evaluated with the same commitments).
      var extended = schedule(Object.assign({}, input, { tasks: [t], extendMinutes: 120, allowLate: [], _noAlternatives: true }));
      var stillShort = extended.conflicts.filter(function (c) { return c.type === 'deadline_at_risk' && c.task_id === t.id; });
      if (!stillShort.length || stillShort[0].short_minutes < shortMin)
        alts.push({ type: 'extend_day', extend_minutes: 120, message: en ? 'Work up to 2 hours later in the evenings before the deadline.' : 'Son tarixə qədər axşamlar 2 saat artıq işləmək.' });
      // 2. Move lower-priority work scheduled before the deadline.
      var movable = add.concat(keep).filter(function (b) {
        var o = taskById[b.task_id];
        return o && o.id !== t.id && !b.locked && b.status !== 'done' && b.start_at < t.deadline && b.end_at > nowMs &&
          ((PRIORITY_WEIGHT[o.priority] || 1) < (PRIORITY_WEIGHT[t.priority] || 1) || o.deadline == null || o.deadline > t.deadline);
      });
      var mins = movable.reduce(function (s, b) { return s + Math.round((b.end_at - b.start_at) / MIN); }, 0);
      if (mins > 0) {
        var names = uniq(movable.map(function (b) { return taskById[b.task_id].title; })).slice(0, 3);
        alts.push({ type: 'move_lower_priority', block_ids: movable.map(function (b) { return b.id; }), minutes: mins,
          message: en ? 'Move later-due/lower-priority work (' + names.join(', ') + ', ' + fmtMinutes(mins, lang) + ') after the deadline.'
            : 'Daha az vacib işləri (' + names.join(', ') + ', ' + fmtMinutes(mins, lang) + ') son tarixdən sonraya keçirmək.' });
      }
    }
    alts.push({ type: 'allow_late', message: en ? 'Schedule the remaining ' + fmtMinutes(shortMin, lang) + ' after the deadline / beyond the planning window.' : 'Qalan ' + fmtMinutes(shortMin, lang) + ' son tarixdən sonraya planlaşdırmaq.' });
    alts.push({ type: 'reduce_estimate', message: en ? 'Reduce the estimate or split the task.' : 'Təxmini müddəti azaltmaq və ya tapşırığı bölmək.' });
    return alts;
  }

  /* ------------------------------------------------------------------ *
   * Views
   * ------------------------------------------------------------------ */
  function dayAgenda(data, dayMs, prefs) {
    prefs = Object.assign({}, DEFAULT_PREFS, prefs || {});
    var d0 = sod(dayMs), d1 = addDays(d0, 1);
    var tasksById = {}; (data.tasks || []).forEach(function (t) { tasksById[t.id] = t; });
    var items = [];
    expandEvents(data.events, d0, d1, prefs).forEach(function (o) {
      var it = { type: 'event', start: o.start, end: o.end, title: o.event.title, id: o.event.id, all_day: !!o.event.all_day, recurring: !!o.recurring, unknown_length: !o.event.end_at };
      if (o.event.time_behavior) { it.time_behavior = o.event.time_behavior; it.blocks = blocksTime(o.event); }
      items.push(it);
    });
    (data.blocks || []).forEach(function (b) {
      if (b.deleted || b.start_at >= d1 || b.end_at <= d0) return;
      var t = tasksById[b.task_id];
      items.push({ type: 'block', start: b.start_at, end: b.end_at, title: t ? t.title : '?', id: b.id, task_id: b.task_id, status: b.status, locked: !!b.locked, reason: b.reason });
    });
    (data.tasks || []).forEach(function (t) {
      if (!t.deleted && t.deadline != null && t.deadline >= d0 && t.deadline < d1)
        items.push(isDayOnly(t.deadline)
          // Only a day was given: shown with the day's all-day items, never as an appointment at 23:59.
          ? { type: 'deadline', start: t.deadline, end: t.deadline, title: t.title, id: t.id, done: t.status === 'done', priority: t.priority, all_day: true, day_only: true }
          : { type: 'deadline', start: t.deadline, end: t.deadline, title: t.title, id: t.id, done: t.status === 'done', priority: t.priority });
    });
    (data.reminders || []).forEach(function (r) {
      var at = r.snooze || r.due;
      if (!r.deleted && !r.done && at && at >= d0 && at < d1 && !r.task_id)
        items.push({ type: 'reminder', start: at, end: at, title: r.text, id: r.id });
    });
    items.sort(function (a, b) { return a.start - b.start || (a.type === 'event' ? -1 : 1); });
    var busy = items.filter(function (i) { return (i.type === 'event' && (i.blocks != null ? i.blocks : !i.all_day)) || i.type === 'block'; }).map(function (i) { return { start: i.start, end: i.end }; });
    var free = freeIntervals(busy, d0, d1, Object.assign({}, prefs, { workDays: [0, 1, 2, 3, 4, 5, 6] }));
    var freeMin = free.reduce(function (s, f) { return s + Math.round((f.end - f.start) / MIN); }, 0);
    return { day: d0, items: items, free: free, free_minutes: freeMin };
  }

  function weekOverview(data, weekStartMs, prefs) {
    var days = [];
    for (var i = 0; i < 7; i++) {
      var a = dayAgenda(data, addDays(sod(weekStartMs), i), prefs);
      days.push({
        day: a.day,
        events: a.items.filter(function (x) { return x.type === 'event'; }).length,
        planned_minutes: a.items.filter(function (x) { return x.type === 'block'; }).reduce(function (s, x) { return s + Math.round((x.end - x.start) / MIN); }, 0),
        deadlines: a.items.filter(function (x) { return x.type === 'deadline' && !x.done; }).map(function (x) { return x.title; }),
        free_minutes: a.free_minutes,
        items: a.items
      });
    }
    return days;
  }

  function startOfWeek(ms) { var d = sod(ms), wd = new Date(d).getDay(); return addDays(d, -((wd + 6) % 7)); } // Monday

  function upcomingDeadlines(tasks, nowMs, days) {
    var lim = nowMs + (days || 7) * DAY;
    return (tasks || []).filter(function (t) { return isOpenTask(t) && t.deadline != null && t.deadline >= nowMs && t.deadline <= lim; })
      .sort(function (a, b) { return a.deadline - b.deadline; });
  }
  function overdueTasks(tasks, nowMs) {
    return (tasks || []).filter(function (t) { return isOpenTask(t) && t.deadline != null && t.deadline < nowMs; }).sort(function (a, b) { return a.deadline - b.deadline; });
  }
  function completedTasks(tasks) {
    return (tasks || []).filter(function (t) { return !t.deleted && t.status === 'done'; }).sort(function (a, b) { return (b.completed_at || 0) - (a.completed_at || 0); });
  }
  function byPriority(tasks) {
    var groups = { urgent: [], high: [], medium: [], low: [] };
    (tasks || []).filter(isOpenTask).forEach(function (t) { (groups[t.priority] || groups.medium).push(t); });
    Object.keys(groups).forEach(function (k) { groups[k].sort(function (a, b) { return (a.deadline || 9e15) - (b.deadline || 9e15); }); });
    return groups;
  }

  /* ------------------------------------------------------------------ *
   * Reminder generation (deterministic ids => no duplicates across devices)
   * ------------------------------------------------------------------ */
  function safeId(s) { return String(s).replace(/[^A-Za-z0-9_-]/g, ''); }
  function deadlineReminders(task, nowMs, prefs, lang) {
    prefs = Object.assign({}, DEFAULT_PREFS, prefs || {});
    if (!task || task.deadline == null || !isOpenTask(task)) return [];
    var en = (lang || 'az') === 'en';
    if (isDayOnly(task.deadline)) {
      // Only a day was given: remind the evening before and in the morning of that day (same ids as the hourly ones).
      var day = sod(task.deadline), win = windowFor(day, prefs), prev = windowFor(addDays(day, -1), prefs);
      var morning = win ? atTime(day, win[0][0], win[0][1]) : atTime(day, 8, 0);
      var evening = atTime(addDays(day, -1), 20, 0);
      if (prev) evening = Math.min(evening, atTime(addDays(day, -1), prev[1][0], prev[1][1]) - HOUR);
      return [
        { id: 'rem_dl_' + safeId(task.id) + '_24h', kind: 'deadline', task_id: task.id, due: evening, done: 0, timer: 0, repeat: null, text: (en ? 'Tomorrow: ' : 'Sabah: ') + task.title },
        { id: 'rem_dl_' + safeId(task.id) + '_2h', kind: 'deadline', task_id: task.id, due: morning, done: 0, timer: 0, repeat: null, text: (en ? 'Today: ' : 'Bu gün: ') + task.title }
      ].filter(function (r) { return r.due > nowMs; });
    }
    return prefs.deadlineReminderHours.map(function (h) {
      return { id: 'rem_dl_' + safeId(task.id) + '_' + h + 'h', kind: 'deadline', task_id: task.id, due: task.deadline - h * HOUR, done: 0, timer: 0, repeat: null,
        text: (en ? 'Deadline in ' + h + ' h: ' : 'Son tarixə ' + h + ' saat qalıb: ') + task.title };
    }).filter(function (r) { return r.due > nowMs; });
  }
  function blockReminder(block, task, prefs, lang) {
    prefs = Object.assign({}, DEFAULT_PREFS, prefs || {});
    var en = (lang || 'az') === 'en';
    return { id: 'rem_blk_' + safeId(block.id), kind: 'task', task_id: block.task_id, due: block.start_at - prefs.blockReminderMinutes * MIN, done: 0, timer: 0, repeat: null,
      text: (en ? 'In ' + prefs.blockReminderMinutes + ' min: ' : prefs.blockReminderMinutes + ' dəq sonra: ') + (task ? task.title : '') + ' (' + fmtClock(block.start_at) + '–' + fmtClock(block.end_at) + ')' };
  }
  function eventReminder(ev, prefs, lang) {
    prefs = Object.assign({}, DEFAULT_PREFS, prefs || {});
    var en = (lang || 'az') === 'en';
    var rec = parseRepeat(ev.recurrence);
    return { id: 'rem_evt_' + safeId(ev.id), kind: 'event', event_id: ev.id, due: ev.start_at - prefs.eventReminderMinutes * MIN, done: 0, timer: 0,
      repeat: rec ? JSON.stringify(rec) : null,
      text: (en ? 'In ' + prefs.eventReminderMinutes + ' min: ' : prefs.eventReminderMinutes + ' dəq sonra: ') + ev.title + ' (' + fmtClock(ev.start_at) + ')' };
  }

  /* ------------------------------------------------------------------ *
   * Task intelligence: difficulty, duration, priority, subtasks.
   * Every derived value says where it came from: 'explicit' (the user said it),
   * 'learned' (from the user's own completed work), 'estimated' (rules) or
   * 'unknown' (no signal at all), plus a confidence 0..1. Nothing the user stated
   * explicitly is ever overwritten; learned corrections are only suggested.
   * ------------------------------------------------------------------ */
  function round2(x) { return Math.round(x * 100) / 100; }
  function roundTo(x, step) { return Math.max(step, Math.round(x / step) * step); }
  function textOf(t) { return lower((t.title || '') + ' ' + (t.description || '') + ' ' + (t.source_text || '')); }

  var CATEGORY_BASE_MINUTES = { study: 90, work: 60, health: 45, finance: 20, home: 40, social: 60, personal: 20, general: 45 };
  var DIFFICULTY_FACTOR = { 1: 0.4, 2: 0.7, 3: 1, 4: 1.6, 5: 2.4 };
  var VERY_HARD_WORDS = /\b(very difficult|very hard|extremely (hard|difficult)|thesis|dissertation|final exam)\b|çox çətin|dissertasiya|buraxılış/;
  var HARD_WORDS = /\b(difficult|hard|complex|complicated|challenging|presentation|research|project|exam|exams|report|essay|programming|implement|design|analy[sz]e|analysis|cybersecurity)\b|çətin|mürəkkəb|təqdimat|araşdırma|tədqiqat|layihə|imtahan|hesabat|referat|proqram|təhlil|kibertəhlükəsizlik/;
  var EASY_WORDS = /\b(easy|simple|quick|small|short|call|buy|pay|send|reply|text|book|pick up|check|remind)\b|asan|sadə|kiçik|zəng|ödə|göndər|cavab ver|yoxla/;
  var IMPORTANT_WORDS = /\b(exam|final|submit|presentation|interview|thesis|grade|graded)\b|imtahan|təhvil|təqdimat|müsahibə|qiymət/;
  var PRIORITY_POINTS = { urgent: 40, high: 30, medium: 18, low: 8 };

  /** Difficulty 1 (very easy) .. 5 (very difficult). An explicit t.difficulty always wins. */
  function classifyDifficulty(t, history) {
    if (t.difficulty >= 1 && t.difficulty <= 5) return { level: Math.round(t.difficulty), confidence: 1, source: 'explicit', reasons: ['explicit'] };
    var s = textOf(t), level = 3, reasons = [], signals = 0;
    if (VERY_HARD_WORDS.test(s)) { level = 5; reasons.push('very_hard_words'); signals++; }
    else if (HARD_WORDS.test(s)) { level = 4; reasons.push('complex_words'); signals++; }
    else if (EASY_WORDS.test(s)) { level = 2; reasons.push('simple_words'); signals++; }
    if (t.estimated_minutes > 0) {
      signals++;
      if (t.estimated_minutes >= 240) { level = Math.max(level, 4); reasons.push('long'); }
      else if (t.estimated_minutes <= 20) { level = Math.min(level, 2); reasons.push('short'); }
    }
    if (t.subtasks && t.subtasks.length >= 5) { level = Math.min(5, level + 1); reasons.push('many_steps'); signals++; }
    if (t.depends_on && t.depends_on.length) reasons.push('has_dependencies');
    var familiar = (history || []).filter(function (h) { return h.category === t.category && h.actual_minutes > 0; }).length;
    if (familiar >= 5 && level > 1) { level -= 1; reasons.push('familiar'); signals++; }
    return { level: level, confidence: round2(Math.min(0.8, 0.3 + 0.15 * signals)), source: signals ? 'estimated' : 'unknown', reasons: reasons };
  }

  /**
   * How much longer (or shorter) the user's work really takes than planned, from completed work
   * history [{category, estimated_minutes, actual_minutes}]. Needs 3+ samples; adapts gradually
   * (full weight from 10 samples) and is clamped to 0.5..2.5.
   */
  function learnedRatio(history, category) {
    var r = (history || []).filter(function (h) {
      return h && h.estimated_minutes > 0 && h.actual_minutes > 0 && (!category || h.category === category);
    }).slice(-20).map(function (h) { return h.actual_minutes / h.estimated_minutes; }).sort(function (a, b) { return a - b; });
    if (r.length < 3) return null;
    var median = r.length % 2 ? r[(r.length - 1) / 2] : (r[r.length / 2 - 1] + r[r.length / 2]) / 2;
    var weight = Math.min(1, r.length / 10);
    return { ratio: round2(clamp(1 + (median - 1) * weight, 0.5, 2.5)), samples: r.length };
  }

  // ---- Smart schedule (mirrors backend/app/intelligence/smart; fixture: fixtures/smart.json) ----
  var AZ_FOLD = { 'ə': 'e', 'ı': 'i', 'ö': 'o', 'ü': 'u', 'ş': 's', 'ç': 'c', 'ğ': 'g' };
  /** Lowercase + Azerbaijani/accent folding, one character per character (backend fold()). */
  function foldAz(s) {
    return String(s || '').replace(/İ/g, 'i').replace(/I/g, 'ı').toLowerCase().split('').map(function (ch) {
      if (AZ_FOLD[ch]) return AZ_FOLD[ch];
      if (ch.charCodeAt(0) > 127 && typeof ch.normalize === 'function') { var b = ch.normalize('NFKD').charAt(0); return b.charCodeAt(0) < 128 ? b : ch; }
      return ch;
    }).join('');
  }
  var SUBJECT_GENERIC = ('imtahan imtahani imtahanina imtahana hazirliq hazirlasmaq hazirlas tapsiriq tapsirigi ders dersi derse dersin ' +
    'oxu oxumaq oxumaliyam temrin tekrar tekrari ev isi yazmaq etmek uzre ucun ile ve bir yeni son sabah bugun gun hefte ' +
    'arasdirma arasdirmasi mesele meseleler test testi quiz seminar muhazire laboratoriya exam the and for study studying review ' +
    'homework prep preparation practice read reading lecture lesson class task session work with final midterm').split(' ');
  var SUBJECT_SUFFIXES = ['sinin', 'sinden', 'nin', 'nun', 'dan', 'den', 'nan', 'nen', 'ya', 'ye', 'na', 'ne', 'da', 'de', 'ni', 'nu', 'si', 'su', 'in', 'un'];
  /** "Fizika imtahanına hazırlıq" -> "fizika": the first meaningful word, one case ending removed. */
  function subjectKey(title) {
    var words = foldAz(title).match(/[a-z0-9]+/g) || [];
    for (var i = 0; i < words.length; i++) {
      var w = words[i];
      if (w.length < 3 || /^\d+$/.test(w) || SUBJECT_GENERIC.indexOf(w) >= 0) continue;
      for (var k = 0; k < SUBJECT_SUFFIXES.length; k++) {
        var x = SUBJECT_SUFFIXES[k];
        if (w.slice(-x.length) === x && w.length - x.length >= 4) return w.slice(0, -x.length);
      }
      return w;
    }
    return '';
  }

  /**
   * learnedRatio with a subject tier first: the same subject (2+ samples, full weight from 6) beats the
   * category (3+), which beats everything (3+). History entries may carry `subject` or `title`.
   */
  function learnedRatioFor(history, category, subject) {
    function pick(match, need, full) {
      var r = (history || []).filter(function (h) { return h && h.estimated_minutes > 0 && h.actual_minutes > 0 && match(h); })
        .slice(-20).map(function (h) { return h.actual_minutes / h.estimated_minutes; }).sort(function (a, b) { return a - b; });
      if (r.length < need) return null;
      var median = r.length % 2 ? r[(r.length - 1) / 2] : (r[r.length / 2 - 1] + r[r.length / 2]) / 2;
      return { ratio: round2(clamp(1 + (median - 1) * Math.min(1, r.length / full), 0.5, 2.5)), samples: r.length };
    }
    var got;
    if (subject) {
      got = pick(function (h) { return (h.subject || subjectKey(h.title)) === subject; }, 2, 6);
      if (got) { got.level = 'subject'; return got; }
    }
    if (category) {
      got = pick(function (h) { return h.category === category; }, 3, 10);
      if (got) { got.level = 'category'; return got; }
    }
    got = pick(function () { return true; }, 3, 10);
    if (got) got.level = 'all';
    return got;
  }

  var GOAL_PRIORITY_WEIGHT = { urgent: 1.6, high: 1.3, medium: 1, low: 0.7 };
  var DEFAULT_GOALS = [
    { id: 'default_sport', title: 'İdman', category: 'sport', weekly_minutes: 150, done_minutes: 0 },
    { id: 'default_growth', title: 'Özünüinkişaf (oxu)', category: 'growth', weekly_minutes: 120, done_minutes: 0 }
  ];
  function goalScore(g, now) {
    var remaining = Math.max(0, (g.weekly_minutes || 0) - (g.done_minutes || 0)), urg = 1;
    if (g.deadline && g.deadline >= now) { var days = (g.deadline - now) / DAY; if (days <= 14) urg = 1 + (14 - days) / 7; }
    return remaining * urg * (GOAL_PRIORITY_WEIGHT[g.priority || 'medium'] || 1);
  }
  /**
   * Split free time by its length (backend slots.py): <15 nothing, 15-29 review (<=25), 30-49 sport when a
   * sport goal needs time else a 25 min review, 50-99 a 50 min focus, >=100 90 min deep work; a goal that
   * already got a block today ranks lower and gets at most 3 blocks a day; 10 minutes
   * stay free after a block and the rest is filled the same way. free [{start,end}], goals with
   * weekly_minutes, done_minutes, deadline, priority. Suggestions only; nothing is saved.
   */
  function suggestFreeTime(free, goals, now) {
    var pool = (goals && goals.length ? goals : DEFAULT_GOALS).filter(function (g) { return g.active === undefined || g.active === null || !!g.active; })
      .map(function (g) { return Object.assign({}, g); });
    var out = [], used = {};
    function top(sport) {
      var ranked = pool.slice().sort(function (a, b) {
        var d = goalScore(b, now) / (1 + (used[String(b.id)] || 0)) - goalScore(a, now) / (1 + (used[String(a.id)] || 0));
        return d !== 0 ? d : (String(a.id) < String(b.id) ? -1 : String(a.id) > String(b.id) ? 1 : 0);
      });
      for (var i = 0; i < ranked.length; i++) {
        var g = ranked[i];
        if (goalScore(g, now) <= 0 || (used[String(g.id)] || 0) >= 3) continue;
        if (sport === null || (g.category === 'sport') === sport) return g;
      }
      return null;
    }
    function place(start, minutes) {
      if (minutes < 15 || out.length >= 8) return;
      var g = null, kind = '', d = 0;
      if (minutes >= 100) { g = top(false) || top(null); kind = 'deep'; d = 90; }
      else if (minutes >= 50) { g = top(false) || top(null); kind = 'focus'; d = 50; }
      else if (minutes >= 30) {
        g = top(true);
        if (g) { kind = 'sport'; d = Math.min(45, minutes - minutes % 5); } else { g = top(false); kind = 'review'; d = 25; }
      } else { g = top(false); kind = 'review'; d = Math.min(25, minutes - minutes % 5); }
      if (!g || d <= 0) return;
      if ((kind === 'deep' || kind === 'focus') && g.category === 'sport') { kind = 'sport'; d = Math.min(d, 60); }
      out.push({ start: start, end: start + d * MIN, minutes: d, kind: kind, goal_id: g.id, title: kind === 'review' ? 'Təkrar: ' + g.title : g.title });
      g.done_minutes = (g.done_minutes || 0) + d;
      used[String(g.id)] = (used[String(g.id)] || 0) + 1;
      var rest = minutes - d - 10;
      if (rest >= 15) place(start + (d + 10) * MIN, rest);
    }
    (free || []).slice().sort(function (a, b) { return a.start - b.start; }).forEach(function (iv) {
      var s = Math.max(iv.start, now);
      s = s + ((5 * MIN - (s % (5 * MIN))) % (5 * MIN));
      if (iv.end - s >= 15 * MIN) place(s, Math.floor((iv.end - s) / MIN));
    });
    return out;
  }

  /** Duration estimate with a range. An explicit estimate is kept; a learned correction is only suggested. */
  function estimateDuration(t, history, difficulty) {
    var learned = learnedRatioFor(history, t.category, subjectKey(t.title));
    if (t.estimated_minutes > 0) {
      var e = t.estimated_minutes;
      var out = { minutes: e, min: roundTo(e * 0.8, 5), max: roundTo(e * 1.3, 5), confidence: 0.9, source: 'explicit' };
      if (learned && Math.abs(learned.ratio - 1) >= 0.15) { out.suggested_minutes = roundTo(e * learned.ratio, 5); out.learned_ratio = learned.ratio; }
      return out;
    }
    var subs = (t.subtasks || []).filter(function (x) { return x && x.estimated_minutes > 0; });
    if (subs.length && subs.length === (t.subtasks || []).length) {
      var sum = subs.reduce(function (a, x) { return a + x.estimated_minutes; }, 0);
      return { minutes: sum, min: roundTo(sum * 0.8, 5), max: roundTo(sum * 1.4, 5), confidence: 0.6, source: 'subtasks' };
    }
    var kind = activityOf(t.title);
    if (kind) {
      // A known kind of errand has a usual length (barber 45 min); the user's own history for it wins.
      var km = kind.minutes, ksrc = 'kind', kconf = 0.55;
      if (learned && learned.level === 'subject') { km *= learned.ratio; ksrc = 'learned'; kconf = round2(0.6 + Math.min(0.25, learned.samples * 0.03)); }
      km = roundTo(Math.max(10, km), 5);
      return { minutes: km, min: roundTo(km * 0.7, 5), max: roundTo(km * 1.5, 5), confidence: kconf, source: ksrc, kind: kind.kind };
    }
    var level = (difficulty || classifyDifficulty(t, history)).level;
    var m = (CATEGORY_BASE_MINUTES[t.category] || 45) * DIFFICULTY_FACTOR[level];
    var source = 'estimated', conf = 0.35;
    if (learned) { m *= learned.ratio; source = 'learned'; conf = round2(0.45 + Math.min(0.3, learned.samples * 0.03)); }
    m = roundTo(Math.max(10, m), 5);
    return { minutes: m, min: roundTo(m * 0.6, 5), max: roundTo(m * 1.6, 5), confidence: conf, source: source };
  }

  /**
   * Explainable priority score 0..100 (not deadline alone): the user's priority, urgency as
   * slack (time left minus work left), importance words, tasks waiting for this one and
   * difficulty (hard work with a deadline should start early). reasons[] lists every factor.
   */
  function priorityScore(t, nowMs, ctx) {
    ctx = ctx || {};
    var reasons = [], base = PRIORITY_POINTS[t.priority] || PRIORITY_POINTS.medium, score = base;
    reasons.push({ factor: 'priority', points: base, value: t.priority || 'medium' });
    var work = t.estimated_minutes > 0 ? t.estimated_minutes : estimateDuration(t, ctx.history).minutes;
    var remaining = Math.max(0, work - (t.done_minutes || 0));
    if (t.deadline != null) {
      var hoursLeft = (t.deadline - nowMs) / HOUR;
      var slack = hoursLeft - remaining / 60 * 3; // roughly a third of the remaining hours are usable for focused work
      var u = hoursLeft <= 0 ? 35 : slack <= 0 ? 32 : slack < 24 ? 25 : slack < 72 ? 15 : slack < 168 ? 8 : 3;
      score += u;
      reasons.push({ factor: hoursLeft <= 0 ? 'overdue' : 'deadline', points: u, value: Math.round(hoursLeft) });
    }
    if (IMPORTANT_WORDS.test(textOf(t))) { score += 8; reasons.push({ factor: 'importance', points: 8 }); }
    var waiting = (ctx.tasks || []).filter(function (o) { return o.depends_on && o.depends_on.indexOf(t.id) >= 0 && isOpenTask(o); }).length;
    if (waiting) { var w = Math.min(15, 5 * waiting); score += w; reasons.push({ factor: 'blocks_others', points: w, value: waiting }); }
    var level = (ctx.difficulty || classifyDifficulty(t, ctx.history)).level;
    if (level >= 4 && t.deadline != null) { score += 4; reasons.push({ factor: 'start_hard_work_early', points: 4 }); }
    score = Math.min(100, score);
    return { score: score, label: score >= 70 ? 'critical' : score >= 50 ? 'high' : score >= 30 ? 'medium' : 'low', reasons: reasons };
  }

  function explainPriority(p, lang) {
    var en = lang === 'en';
    var names = en
      ? { priority: 'your priority', deadline: 'deadline', overdue: 'overdue', importance: 'important', blocks_others: 'other tasks wait for it', start_hard_work_early: 'difficult, start early' }
      : { priority: 'prioritet', deadline: 'son tarix', overdue: 'gecikib', importance: 'vacib', blocks_others: 'başqa tapşırıqlar bunu gözləyir', start_hard_work_early: 'çətindir, tez başla' };
    return p.reasons.map(function (r) {
      var extra = r.factor === 'deadline' ? (en ? ' in ' + r.value + ' h' : ' ' + r.value + ' saat sonra') : r.factor === 'priority' ? ' (' + r.value + ')' : '';
      return names[r.factor] + extra + ' +' + r.points;
    }).join(', ');
  }

  /* Subtask templates: [English, Azerbaijani, share of the total time]. */
  var DECOMPOSE_TEMPLATES = [
    { test: /\b(presentation|slides|talk)\b|təqdimat|slayd/, steps: [['Research the topic', 'Mövzunu araşdır', 0.25], ['Select the main arguments', 'Əsas fikirləri seç', 0.1], ['Organize the structure', 'Strukturu qur', 0.1], ['Prepare the slides', 'Slaydları hazırla', 0.3], ['Review the visuals', 'Vizualları yoxla', 0.1], ['Rehearse the presentation', 'Təqdimatı məşq et', 0.15]] },
    { test: /\b(exam|test|quiz|midterm)\b|imtahan/, steps: [['List the topics', 'Mövzuları siyahıla', 0.05], ['Study the material', 'Materialı öyrən', 0.5], ['Practice problems', 'Məsələlər həll et', 0.3], ['Review weak points', 'Zəif yerləri təkrarla', 0.15]] },
    { test: /\b(essay|report|paper|thesis|article)\b|referat|hesabat|məqalə|esse/, steps: [['Collect sources', 'Mənbələri topla', 0.25], ['Write an outline', 'Plan qur', 0.1], ['Write the first draft', 'İlk qaralamanı yaz', 0.4], ['Revise and edit', 'Düzəliş et', 0.15], ['Final check and submit', 'Son yoxlama və təhvil', 0.1]] },
    { test: /\b(research|investigate)\b|araşdır|tədqiq/, steps: [['Define the questions', 'Sualları müəyyənləşdir', 0.1], ['Find sources', 'Mənbələri tap', 0.25], ['Read and take notes', 'Oxu və qeyd et', 0.4], ['Summarize the findings', 'Nəticələri ümumiləşdir', 0.25]] },
    { test: /\b(program|programming|code|coding|app|implement|develop)\b|proqram|kod/, steps: [['Understand the requirements', 'Tələbləri anla', 0.1], ['Design the solution', 'Həlli planla', 0.15], ['Implement', 'Kodu yaz', 0.45], ['Test and fix', 'Test et və düzəlt', 0.2], ['Clean up and submit', 'Səliqəyə sal və təhvil ver', 0.1]] },
    { test: /\b(project|assignment|homework|coursework)\b|layihə|tapşırıq|ev işi/, steps: [['Read the requirements', 'Tələbləri oxu', 0.1], ['Plan the work', 'İşi planla', 0.1], ['Do the main work', 'Əsas işi gör', 0.55], ['Review', 'Yoxla', 0.15], ['Submit', 'Təhvil ver', 0.1]] }
  ];

  /**
   * Splits a large task into ordered, dependent steps (each waits for the previous one). Trivial
   * tasks (under 45 min) and tasks without a recognizable kind are not split unless opts.force.
   * Returns proposals only: the caller shows them for editing before anything is saved.
   */
  function decompose(t, opts) {
    opts = opts || {};
    var lang = opts.lang || 'az';
    var total = t.estimated_minutes > 0 ? t.estimated_minutes : estimateDuration(t, opts.history).minutes;
    var s = textOf(t), tpl = null;
    for (var i = 0; i < DECOMPOSE_TEMPLATES.length; i++) if (DECOMPOSE_TEMPLATES[i].test.test(s)) { tpl = DECOMPOSE_TEMPLATES[i]; break; }
    if (!tpl && (opts.force || total >= 180)) tpl = { steps: [['Plan', 'Planla', 0.15], ['Do the work', 'İşi gör', 0.7], ['Review', 'Yoxla', 0.15]] };
    if (!tpl) return { subtasks: [], reason: 'no_pattern', total_minutes: total };
    if (total < 45 && !opts.force) return { subtasks: [], reason: 'too_small', total_minutes: total };
    var steps = tpl.steps.map(function (st, k) {
      return { title: lang === 'en' ? st[0] : st[1], estimated_minutes: Math.max(5, Math.round(total * st[2] / 5) * 5), order: k,
        depends_on_order: k > 0 ? k - 1 : null, source: 'template' };
    });
    var diff = total - steps.reduce(function (a, x) { return a + x.estimated_minutes; }, 0);
    if (diff) { var big = steps.reduce(function (a, x) { return x.estimated_minutes > a.estimated_minutes ? x : a; }, steps[0]); big.estimated_minutes = Math.max(5, big.estimated_minutes + diff); }
    return { subtasks: steps, reason: 'template', total_minutes: total };
  }

  /** Everything the planner infers about one task, with provenance. */
  function analyzeTask(t, ctx) {
    ctx = ctx || {};
    var nowMs = ctx.now instanceof Date ? ctx.now.getTime() : (ctx.now || Date.now());
    var difficulty = classifyDifficulty(t, ctx.history);
    var duration = estimateDuration(t, ctx.history, difficulty);
    var priority = priorityScore(t, nowMs, { history: ctx.history, tasks: ctx.tasks, difficulty: difficulty });
    var energy = t.energy || (difficulty.level >= 4 ? 'high' : difficulty.level <= 2 ? 'low' : 'medium');
    return {
      task_id: t.id, difficulty: difficulty, duration: duration, priority: priority,
      priority_text: explainPriority(priority, ctx.lang || 'az'),
      energy: energy, energy_source: t.energy ? 'explicit' : 'estimated',
      deadline_source: t.deadline != null ? 'explicit' : 'unknown',
      can_split: decompose(t, { lang: ctx.lang, history: ctx.history }).subtasks.length > 0
    };
  }

  /** Stable order in which every task comes after its open prerequisites (cycles are left as they are). */
  function orderByDependencies(sorted, taskById) {
    var placed = {}, out = [], pending = sorted.slice(), guard = 0;
    while (pending.length && guard++ < 10000) {
      var progressed = false;
      for (var i = 0; i < pending.length; i++) {
        var t = pending[i];
        var ready = (t.depends_on || []).every(function (d) {
          var dt = taskById[d];
          return !dt || !isOpenTask(dt) || placed[d] || !pending.some(function (p) { return p.id === d; });
        });
        if (ready) { out.push(t); placed[t.id] = true; pending.splice(i, 1); progressed = true; break; }
      }
      if (!progressed) { out = out.concat(pending); break; } // dependency cycle: keep the remaining order
    }
    return out;
  }

  /**
   * Quality of a plan (schedule()/plan() result). Hard violations make it invalid:
   * overlapping sessions, sessions outside working hours, after a deadline (unless allowed)
   * or before a prerequisite ends. Soft signals: short breaks, overloaded days, unscheduled
   * work, deadline risk and low-confidence estimates.
   */
  function evaluate(result, input) {
    var prefs = Object.assign({}, DEFAULT_PREFS, result.prefs || input.prefs || {});
    var nowMs = input.now instanceof Date ? input.now.getTime() : (input.now || Date.now());
    var taskById = {}; (input.tasks || []).forEach(function (t) { taskById[t.id] = t; });
    var allowLate = {}; (input.allowLate || []).forEach(function (id) { allowLate[id] = true; });
    var blocks = (result.keep || []).filter(function (b) { return b.status !== 'done' && b.status !== 'skipped' && b.end_at > nowMs; })
      .concat(result.add || []).sort(function (a, b) { return a.start_at - b.start_at; });
    var occ = expandEvents(input.events, sod(nowMs) - DAY, addDays(sod(nowMs), prefs.horizonDays + 1), prefs).filter(function (o) { return blocksTime(o.event); });
    var q = { overlaps: 0, event_overlaps: 0, outside_hours: 0, after_deadline: 0, dependency_violations: 0, short_breaks: 0,
      overloaded_days: [], unscheduled_minutes: 0, deadline_risks: 0, low_confidence: [] };
    var ds = hm(prefs.dayStart), de = hm(prefs.dayEnd), lastEnd = {}, perDay = {};
    for (var i = 0; i < blocks.length; i++) {
      var b = blocks[i];
      if (i > 0 && blocks[i - 1].end_at > b.start_at) q.overlaps++;
      else if (i > 0 && b.start_at - blocks[i - 1].end_at < prefs.breakMinutes * MIN && sod(b.start_at) === sod(blocks[i - 1].end_at)) q.short_breaks++;
      if (!b.locked && occ.some(function (o) { return overlaps({ start: b.start_at, end: b.end_at }, o); })) q.event_overlaps++;
      var day = sod(b.start_at), win = prefs.waking ? windowFor(day, prefs) : [ds, de];
      if (!win || b.start_at < atTime(day, win[0][0], win[0][1]) || b.end_at > atTime(day, win[1][0], win[1][1])) q.outside_hours++;
      var t = taskById[b.task_id];
      if (t && t.deadline != null && t.deadline > nowMs && b.end_at > t.deadline && !allowLate[t.id]) q.after_deadline++;
      perDay[day] = (perDay[day] || 0) + (b.end_at - b.start_at) / MIN;
      lastEnd[b.task_id] = Math.max(lastEnd[b.task_id] || 0, b.end_at);
    }
    blocks.forEach(function (b) {
      var t = taskById[b.task_id];
      (t && t.depends_on || []).forEach(function (d) { if (lastEnd[d] && b.start_at < lastEnd[d]) q.dependency_violations++; });
    });
    var limit = prefs.maxFocusMinutesPerDay || 6 * 60;
    Object.keys(perDay).sort().forEach(function (d) { if (perDay[d] > limit) q.overloaded_days.push({ day: +d, minutes: Math.round(perDay[d]) }); });
    (result.unscheduled || []).forEach(function (u) { q.unscheduled_minutes += u.short_minutes || 0; });
    (result.conflicts || []).forEach(function (c) { if (c.type === 'deadline_at_risk') { q.deadline_risks++; q.unscheduled_minutes += c.short_minutes || 0; } });
    var analysis = result.analysis || {};
    Object.keys(analysis).sort().forEach(function (id) { if (analysis[id].duration.confidence < 0.5) q.low_confidence.push(id); });
    q.valid = q.overlaps === 0 && q.event_overlaps === 0 && q.outside_hours === 0 && q.after_deadline === 0 && q.dependency_violations === 0;
    q.score = Math.max(0, 100 - 25 * (q.overlaps + q.event_overlaps + q.outside_hours + q.after_deadline + q.dependency_violations)
      - 3 * q.short_breaks - 10 * q.overloaded_days.length - 10 * q.deadline_risks - Math.min(20, Math.round(q.unscheduled_minutes / 30)) - 2 * q.low_confidence.length);
    return q;
  }

  /**
   * Is there enough time? Compares the work still needed with the genuinely free working time
   * (after events, buffers and the reserve), overall and before each deadline. Never pretends
   * that more time exists than is available.
   */
  function capacityReport(tasks, events, nowMs, prefs) {
    prefs = Object.assign({}, DEFAULT_PREFS, prefs || {});
    var start = ceilTo(nowMs, prefs.granularityMinutes), end = addDays(sod(nowMs), prefs.horizonDays + 1);
    var occ = expandEvents(events, sod(nowMs) - DAY, end, prefs).filter(function (o) { return blocksTime(o.event); });
    var buf = prefs.eventBufferMinutes * MIN;
    var busy = occ.map(function (o) { return { start: o.start - buf, end: o.end + buf }; });
    var free = freeIntervals(busy, start, end, prefs);
    var keepShare = 1 - (prefs.reservePercent || 0) / 100;
    function freeBefore(limit) {
      return Math.floor(free.reduce(function (a, f) { return a + Math.max(0, Math.min(f.end, limit) - f.start); }, 0) / MIN * keepShare);
    }
    var open = (tasks || []).filter(isOpenTask);
    var needAll = open.reduce(function (a, t) { return a + Math.max(0, (t.estimated_minutes || 0) - (t.done_minutes || 0)); }, 0);
    var shortages = [], seen = 0;
    open.filter(function (t) { return t.deadline != null && t.deadline > nowMs; }).sort(function (a, b) { return a.deadline - b.deadline; }).forEach(function (t) {
      seen += Math.max(0, (t.estimated_minutes || 0) - (t.done_minutes || 0));
      var avail = freeBefore(t.deadline);
      if (seen > avail) shortages.push({ task_id: t.id, deadline: t.deadline, needed_minutes: seen, available_minutes: avail, short_minutes: seen - avail });
    });
    var today = freeBefore(addDays(sod(nowMs), 1));
    return { needed_minutes: needAll, available_minutes: freeBefore(end), available_today_minutes: today,
      short_minutes: Math.max(0, needAll - freeBefore(end)), shortages: shortages, unestimated: open.filter(function (t) { return !(t.estimated_minutes > 0); }).map(function (t) { return t.id; }) };
  }

  /** Defaults that plan() turns on: 15% flexible time, long break after 2 h of hard work, hard work in the morning. */
  var PLAN_PREFS = { reservePercent: 15, maxDeepMinutesInRow: 120, longBreakMinutes: 20, peakStart: '09:00', peakEnd: '13:00', orderBy: 'score', maxFocusMinutesPerDay: 360 };

  /**
   * plan(input) -> schedule() result + { analysis, quality, capacity, estimated }.
   * Like schedule() (same input) but every task is analyzed first: missing durations are filled
   * with an ESTIMATE (listed in 'estimated', shown as approximate, never saved as the user's own
   * estimate) unless input.useEstimates === false; tasks are ordered by the explainable score;
   * demanding work gets energy-aware placement and long breaks; part of each day stays free.
   */
  function plan(input) {
    var prefs = Object.assign({}, DEFAULT_PREFS, PLAN_PREFS, input.prefs || {});
    var nowMs = input.now instanceof Date ? input.now.getTime() : (input.now || Date.now());
    var lang = input.lang || 'az', analysis = {}, estimated = [];
    var all = input.tasks || [];
    var tasks = all.map(function (t) {
      if (!isOpenTask(t)) return t;
      var a = analyzeTask(t, { now: nowMs, history: input.history, tasks: all, lang: lang });
      analysis[t.id] = a;
      var copy = Object.assign({}, t, { _score: a.priority.score, _deep: a.energy === 'high' });
      if (!(t.estimated_minutes > 0) && input.useEstimates !== false) { copy.estimated_minutes = a.duration.minutes; estimated.push(t.id); }
      return copy;
    });
    var r = schedule(Object.assign({}, input, { tasks: tasks, prefs: prefs }));
    r.analysis = analysis;
    r.estimated = estimated;
    r.capacity = capacityReport(tasks, input.events, nowMs, prefs);
    r.quality = evaluate(r, Object.assign({}, input, { tasks: tasks, prefs: prefs }));
    return r;
  }

  /**
   * Adaptive replanning. change.type:
   *   'overrun'  {block_id, actual_minutes}  a session took longer: recorded as done, its real time is busy, later work moves
   *   'early'    {block_id, actual_minutes}  finished early: recorded, the freed time stays free (nothing else moves)
   *   'missed'   {block_id}                  skipped: its time is re-planned
   *   'urgent'   {task}                      a new urgent task is added and placed first
   *   'deadline' {task_id, deadline}
   *   'cancel_event' {event_id}              the user cancelled it (only that occurrence list is ignored here)
   *   'unavailable' {start, end, label}      the user is busy then
   *   'move_unfinished' {to: 'tomorrow'}     today's unfinished sessions move to tomorrow or later
   * Completed sessions, pinned sessions and fixed events are never moved. Returns
   * { plan, diff: {moved, added, dropped, unchanged}, summary, undo: {blocks}, history_entry }.
   */
  function replan(input, change) {
    var en = (input.lang || 'az') === 'en';
    var nowMs = input.now instanceof Date ? input.now.getTime() : (input.now || Date.now());
    var blocks = (input.blocks || []).map(function (b) { return Object.assign({}, b); });
    var tasks = (input.tasks || []).map(function (t) { return Object.assign({}, t); });
    var events = (input.events || []).slice();
    var next = Object.assign({}, input, { blocks: blocks, tasks: tasks, events: events, now: nowMs });
    next.busy = (input.busy || []).slice();
    next.boost = (input.boost || []).slice();
    next.notBefore = Object.assign({}, input.notBefore || {});
    next.release = (input.release || []).slice();
    var byId = function (list, id) { for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i]; return null; };
    var history = null;
    var b = change.block_id ? byId(blocks, change.block_id) : null;
    if ((change.type === 'overrun' || change.type === 'early') && b) {
      var t = byId(tasks, b.task_id);
      var planned = Math.round((b.end_at - b.start_at) / MIN);
      var actualEnd = b.start_at + change.actual_minutes * MIN;
      b.status = 'done'; b.end_at = actualEnd; b.locked = 1;
      if (change.type === 'overrun') next.busy.push({ start: b.start_at, end: actualEnd, label: t ? t.title : '' });
      if (t) history = { task_id: t.id, category: t.category, estimated_minutes: planned, actual_minutes: change.actual_minutes };
    } else if (change.type === 'missed' && b) {
      b.status = 'skipped';
    } else if (change.type === 'urgent' && change.task) {
      tasks.push(Object.assign({ status: 'todo', priority: 'urgent' }, change.task));
      next.boost.push(change.task.id);
    } else if (change.type === 'deadline') {
      var td = byId(tasks, change.task_id); if (td) td.deadline = change.deadline;
    } else if (change.type === 'cancel_event') {
      next.events = events.filter(function (e) { return e.id !== change.event_id; });
    } else if (change.type === 'unavailable') {
      next.busy.push({ start: change.start, end: change.end, label: change.label });
    } else if (change.type === 'move_unfinished') {
      var tomorrow = addDays(sod(nowMs), 1), ds = hm((input.prefs && input.prefs.dayStart) || DEFAULT_PREFS.dayStart);
      blocks.forEach(function (x) {
        if (x.status === 'done' || x.status === 'skipped' || x.locked) return;
        if (x.end_at > nowMs && sod(x.start_at) === sod(nowMs)) { next.release.push(x.id); next.notBefore[x.task_id] = atTime(tomorrow, ds[0], ds[1]); }
      });
    }
    var before = blocks.filter(function (x) { return x.status !== 'done' && x.status !== 'skipped' && x.end_at > nowMs; });
    var r = plan(next);
    var removed = r.remove.map(function (id) { return byId(before, id) || byId(blocks, id); }).filter(Boolean);
    var addedLeft = r.add.slice(), moved = [], dropped = [];
    removed.forEach(function (old) {
      var k = -1;
      for (var i = 0; i < addedLeft.length; i++) if (addedLeft[i].task_id === old.task_id) { k = i; break; }
      if (k >= 0) { moved.push({ task_id: old.task_id, block_id: old.id, from: { start_at: old.start_at, end_at: old.end_at }, to: { start_at: addedLeft[k].start_at, end_at: addedLeft[k].end_at } }); addedLeft.splice(k, 1); }
      else dropped.push({ task_id: old.task_id, block_id: old.id, start_at: old.start_at, end_at: old.end_at });
    });
    var diff = { moved: moved, added: addedLeft, dropped: dropped, unchanged: r.keep.filter(function (x) { return x.status !== 'done' && x.status !== 'skipped' && x.end_at > nowMs; }).length };
    var summary = en
      ? (moved.length + ' session(s) moved, ' + addedLeft.length + ' added, ' + dropped.length + ' removed; ' + diff.unchanged + ' unchanged.')
      : (moved.length + ' sessiya köçürüldü, ' + addedLeft.length + ' əlavə edildi, ' + dropped.length + ' silindi; ' + diff.unchanged + ' dəyişmədi.');
    return { plan: r, diff: diff, summary: summary, undo: { blocks: input.blocks || [], tasks: input.tasks || [] }, history_entry: history, blocks: blocks, tasks: tasks };
  }

  /* Commands (not tasks) recognised in free text, so "Move the unfinished tasks to tomorrow" never becomes a task. */
  var NUMBER_WORDS = { one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8, bir: 1, iki: 2, 'üç': 3, 'dörd': 4, 'beş': 5, 'altı': 6, yeddi: 7, 'səkkiz': 8 };
  function numberOf(w) { return /^\d+$/.test(w) ? parseInt(w, 10) : (NUMBER_WORDS[w] || null); }
  function detectIntent(clause) {
    var s = lower(clause);
    if (/\b(move|shift|push|postpone|carry over)\b[^.]*\b(unfinished|remaining|incomplete|undone|rest|leftover)\b|(tamamlanmamış|bitməmiş|qalan)[^.]*(sabaha|keçir|köçür)/.test(s))
      return { type: 'move_unfinished', to: /\b(tomorrow)\b|sabah/.test(s) ? 'tomorrow' : 'later' };
    if (/\b(reorganize|reorganise|replan|re-plan|rearrange|reschedule)\b|\bcan(?:not|'t)\s+(?:finish|complete|do)\s+everything\b|yenidən (planla|təşkil|qur)|hamısını (çatdıra|bitirə|edə) bilmirəm/.test(s))
      return { type: 'replan' };
    if (/\b(divide|split|break)\b[^.]*\b(steps|parts|smaller|subtasks|pieces|down)\b|(addımlara|hissələrə|mərhələlərə) (böl|ayır)/.test(s))
      return { type: 'decompose' };
    var hours = s.match(/\b(?:only|just)\s+(\d+|one|two|three|four|five|six|seven|eight)\s+hours?\b|(?:cəmi|yalnız|ancaq)\s+(\d+|bir|iki|üç|dörd|beş|altı|yeddi|səkkiz)\s+saat/);
    if (hours) {
      var cnt = s.match(/\b(\d+|two|three|four|five|six)\s+(?:assignments|tasks|homeworks|projects)\b|(\d+|iki|üç|dörd|beş|altı)\s+(?:tapşırıq|ev işi|layihə)/);
      return { type: 'capacity', minutes: numberOf(hours[1] || hours[2]) * 60, count: cnt ? numberOf(cnt[1] || cnt[2]) : null };
    }
    return null;
  }

  var api = {
    DEFAULT_PREFS: DEFAULT_PREFS, parse: parse, schedule: schedule, expandEvents: expandEvents, freeIntervals: freeIntervals,
    dayAgenda: dayAgenda, weekOverview: weekOverview, startOfWeek: startOfWeek, upcomingDeadlines: upcomingDeadlines,
    overdueTasks: overdueTasks, completedTasks: completedTasks, byPriority: byPriority, deadlineReminders: deadlineReminders,
    blockReminder: blockReminder, eventReminder: eventReminder, nextDue: nextDue, categorize: categorize, priorityOf: priorityOf,
    findDuration: findDuration, findTime: findTime, findDate: findDate, splitClauses: splitClauses, fmtWhen: fmtWhen,
    fmtMinutes: fmtMinutes, fmtClock: fmtClock, blocksTime: blocksTime, windowFor: windowFor, sod: sod, addDays: addDays, blockId: blockId, eventEnd: eventEnd, MIN: MIN, HOUR: HOUR, DAY: DAY,
    // Task intelligence and the schedule engine (Phases 2-3)
    PLAN_PREFS: PLAN_PREFS, classifyDifficulty: classifyDifficulty, learnedRatio: learnedRatio, estimateDuration: estimateDuration,
    // Smart schedule (same rules as backend app/intelligence/smart)
    foldAz: foldAz, subjectKey: subjectKey, learnedRatioFor: learnedRatioFor, goalScore: goalScore, suggestFreeTime: suggestFreeTime,
    priorityScore: priorityScore, explainPriority: explainPriority, decompose: decompose, analyzeTask: analyzeTask,
    evaluate: evaluate, capacityReport: capacityReport, plan: plan, replan: replan, detectIntent: detectIntent,
    // What an item is and when it can happen
    activityKind: activityKind, isDayOnly: isDayOnly, learnedTimeFor: learnedTimeFor, timeRules: timeRules
  };
  // Always register the global (WebView / bundled builds) and export for CommonJS (tests).
  root.CahangirPlanner = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
