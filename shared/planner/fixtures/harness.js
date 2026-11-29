/* Cahangir planner fixture harness (ES5, no dependencies).
 *
 * Loaded after planner.js by every JavaScript engine that runs the planner (Node in
 * CahangirAI, Rhino in Cahangir Launcher). A case describes a call with engine-independent
 * arguments; {"$local": "YYYY-MM-DDTHH:MM"} is resolved with new Date(y, m, d, h, mi) in the
 * engine's local time zone, so local-calendar behaviour is exercised too. The result is
 * canonical JSON (sorted keys), so outputs can be compared byte for byte across engines.
 */
(function (root) {
  'use strict';
  var P = root.CahangirPlanner;

  function resolve(v) {
    if (v === null || typeof v !== 'object') return v;
    if (Object.prototype.toString.call(v) === '[object Array]') return v.map(resolve);
    if (typeof v.$local === 'string') {
      var m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(v.$local);
      if (!m) throw new Error('bad $local ' + v.$local);
      return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]).getTime();
    }
    var out = {};
    for (var k in v) if (Object.prototype.hasOwnProperty.call(v, k)) out[k] = resolve(v[k]);
    return out;
  }

  function canonical(v) {
    if (v === undefined) return 'null';
    if (v === null || typeof v !== 'object') return JSON.stringify(v);
    if (Object.prototype.toString.call(v) === '[object Array]') return '[' + v.map(canonical).join(',') + ']';
    var keys = Object.keys(v).filter(function (k) { return v[k] !== undefined && typeof v[k] !== 'function'; }).sort();
    return '{' + keys.map(function (k) { return JSON.stringify(k) + ':' + canonical(v[k]); }).join(',') + '}';
  }

  var CALLS = {
    parse: function (a) { return P.parse(a[0], a[1], a[2]); },
    nextDue: function (a) { return P.nextDue(a[0], a[1], a[2]); },
    schedule: function (a) { return P.schedule(a[0]); },
    expandEvents: function (a) { return P.expandEvents(a[0], a[1], a[2], a[3]); },
    deadlineReminders: function (a) { return P.deadlineReminders(a[0], a[1], a[2], a[3]); },
    eventReminder: function (a) { return P.eventReminder(a[0], a[1], a[2]); },
    dayAgenda: function (a) { return P.dayAgenda(a[0], a[1], a[2]); },
    plan: function (a) { return P.plan(a[0]); },
    replan: function (a) { return P.replan(a[0], a[1]); },
    analyzeTask: function (a) { return P.analyzeTask(a[0], a[1]); },
    decompose: function (a) { return P.decompose(a[0], a[1]); },
    capacityReport: function (a) { return P.capacityReport(a[0], a[1], a[2], a[3]); }
  };

  /** Runs one case (a JSON string) and returns the canonical JSON of its result. */
  function run(caseJson) {
    var c = JSON.parse(caseJson);
    var fn = CALLS[c.call];
    if (!fn) throw new Error('unknown call ' + c.call);
    return canonical(fn(resolve(c.args)));
  }

  root.CahangirFixtures = { run: run, canonical: canonical, resolve: resolve };
  if (typeof module !== 'undefined' && module.exports) module.exports = root.CahangirFixtures;
})(typeof window !== 'undefined' ? window : globalThis);
