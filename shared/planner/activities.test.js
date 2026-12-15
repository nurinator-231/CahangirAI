'use strict';
// What an item is and when it can happen (barber in the daytime, never at 23:59).
const test = require('node:test');
const assert = require('node:assert');
const P = require('./planner.js');
const F = require('./fixtures/smart.json');

const NOW = new Date(2026, 10, 14, 9, 0).getTime(); // Saturday 09:00
const at = (d, h, m = 0) => new Date(2026, 10, d, h, m).getTime();
const MIN = 60000;
const dayOnly = (d) => at(d, 23, 59);
const hhmm = (ms) => { const x = new Date(ms); return x.getHours() * 60 + x.getMinutes(); };

test('activity kinds from titles (shared fixture)', () => {
  for (const c of F.activities) {
    const k = P.activityKind(c.title);
    assert.equal(k ? k.kind : null, c.kind, c.title);
  }
});

test('a day-only deadline is recognised by its 23:59 marker', () => {
  assert.equal(P.isDayOnly(dayOnly(15)), true);
  assert.equal(P.isDayOnly(at(15, 18)), false);
  assert.equal(P.isDayOnly(null), false);
});

test('"barber tomorrow" is planned tomorrow in the daytime, not today and not at 23:59', () => {
  const tasks = [{ id: 'B', title: 'Bərbərə getmək', category: 'personal', priority: 'medium', status: 'todo', deadline: dayOnly(15) }];
  const r = P.plan({ tasks, events: [], blocks: [], now: NOW, lang: 'az' });
  assert.equal(r.add.length, 1);
  const b = r.add[0];
  assert.equal(new Date(b.start_at).getDate(), 15);
  assert.ok(hhmm(b.start_at) >= 10 * 60 && hhmm(b.end_at) <= 19 * 60, 'inside 10:00-19:00');
  assert.equal((b.end_at - b.start_at) / MIN, 45); // a barber visit's usual length
  assert.match(b.reason, /Bərbər/);
  assert.equal(r.estimated[0], 'B');
  assert.equal(r.analysis.B.duration.source, 'kind');
});

test('opening hours win over an early free morning and over evenings', () => {
  const events = [{ id: 'E', title: 'Dərs', start_at: at(16, 9), end_at: at(16, 14, 50), confirmed: 1 }];
  const tasks = [{ id: 'D', title: 'Stomatoloqa getmək', status: 'todo', priority: 'high', estimated_minutes: 60, deadline: dayOnly(16) }];
  const r = P.schedule({ tasks, events, blocks: [], now: NOW, lang: 'az' });
  assert.equal(r.add.length, 1);
  assert.equal(new Date(r.add[0].start_at).getDate(), 16);
  assert.ok(hhmm(r.add[0].start_at) >= 15 * 60 && hhmm(r.add[0].end_at) <= 17 * 60);
});

test('a doctor on Sunday does not fit: the deadline is reported at risk, nothing is placed at night', () => {
  const tasks = [{ id: 'D', title: 'Həkimə getmək', status: 'todo', priority: 'medium', estimated_minutes: 60, deadline: dayOnly(15) }];
  const r = P.schedule({ tasks, events: [], blocks: [], now: NOW, lang: 'az' });
  assert.equal(r.add.length, 0);
  assert.equal(r.conflicts[0].type, 'deadline_at_risk');
});

test('a call is placed in calling hours only', () => {
  const tasks = [{ id: 'C', title: 'Anama zəng et', status: 'todo', priority: 'medium', estimated_minutes: 15 }];
  const late = at(14, 21, 30);
  const r = P.schedule({ tasks, events: [], blocks: [], now: late, lang: 'az' });
  assert.equal(new Date(r.add[0].start_at).getDate(), 15);
  assert.ok(hhmm(r.add[0].start_at) >= 9 * 60);
});

test('things done outside end before you must be home (prefs.homeBy)', () => {
  const r = P.timeRules({ title: 'Marketdən çörək almaq' }, [], { homeBy: '20:00' }, 'az');
  assert.equal(r.to, 19 * 60 + 30);
  const r2 = P.timeRules({ title: 'Marketdən çörək almaq' }, [], { homeBy: '20:00', travelMinutes: 60 }, 'az');
  assert.equal(r2.to, 19 * 60);
  const call = P.timeRules({ title: 'Anama zəng et' }, [], { homeBy: '20:00' }, 'az');
  assert.equal(call.to, 21 * 60); // a call is not done outside
});

test('preferred_time and earliest_start are honoured', () => {
  const base = { status: 'todo', priority: 'medium', estimated_minutes: 60 };
  const r = P.schedule({ tasks: [
    { ...base, id: 'EV', title: 'Kitab oxumaq', preferred_time: 'evening' },
    { ...base, id: 'AT', title: 'Layihə', preferred_time: '16:00' },
    { ...base, id: 'ES', title: 'Hesabat', earliest_start: at(16, 12) }
  ], events: [], blocks: [], now: NOW, lang: 'az' });
  const by = (id) => r.add.find((b) => b.task_id === id);
  assert.ok(hhmm(by('EV').start_at) >= 17 * 60);
  assert.equal(by('AT').start_at, at(14, 16));
  assert.ok(by('ES').start_at >= at(16, 12));
});

test('the usual time is learned from history (2+ samples, median, 15-minute steps)', () => {
  const history = [{ title: 'Bərbər', start_minute: 16 * 60 }, { title: 'Saç kəsdirmək', start_minute: 16 * 60 + 30 }, { title: 'Fizika', start_minute: 8 * 60 }];
  assert.deepEqual(P.learnedTimeFor(history, { title: 'Bərbərə getmək' }), { minute: 16 * 60 + 15, samples: 2 });
  assert.equal(P.learnedTimeFor(history.slice(0, 1), { title: 'Bərbərə getmək' }), null);
  const r = P.plan({ tasks: [{ id: 'B', title: 'Bərbərə getmək', status: 'todo', priority: 'medium' }], events: [], blocks: [], now: NOW, lang: 'az', history });
  assert.equal(r.add[0].start_at, at(14, 16, 15));
  assert.match(r.add[0].reason, /adətən 16:15-da/);
});

test('subjects learn their time from sessions only, not from lessons on the calendar', () => {
  const lessons = [{ title: 'Fizika', start_minute: 9 * 60, from_event: true }, { title: 'Fizika', start_minute: 9 * 60, from_event: true }];
  assert.equal(P.learnedTimeFor(lessons, { title: 'Fizika ev işi' }), null);
  const sessions = [{ title: 'Fizika', start_minute: 18 * 60 }, { title: 'Fizika tapşırığı', start_minute: 18 * 60 + 30 }];
  assert.deepEqual(P.learnedTimeFor(sessions, { title: 'Fizika ev işi' }), { minute: 18 * 60 + 15, samples: 2 });
  // Past barber visits on the calendar do count for a barber task.
  assert.equal(P.learnedTimeFor([{ title: 'Bərbər', start_minute: 15 * 60, from_event: true }, { title: 'Bərbər', start_minute: 15 * 60, from_event: true }], { title: 'Bərbərə getmək' }).minute, 15 * 60);
});

test('a learned time outside the kind window is ignored', () => {
  const history = [{ title: 'Bərbər', start_minute: 22 * 60 }, { title: 'Bərbər', start_minute: 22 * 60 }];
  const r = P.timeRules({ title: 'Bərbər' }, history, {}, 'az');
  assert.equal(r.preferMinute, null);
});

test('day-only deadlines are all-day items in the day view; timed ones keep their time', () => {
  const data = { tasks: [
    { id: 'A', title: 'Bərbər', status: 'todo', deadline: dayOnly(15) },
    { id: 'B', title: 'Esse', status: 'todo', deadline: at(15, 18) }
  ], events: [], blocks: [] };
  const items = P.dayAgenda(data, at(15, 0)).items;
  const a = items.find((i) => i.id === 'A'), b = items.find((i) => i.id === 'B');
  assert.equal(a.all_day, true);
  assert.equal(a.day_only, true);
  assert.equal(b.all_day, undefined);
});

test('day-only deadline reminders: the evening before and the morning of the day, never 23:59', () => {
  const t = { id: 'A', title: 'Bərbər', status: 'todo', deadline: dayOnly(16) };
  const rs = P.deadlineReminders(t, NOW, { waking: { default: ['07:00', '23:00'] } }, 'az');
  assert.deepEqual(rs.map((r) => r.due), [at(15, 20), at(16, 7)]);
  assert.deepEqual(rs.map((r) => r.id), ['rem_dl_A_24h', 'rem_dl_A_2h']);
  assert.equal(rs[0].text, 'Sabah: Bərbər');
  assert.equal(rs[1].text, 'Bu gün: Bərbər');
  // Without waking hours: the day starts at dayStart (08:00).
  assert.equal(P.deadlineReminders(t, NOW)[1].due, at(16, 8));
});

test('tasks with no kind and no time rules are scheduled exactly as before', () => {
  const tasks = [{ id: 'T', title: 'Xətti cəbr ev işi', status: 'todo', priority: 'medium', estimated_minutes: 60, deadline: dayOnly(16) }];
  const r = P.schedule({ tasks, events: [], blocks: [], now: NOW, lang: 'az' });
  assert.equal(r.add[0].start_at, at(14, 9));
});

test('the real case from the phone: imported "Bərbərə get, saç vurdur" for today at 16:55 lands in opening hours, not 19:20-20:05', () => {
  const now = new Date(2026, 11, 13, 16, 55).getTime();
  const d = (h, m = 0) => new Date(2026, 11, 13, h, m).getTime();
  const t = { id: 'tsk', title: 'Bərbərə get, saç vurdur', status: 'todo', priority: 'medium', estimated_minutes: 45, deadline: d(23, 59), category: 'personal' };
  const free = P.plan({ tasks: [t], events: [], blocks: [], now, lang: 'az' });
  assert.equal(free.add[0].start_at, d(17));
  assert.equal(free.add[0].end_at, d(17, 45));
  // Busy until 18:30: no barber time is left today, so Cahangir says so instead of planning it at 19:20.
  const busy = P.plan({ tasks: [t], events: [{ id: 'E', title: 'Dərs', start_at: d(17), end_at: d(18, 30), confirmed: 1 }], blocks: [], now, lang: 'az' });
  assert.equal(busy.add.length, 0);
  assert.equal(busy.conflicts.find((c) => c.task_id === 'tsk').type, 'deadline_at_risk');
});
