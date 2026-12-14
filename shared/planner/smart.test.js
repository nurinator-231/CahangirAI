// Run with:  TZ=Asia/Baku node --test shared/planner/
// The same cases run in the backend (tests/test_smart_fixtures.py): the phone and the server must agree.
const test = require('node:test');
const assert = require('node:assert');
const P = require('./planner.js');
const F = require('./fixtures/smart.json');

function resolve(v) {
  if (v === null || typeof v !== 'object') return v;
  if (Array.isArray(v)) return v.map(resolve);
  if (typeof v.$local === 'string') {
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(v.$local);
    return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]).getTime();
  }
  const o = {}; for (const k of Object.keys(v)) o[k] = resolve(v[k]); return o;
}

for (const c of F.subjects) {
  test('subjectKey: ' + c.title, () => assert.strictEqual(P.subjectKey(c.title), c.expected));
}
for (const c of F.ratio_cases) {
  test(`learnedRatioFor: ${c.category}/${c.subject}`, () => assert.deepStrictEqual(P.learnedRatioFor(F.ratio_history, c.category, c.subject), c.expected));
}
for (const c of F.slot_cases) {
  test('suggestFreeTime: ' + c.name, () => {
    const got = P.suggestFreeTime(resolve(c.free), resolve(c.goals), resolve(c.now))
      .map((x) => ({ start: x.start, end: x.end, minutes: x.minutes, kind: x.kind, goal_id: x.goal_id, title: x.title }));
    assert.deepStrictEqual(got, resolve(c.expected));
  });
}
test('estimateDuration learns per subject', () => {
  const history = [{ title: 'Fizika testi', category: 'study', estimated_minutes: 60, actual_minutes: 90 },
    { title: 'Fizikadan məsələ', category: 'study', estimated_minutes: 60, actual_minutes: 90 }];
  const est = P.estimateDuration({ title: 'Fizika imtahanına hazırlıq', category: 'study', estimated_minutes: 60 }, history);
  assert.ok(est.suggested_minutes > 60);
});
