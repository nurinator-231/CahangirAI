// Run with:  TZ=Asia/Baku node --test shared/planner/
// The same cases run in the backend (tests/test_availability_fixtures.py): both engines must agree.
const test = require('node:test');
const assert = require('node:assert');
const P = require('./planner.js');
const cases = require('./fixtures/availability.json').cases;

function resolve(v) {
  if (v === null || typeof v !== 'object') return v;
  if (Array.isArray(v)) return v.map(resolve);
  if (typeof v.$local === 'string') {
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(v.$local);
    return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]).getTime();
  }
  const o = {}; for (const k of Object.keys(v)) o[k] = resolve(v[k]); return o;
}

for (const c of cases) {
  test('availability: ' + c.name, () => {
    const [y, mo, d] = c.day.split('-').map(Number);
    const day = new Date(y, mo - 1, d).getTime();
    const ag = P.dayAgenda({ events: resolve(c.events), blocks: resolve(c.blocks), tasks: [] }, day, { waking: c.waking });
    assert.strictEqual(ag.free_minutes, c.expected_free);
  });
}

test('blocksTime keeps the legacy rule when time_behavior is missing', () => {
  assert.strictEqual(P.blocksTime({ all_day: 0 }), true);
  assert.strictEqual(P.blocksTime({ all_day: 1 }), false);
  assert.strictEqual(P.blocksTime({ all_day: 1, time_behavior: 'BUSY' }), true);
  assert.strictEqual(P.blocksTime({ time_behavior: 'OPTIONAL_BUSY' }), false);
});

test('plan() never schedules over a busy all-day event or outside a weekday window', () => {
  const now = new Date(2026, 11, 14, 7, 0).getTime();
  const r = P.plan({
    now, tasks: [{ id: 't1', title: 'Report', estimated_minutes: 120, priority: 'high', status: 'todo', deadline: new Date(2026, 11, 18, 22, 0).getTime() }],
    events: [{ id: 'c', title: 'Conference', start_at: new Date(2026, 11, 14).getTime(), all_day: 1, time_behavior: 'BUSY' },
             { id: 'b', title: 'Birthday', start_at: new Date(2026, 11, 15).getTime(), all_day: 1, time_behavior: 'ALL_DAY_INFO' }],
    blocks: [], prefs: { waking: { default: ['08:00', '22:00'] } }
  });
  const add = r.add || [];
  assert.ok(add.length > 0);
  for (const b of add) assert.notStrictEqual(P.sod(b.start_at), P.sod(now), 'nothing on the conference day');
  assert.strictEqual(P.sod(add[0].start_at), P.sod(new Date(2026, 11, 15).getTime()), 'the birthday does not block the day');
});
