// Run with:  TZ=Asia/Baku node --test shared/planner/
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const P = require('./planner.js');
const I = require('./intelligence.js');

const MIN = 60000, HOUR = 3600000, DAY = 86400000;
// Monday 30 Nov 2026, 08:00 local (Asia/Baku, no DST)
const NOW = new Date(2026, 10, 30, 8, 0).getTime();
const at = (mo, d, h, m = 0) => new Date(2026, mo, d, h, m).getTime();
const nov = (d, h, m) => at(10, d, h, m), dec = (d, h, m) => at(11, d, h, m);
const mins = (b) => Math.round((b.end_at - b.start_at) / MIN);
const PREFS = { dayStart: '08:00', dayEnd: '22:00' };

/** Applies a plan to a block list, as the apps do when the user accepts it. */
function apply(blocks, plan) {
  const rm = new Set(plan.remove);
  return blocks.filter((b) => !rm.has(b.id)).concat(plan.add);
}
function hardViolations(data) { return I.evaluatePlan(data, NOW, { prefs: PREFS }).hard_violations; }

// ---------------------------------------------------------------- fixtures
/** A busy university week: classes Mon-Fri (weekly RRULE), a lab, appointments,
 *  long programming work, short admin tasks, dependencies, an uncertain intention. */
function universityWeek() {
  const events = [
    { id: 'e_lect', title: 'Algorithms lecture', start_at: nov(30, 9), end_at: nov(30, 10, 30), recurrence: { type: 'rrule', rrule: 'FREQ=WEEKLY;BYDAY=MO,WE,FR' }, location: 'Main building' },
    { id: 'e_lab', title: 'Physics lab', start_at: dec(1, 13), end_at: dec(1, 16), location: 'Lab B', travel_minutes: 20 },
    { id: 'e_eng', title: 'English lesson', start_at: dec(2, 18), end_at: dec(2, 19, 30), recurrence: { type: 'weekly', wday: 3 } },
    { id: 'e_doc', title: 'Doctor', start_at: dec(3, 11), end_at: dec(3, 12), location: 'Clinic', prep_minutes: 15 },
    { id: 'e_gym', title: 'Gym', start_at: nov(30, 19), end_at: nov(30, 20), recurrence: { type: 'daily' } }
  ];
  const tasks = [
    { id: 't_prog', title: 'Programming assignment', category: 'study', priority: 'high', deadline: dec(4, 23, 59), estimated_minutes: 360, status: 'todo', difficulty: 4 },
    { id: 't_rep_res', title: 'Research for lab report', category: 'study', priority: 'medium', deadline: dec(3, 23, 59), estimated_minutes: 90, status: 'todo' },
    { id: 't_rep', title: 'Write lab report', category: 'study', priority: 'high', deadline: dec(3, 23, 59), estimated_minutes: 150, status: 'todo', depends_on: '["t_rep_res"]' },
    { id: 't_mail', title: 'Email the professor', category: 'work', priority: 'medium', deadline: dec(1, 12), estimated_minutes: 15, status: 'todo' },
    { id: 't_pay', title: 'Pay rent', category: 'finance', priority: 'high', deadline: dec(2, 23, 59), estimated_minutes: 10, status: 'todo' },
    { id: 't_read', title: 'Read chapter 5', category: 'study', priority: 'low', estimated_minutes: 60, status: 'todo' },
    { id: 't_noest', title: 'Clean the room', category: 'home', priority: 'low', estimated_minutes: null, status: 'todo' }
  ];
  return { tasks, events, blocks: [], reminders: [] };
}

// ---------------------------------------------------------------- recurrence
test('RRULE weekly BYDAY with COUNT, UNTIL and monthly ordinal', () => {
  const s = nov(30, 9);
  const wk = P.rruleOccurrences(s, 'FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=4', s, s + 30 * DAY);
  assert.deepEqual(wk.map((x) => new Date(x).getDate()), [30, 2, 4, 7]);
  const until = P.rruleOccurrences(s, 'FREQ=DAILY;UNTIL=20261202T235959', s, s + 30 * DAY);
  assert.equal(until.length, 3);
  const monthly = P.rruleOccurrences(at(11, 1, 10), 'FREQ=MONTHLY;BYDAY=-1FR', at(11, 1, 0), at(12, 31, 0));
  assert.deepEqual(monthly.map((x) => new Date(x).getDate()), [25, 29]); // last Fridays of Dec 2026, Jan 2027
  assert.equal(P.rruleOccurrences(s, 'FREQ=HOURLY', s, s + DAY), null); // unsupported -> caller treats as single
});

test('recurring event exceptions: moved and cancelled occurrences', () => {
  const master = { id: 'm', title: 'Seminar', start_at: nov(30, 14), end_at: nov(30, 15), recurrence: { type: 'rrule', rrule: 'FREQ=DAILY;COUNT=5' } };
  const moved = { id: 'x1', title: 'Seminar (moved)', start_at: dec(1, 17), end_at: dec(1, 18), recurring_event_id: 'm', original_start: dec(1, 14) };
  const cancelled = { id: 'x2', title: 'Seminar', start_at: dec(2, 14), end_at: dec(2, 15), recurring_event_id: 'm', original_start: dec(2, 14), status: 'cancelled' };
  const occ = P.expandEvents([master, moved, cancelled], NOW, NOW + 7 * DAY);
  const starts = occ.map((o) => o.start);
  assert.ok(starts.includes(dec(1, 17)) && !starts.includes(dec(1, 14)), 'moved occurrence replaces the original');
  assert.ok(!starts.includes(dec(2, 14)), 'cancelled occurrence removed');
  assert.equal(occ.length, 4);
  const ex = P.expandEvents([Object.assign({}, master, { recurrence: { type: 'rrule', rrule: 'FREQ=DAILY;COUNT=5', exdates: [dec(3, 14)] } })], NOW, NOW + 7 * DAY);
  assert.equal(ex.length, 4);
});

test('per-occurrence reminders for RRULE events, deterministic ids', () => {
  const ev = { id: 'e1', title: 'Lecture', start_at: nov(30, 9), end_at: nov(30, 10), recurrence: { type: 'rrule', rrule: 'FREQ=WEEKLY;BYDAY=MO,WE' } };
  const r1 = P.eventReminders(ev, NOW, {}, 'en', 7), r2 = P.eventReminders(ev, NOW, {}, 'en', 7);
  assert.equal(r1.length, 2);
  assert.deepEqual(r1.map((r) => r.id), r2.map((r) => r.id));
  assert.equal(r1[0].due, nov(30, 8, 45));
  assert.equal(P.eventReminders(Object.assign({}, ev, { status: 'cancelled' }), NOW).length, 0);
});

test('event crossing midnight blocks time on both days', () => {
  const ev = { id: 'n', title: 'Night shift', start_at: nov(30, 21), end_at: dec(1, 9) };
  const plan = P.schedule({ tasks: [{ id: 't', title: 'Task', estimated_minutes: 60, status: 'todo' }], events: [ev], blocks: [], now: nov(30, 20), prefs: PREFS, lang: 'en' });
  // 50 min fit before the shift (minus buffer); the rest after it. Nothing during it.
  assert.ok(!plan.add.some((b) => b.end_at > nov(30, 20, 50) && b.start_at < dec(1, 9, 10)), 'nothing during the shift + buffers');
  assert.equal(plan.add.reduce((s, b) => s + mins(b), 0), 60);
});

// ---------------------------------------------------------------- scheduler rules
test('dependencies: prerequisite scheduled first; dependent waits when prerequisite cannot be planned', () => {
  const d = universityWeek();
  const plan = P.schedule({ tasks: d.tasks, events: d.events, blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  const resEnd = Math.max(...plan.add.filter((b) => b.task_id === 't_rep_res').map((b) => b.end_at));
  const repStart = Math.min(...plan.add.filter((b) => b.task_id === 't_rep').map((b) => b.start_at));
  assert.ok(repStart >= resEnd, 'report starts after research');
  const blocked = P.schedule({ tasks: [{ id: 'a', title: 'A', status: 'todo', estimated_minutes: null }, { id: 'b', title: 'B', status: 'todo', estimated_minutes: 30, depends_on: ['a'] }], events: [], blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  assert.equal(blocked.add.length, 0);
  assert.deepEqual(blocked.unscheduled.map((u) => u.reason).sort(), ['blocked_by_dependency', 'needs_estimate']);
  const cyc = P.schedule({ tasks: [{ id: 'a', title: 'A', status: 'todo', estimated_minutes: 30, depends_on: ['b'] }, { id: 'b', title: 'B', status: 'todo', estimated_minutes: 30, depends_on: ['a'] }], events: [], blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  assert.equal(cyc.add.length, 0);
  assert.ok(cyc.conflicts.some((c) => c.type === 'dependency_cycle'));
});

test('busy university week: hard constraints, capacity, demanding-work cap, nothing silently dropped', () => {
  const d = universityWeek();
  const plan = P.schedule({ tasks: d.tasks, events: d.events, blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  const data = Object.assign({}, d, { blocks: plan.add });
  assert.equal(hardViolations(data), 0);
  // Every open task is either fully scheduled or reported.
  for (const t of d.tasks) {
    const got = plan.add.filter((b) => b.task_id === t.id).reduce((s, b) => s + mins(b), 0);
    const reported = plan.unscheduled.concat(plan.conflicts).some((x) => x.task_id === t.id);
    assert.ok(got === (t.estimated_minutes || 0) || reported, t.id + ' scheduled or reported');
  }
  assert.ok(plan.unscheduled.some((u) => u.task_id === 't_noest' && u.reason === 'needs_estimate'));
  // Deadlines respected.
  for (const b of plan.add) { const t = d.tasks.find((x) => x.id === b.task_id); if (t.deadline) assert.ok(b.end_at <= t.deadline); }
  // Daily caps.
  const perDay = {}, focusDay = {};
  for (const b of plan.add) {
    const k = P.sod(b.start_at); perDay[k] = (perDay[k] || 0) + mins(b);
    if (P.isDemanding(d.tasks.find((t) => t.id === b.task_id))) focusDay[k] = (focusDay[k] || 0) + mins(b);
  }
  Object.values(perDay).forEach((m) => assert.ok(m <= 480));
  Object.values(focusDay).forEach((m) => assert.ok(m <= 240));
  // Travel time before the lab is respected (lab 13:00, 20 min travel).
  assert.ok(!plan.add.some((b) => b.end_at > dec(1, 12, 40) && b.start_at < dec(1, 16, 20)));
  // Preparation before the doctor (11:00, 15 min prep + 10 min buffer).
  assert.ok(!plan.add.some((b) => b.end_at > dec(3, 10, 35) && b.start_at < dec(3, 12, 10)));
  const q = I.evaluatePlan(data, NOW, { prefs: PREFS });
  assert.equal(q.deadline_compliance, 1);
  assert.equal(q.fragments, 0);
});

test('unsplittable task needs one uninterrupted slot', () => {
  const ev = [{ id: 'e', title: 'Class', start_at: nov(30, 10), end_at: nov(30, 11) }];
  const plan = P.schedule({ tasks: [{ id: 'x', title: 'Exam simulation', estimated_minutes: 150, status: 'todo', splittable: 0, deadline: nov(30, 23, 59) }], events: ev, blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  assert.equal(plan.add.length, 1);
  assert.equal(mins(plan.add[0]), 150);
  assert.ok(plan.add[0].start_at >= nov(30, 11, 10));
});

test('focus window preference keeps demanding work in the morning on the same day', () => {
  const plan = P.schedule({ tasks: [{ id: 'x', title: 'Thesis', estimated_minutes: 60, status: 'todo', focus_required: 1 }], events: [{ id: 'e', title: 'Call', start_at: nov(30, 8), end_at: nov(30, 8, 30) }], blocks: [], now: NOW, prefs: Object.assign({}, PREFS, { focusStart: '09:00', focusEnd: '12:00' }), lang: 'en' });
  assert.equal(plan.add[0].start_at, nov(30, 9));
  assert.match(plan.add[0].reason, /focus hours/);
});

test('container task with subtasks is not double scheduled', () => {
  const parent = { id: 'p', title: 'Prepare an academic presentation', estimated_minutes: 480, status: 'todo', deadline: dec(10, 23, 59), category: 'study' };
  const dec0 = I.decompose(parent, { lang: 'en' });
  assert.ok(dec0.applicable);
  assert.equal(dec0.subtasks.length, 8);
  assert.equal(dec0.subtasks.reduce((s, x) => s + x.estimated_minutes, 0), 480);
  const subs = I.subtaskRecords(parent, dec0);
  assert.equal(subs[1].depends_on, JSON.stringify([subs[0].id]));
  const plan = P.schedule({ tasks: [parent].concat(subs), events: [], blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  assert.ok(!plan.add.some((b) => b.task_id === 'p'));
  assert.equal(plan.add.reduce((s, b) => s + mins(b), 0), 480);
  // Simple work is never decomposed; parent completion is never implied.
  assert.equal(I.decompose({ id: 'q', title: 'Pay rent', estimated_minutes: 10 }, { lang: 'en' }).applicable, false);
  assert.equal(parent.status, 'todo');
});

// ---------------------------------------------------------------- analysis & estimation
test('task analysis: explainable complexity and cognitive load', () => {
  const big = I.analyzeTask({ title: 'Write thesis chapter', estimated_minutes: 480, difficulty: 5 }, { lang: 'en' });
  const small = I.analyzeTask({ title: 'Email the professor', estimated_minutes: 10 }, { lang: 'en' });
  assert.equal(big.level, 'high');
  assert.equal(big.cognitive_load, 'high');
  assert.ok(big.focus_required);
  assert.equal(small.level, 'low');
  assert.equal(small.cognitive_load, 'low');
  assert.match(big.explanation, /difficulty 5\/5/);
  const unknown = I.analyzeTask({ title: 'Something' }, { lang: 'en' });
  assert.equal(unknown.uncertainty, 1);
  assert.equal(I.analyzeTask({ title: 'Təqdimat hazırlamaq', estimated_minutes: 240 }).cognitive_load, 'high');
});

test('duration: insufficient history keeps the stated estimate and says so', () => {
  const logs = [{ id: 'l1', category: 'study', outcome: 'completed', estimate_minutes: 60, actual_minutes: 120, created_at: 1 }];
  const cal = I.calibrate(logs);
  const e = I.estimateDuration({ title: 'Essay', category: 'study', estimated_minutes: 60 }, cal, { lang: 'en' });
  assert.equal(e.method, 'stated');
  assert.equal(e.recommended, 60);
  assert.match(e.explanation, /only 1 past record/);
  const none = I.estimateDuration({ title: 'Essay', category: 'study' }, cal, { lang: 'en' });
  assert.equal(none.method, 'default');
  assert.equal(none.recommended, null, 'no invented duration is scheduled');
});

test('duration: learns from repeated underestimation conservatively, ignores outliers', () => {
  const logs = [];
  for (let i = 0; i < 10; i++) logs.push({ id: 'p' + i, category: 'study', outcome: 'completed', estimate_minutes: 60, actual_minutes: 90, created_at: 10 + i });
  logs.push({ id: 'odd', category: 'study', outcome: 'completed', estimate_minutes: 60, actual_minutes: 600, created_at: 50 });
  const cal = I.calibrate(logs);
  const s = cal.categories.study;
  assert.equal(s.outliers, 1, 'the 10x day is ignored');
  assert.ok(s.ratio > 1.2 && s.ratio < 1.5, 'shrunk towards 1 but clearly above: ' + s.ratio);
  const e = I.estimateDuration({ title: 'Problem set', category: 'study', estimated_minutes: 60 }, cal, { lang: 'en' });
  assert.equal(e.method, 'history');
  assert.ok(e.likely >= 75 && e.likely <= 90);
  assert.ok(e.optimistic <= e.likely && e.likely <= e.pessimistic);
  // One unusual day barely moves a fresh calibration.
  const one = I.calibrate([{ category: 'work', outcome: 'completed', estimate_minutes: 60, actual_minutes: 180, created_at: 1 }]);
  assert.ok(one.categories.work.ratio < 1.3);
  assert.equal(one.categories.work.applied, false);
});

test('duration: user correction / reset and exclusion are respected', () => {
  const logs = [];
  for (let i = 0; i < 6; i++) logs.push({ id: 'p' + i, category: 'study', outcome: 'completed', estimate_minutes: 60, actual_minutes: 120, created_at: 100 + i });
  const tasks = [{ id: 't', title: 'Homework', category: 'study', estimated_minutes: 60, status: 'todo' }];
  const applied = I.scheduleDurations(tasks, logs, [], { lang: 'en' });
  assert.ok(applied.durations.t > 60);
  assert.equal(tasks[0].estimated_minutes, 60, 'stated estimate never overwritten');
  const reset = I.scheduleDurations(tasks, logs, [{ key: 'learning_reset_at', value: '1000', updated_at: 1 }], { lang: 'en' });
  assert.equal(reset.durations.t, undefined);
  const off = I.scheduleDurations(tasks, logs, [{ key: 'apply_calibration', value: 'false', updated_at: 1 }], { lang: 'en' });
  assert.equal(off.applied, false);
  const excl = I.calibrate(logs.map((l) => Object.assign({}, l, { excluded: 1 })));
  assert.equal(excl.records, 0);
  // Scheduler uses the learned duration.
  const plan = P.schedule({ tasks, events: [], blocks: [], now: NOW, prefs: PREFS, lang: 'en', durations: applied.durations });
  assert.equal(plan.add.reduce((s, b) => s + mins(b), 0), applied.durations.t);
});

test('execution record from start/stop, never assumed', () => {
  const r = I.executionRecord({ task: { id: 't', category: 'study', estimated_minutes: 60 }, block: { id: 'b', start_at: NOW, end_at: NOW + 60 * MIN }, actual_start: NOW, actual_end: NOW + 80 * MIN, outcome: 'completed' });
  assert.equal(r.actual_minutes, 80);
  assert.equal(r.planned_minutes, 60);
  const missed = I.executionRecord({ task: { id: 't' }, block: { id: 'b', start_at: NOW, end_at: NOW + 60 * MIN }, outcome: 'missed' });
  assert.equal(missed.actual_minutes, null);
});

// ---------------------------------------------------------------- priority
test('priority: hard deadline facts outrank scores; blocked tasks last; explainable', () => {
  const d = universityWeek();
  d.tasks.push({ id: 't_imp', title: 'Huge project', priority: 'high', deadline: nov(30, 12), estimated_minutes: 600, status: 'todo' });
  const ranked = I.rankTasks(d, NOW, { prefs: PREFS, lang: 'en' });
  assert.equal(ranked[0].task.id, 't_imp');
  assert.equal(ranked[0].p.hard, 'deadline_infeasible');
  assert.equal(ranked[ranked.length - 1].p.class, 'blocked');
  const mail = ranked.find((x) => x.task.id === 't_mail').p;
  assert.match(mail.explanation, /due/);
  assert.equal(I.evaluatePriority({ id: 'o', title: 'Opt', priority: 'low' }, d, NOW).class, 'optional');
});

// ---------------------------------------------------------------- availability
test('availability: gaps are classified, transition time is not free time', () => {
  const d = universityWeek();
  const av = I.availability(d, nov(30, 8), dec(1, 0), { prefs: PREFS, lang: 'en' });
  const kinds = av.segments.map((s) => s.kind);
  assert.ok(kinds.includes('transition'));
  // 08:00-08:50 before the 09:00 lecture (10 min buffer) = 50 min "short" slot.
  const first = av.segments.find((s) => s.start === nov(30, 8));
  assert.equal(first.kind, 'short');
  assert.equal(first.end, nov(30, 8, 50));
  assert.ok(av.notes.some((n) => /Travel time to "Main building" is unknown/.test(n)));
  const now = I.availabilityAt(d, nov(30, 9, 30), { prefs: PREFS, lang: 'en' });
  assert.equal(now.free, false);
  assert.equal(now.current.title, 'Algorithms lecture');
  const free = I.availabilityAt(d, nov(30, 11), { prefs: PREFS, lang: 'en' });
  assert.equal(free.free, true);
  assert.equal(free.kind, 'focus');
  const slot = I.findSlot(d, 120, nov(30, 8), { prefs: PREFS });
  assert.equal(slot.start, nov(30, 10, 40));
  assert.equal(I.availabilityAt(d, nov(30, 23, 30), { prefs: PREFS }).kind, 'sleep');
});

// ---------------------------------------------------------------- conflicts
test('conflict detection with severities and confirmation requirements', () => {
  const d = universityWeek();
  d.events.push({ id: 'e_clash', title: 'Team meeting', start_at: nov(30, 10), end_at: nov(30, 11) });
  d.events.push({ id: 'e_far', title: 'Interview', start_at: dec(1, 16, 10), end_at: dec(1, 17), location: 'Downtown office', travel_minutes: 40 });
  d.tasks.push({ id: 't_imp', title: 'Huge project', priority: 'high', deadline: nov(30, 12), estimated_minutes: 600, status: 'todo' });
  d.tasks.push({ id: 't_dup', title: 'Programming assignment!', category: 'study', deadline: dec(4, 23, 59), estimated_minutes: 60, status: 'todo' });
  const cs = I.detectConflicts(d, NOW, { prefs: PREFS, lang: 'en' });
  const types = cs.map((c) => c.type);
  assert.equal(cs[0].severity, 'critical');
  assert.ok(types.includes('impossible_deadline'));
  const ov = cs.find((c) => c.type === 'event_overlap');
  assert.ok(ov && ov.requires_confirmation, 'fixed events are never moved without confirmation');
  assert.ok(types.includes('insufficient_travel'));
  assert.ok(types.includes('possible_duplicate'));
  assert.equal(new Set(cs.map((c) => c.id)).size, cs.length, 'stable unique ids');
});

// ---------------------------------------------------------------- rescheduling
function plannedWeek() {
  const d = universityWeek();
  const plan = P.schedule({ tasks: d.tasks, events: d.events, blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  d.blocks = plan.add.map((b) => Object.assign({}, b));
  return d;
}

test('new urgent commitment: only clashing sessions move, others untouched', () => {
  const d = plannedWeek();
  const victim = d.blocks.find((b) => b.start_at > dec(1, 0));
  const ev = { id: 'e_new', title: 'Urgent meeting', start_at: victim.start_at, end_at: victim.start_at + 60 * MIN };
  d.events.push(ev);
  const r = I.replan({ type: 'event_added', id: 'e_new' }, d, NOW, { prefs: PREFS, lang: 'en' });
  assert.ok(r.plan.remove.includes(victim.id));
  const untouched = d.blocks.filter((b) => !r.plan.remove.includes(b.id));
  assert.ok(untouched.length >= d.blocks.length - 2, 'targeted');
  const after = Object.assign({}, d, { blocks: apply(d.blocks, r.plan) });
  assert.equal(hardViolations(after), 0);
  assert.ok(r.revision.id.startsWith('rev_'));
});

test('rescheduled class (event moved) and cancelled event', () => {
  const d = plannedWeek();
  const lab = d.events.find((e) => e.id === 'e_lab');
  const victim = d.blocks.find((b) => b.start_at >= dec(1, 8) && b.end_at <= dec(1, 12));
  assert.ok(victim, 'fixture has a Tuesday-morning session');
  lab.start_at = victim.start_at; lab.end_at = victim.start_at + 3 * HOUR;
  const r = I.replan({ type: 'event_changed', id: 'e_lab' }, d, NOW, { prefs: PREFS, lang: 'en' });
  assert.ok(r.plan.remove.includes(victim.id));
  assert.equal(hardViolations(Object.assign({}, d, { blocks: apply(d.blocks, r.plan) })), 0);
  const d2 = plannedWeek();
  d2.events = d2.events.map((e) => e.id === 'e_doc' ? Object.assign({}, e, { status: 'cancelled' }) : e);
  const r2 = I.replan({ type: 'event_cancelled', id: 'e_doc' }, d2, NOW, { prefs: PREFS, lang: 'en' });
  assert.equal(r2.plan.remove.length, 0, 'nothing has to move when time is freed');
});

test('missed session and overrun are re-planned; undo restores the previous plan', () => {
  const d = plannedWeek();
  const first = d.blocks.filter((b) => b.task_id === 't_prog').sort((a, b) => a.start_at - b.start_at)[0];
  const later = new Date(first.end_at + 5 * MIN).getTime();
  const r = I.replan({ type: 'session_missed', id: first.id }, d, later, { prefs: PREFS, lang: 'en' });
  const missedMin = mins(first);
  const newProg = r.plan.add.filter((b) => b.task_id === 't_prog').reduce((s, b) => s + mins(b), 0);
  assert.equal(newProg, missedMin, 'exactly the missed time is re-planned');
  assert.equal(r.updated_blocks[0].status, 'skipped');
  // Undo
  const applied = apply(d.blocks, r.plan).map((b) => b.id === first.id ? Object.assign({}, b, { status: 'skipped' }) : b);
  const u = I.undoRevision(r.revision, applied);
  assert.deepEqual(u.deletes.sort(), r.plan.add.map((b) => b.id).sort());
  assert.ok(u.upserts.some((b) => b.id === first.id && b.status !== 'skipped'));

  // Overrun: session ran 60 min longer and 60 more minutes of work remain.
  const d3 = plannedWeek();
  const s1 = d3.blocks.filter((b) => b.task_id === 't_prog').sort((a, b) => a.start_at - b.start_at)[0];
  const end = s1.end_at + 60 * MIN;
  const r3 = I.replan({ type: 'session_overrun', id: s1.id, actual_end: end, extra_minutes: 60 }, d3, end, { prefs: PREFS, lang: 'en' });
  const after = apply(d3.blocks, r3.plan).map((b) => b.id === s1.id ? r3.updated_blocks[0] : b);
  assert.ok(!after.some((b) => b.id !== s1.id && b.status !== 'done' && P.overlaps({ start: b.start_at, end: b.end_at }, { start: s1.end_at, end: end })));
  assert.ok(r3.plan.add.some((b) => b.task_id === 't_prog'));
});

test('schedule becoming impossible after a new commitment is reported, not hidden', () => {
  const tasks = [{ id: 't', title: 'Report', deadline: nov(30, 18), estimated_minutes: 180, status: 'todo' }];
  const p1 = P.schedule({ tasks, events: [], blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  assert.equal(p1.conflicts.length, 0);
  const d = { tasks, events: [{ id: 'all', title: 'Workshop', start_at: nov(30, 9), end_at: nov(30, 16) }], blocks: p1.add };
  const r = I.replan({ type: 'event_added', id: 'all' }, d, NOW, { prefs: PREFS, lang: 'en' });
  assert.ok(r.plan.conflicts.some((c) => c.type === 'deadline_at_risk'));
  assert.equal(r.requires_confirmation, true);
});

test('task taking longer than estimated (estimate raised) re-plans only that task and dependents', () => {
  const d = plannedWeek();
  const before = d.blocks.filter((b) => b.task_id === 't_pay').map((b) => b.id);
  d.tasks = d.tasks.map((t) => t.id === 't_rep_res' ? Object.assign({}, t, { estimated_minutes: 150 }) : t);
  const r = I.replan({ type: 'task_changed', id: 't_rep_res' }, d, NOW, { prefs: PREFS, lang: 'en' });
  const touched = new Set(r.plan.remove.map((id) => d.blocks.find((b) => b.id === id).task_id));
  touched.forEach((t) => assert.ok(['t_rep_res', 't_rep'].includes(t)));
  before.forEach((id) => assert.ok(!r.plan.remove.includes(id)));
});

// ---------------------------------------------------------------- ingestion
test('Azerbaijani ingestion distinguishes commitments from vague intentions', () => {
  const r = I.ingestText('Sabah saat 10-da həkimə getməliyəm.\nCümə günü təqdimatı bitirməliyəm, 3 saat.\nGələn həftə həkimə getməliyəm.\nAxşam bir az Python işləyərəm.', { id: 'src_1', source_type: 'txt' }, {}, NOW);
  const byTitle = (re) => r.candidates.find((c) => re.test(c.item.title));
  const doc = r.candidates.find((c) => c.kind === 'event');
  assert.equal(doc.item.start_at, dec(1, 10));
  assert.equal(doc.auto_ok, true);
  const pres = byTitle(/[Tt]əqdimat/);
  assert.equal(pres.item.deadline, dec(4, 23, 59));
  assert.equal(pres.item.estimated_minutes, 180);
  const vague = r.candidates.filter((c) => c.ambiguity.includes('vague_date'));
  assert.equal(vague.length, 1, '"gələn həftə" is asked about, not guessed');
  assert.equal(vague[0].item.deadline, null);
  assert.equal(vague[0].auto_ok, false);
  const py = byTitle(/Python/);
  assert.equal(py.kind, 'intention');
  assert.equal(py.auto_ok, false);
  assert.equal(py.item.estimated_minutes, null);
  const sabah = I.ingestText('Sabah dərs oxumalıyam.', null, {}, NOW).candidates[0];
  assert.equal(sabah.item.deadline, dec(1, 23, 59));
  assert.equal(sabah.item.estimated_minutes, null, 'no invented duration');
});

test('duplicates across inputs are detected, never merged; repeated input is idempotent', () => {
  const existing = { tasks: [{ id: 'tsk_1', title: 'Programming assignment', deadline: dec(4, 23, 59), status: 'todo' }], events: [{ id: 'evt_1', title: 'English lesson', start_at: dec(1, 10) }] };
  const text = 'I have a programming assignment due Friday, 2 hours. English lesson tomorrow at 10 AM.';
  const r = I.ingestText(text, { id: 'src_a' }, existing, NOW, { lang: 'en' });
  r.candidates.forEach((c) => { assert.ok(c.duplicate_of); assert.equal(c.auto_ok, false); });
  const r2 = I.ingestText(text, { id: 'src_a' }, existing, NOW, { lang: 'en' });
  assert.deepEqual(r.candidates.map((c) => c.proposal_id), r2.candidates.map((c) => c.proposal_id));
  const twice = I.ingestText('Pay rent by Friday, 10 min.\nPay rent by Friday, 10 min.', null, {}, NOW, { lang: 'en' });
  assert.equal(twice.candidates.length, 1);
  const recs = I.proposalRecords(r, { id: 'src_a', source_type: 'txt' });
  assert.equal(recs[0].status, 'pending');
  assert.equal(recs[0].match_kind === 'duplicate' || recs[0].match_kind === 'uncertain', true);
});

test('ambiguous / incorrectly recognised dates are flagged', () => {
  const r = I.ingestText('Submit the essay by 2026-11-20, 2 hours', null, {}, NOW, { lang: 'en' });
  assert.ok(r.candidates[0].ambiguity.includes('past_deadline'));
  assert.equal(r.candidates[0].auto_ok, false);
  const w = I.ingestText('Finish the report by end of the week, 1 hour', null, {}, NOW, { lang: 'en' });
  assert.ok(w.candidates[0].ambiguity.includes('assumed_date'));
});

// ---------------------------------------------------------------- orchestrator
test('questions are answered from the stored plan (EN + AZ)', () => {
  const d = plannedWeek();
  const busyNow = I.respond('Bu saat boşam?', d, nov(30, 9, 30), { prefs: PREFS });
  assert.equal(busyNow.intent, 'availability_now');
  assert.match(busyNow.text, /Xeyr — "Algorithms lecture"/);
  const tomorrow = I.respond('Sabah nə vaxt boşam?', d, NOW, { prefs: PREFS });
  assert.equal(tomorrow.intent, 'availability_day');
  const week = I.respond('Bu həftə nə qədər boş vaxtım var?', d, NOW, { prefs: PREFS });
  assert.equal(week.intent, 'availability_week');
  const fit = I.respond('İndi 30 dəqiqəlik iş görə bilərəm?', d, nov(30, 11), { prefs: PREFS });
  assert.equal(fit.intent, 'can_fit');
  const top = I.respond('Ən vacib işim hansıdır?', d, NOW, { prefs: PREFS });
  assert.equal(top.intent, 'most_important');
  assert.match(top.text, /Ən vacib: "/);
  const due = I.respond('Bu həftə nələr çatdırmalıyam?', d, NOW, { prefs: PREFS });
  assert.equal(due.intent, 'week_deliverables');
  assert.match(due.text, /Programming assignment/);
  const today = I.respond('Bu gün nə etməliyəm?', d, NOW, { prefs: PREFS });
  assert.equal(today.intent, 'agenda_today');
  const agenda = P.dayAgenda(d, NOW, PREFS);
  agenda.items.filter((x) => x.type === 'block').forEach((x) => assert.ok(today.text.includes(P.fmtClock(x.start))), 'answer matches stored plan');
  const light = I.respond('Bu gün üçün daha yüngül plan hazırla', d, NOW, { prefs: PREFS });
  assert.equal(light.intent, 'lighter_plan');
  assert.equal(light.requires_confirmation, true);
  const mv = I.respond('Email the professor başqa vaxta keçir', d, NOW, { prefs: PREFS });
  assert.equal(mv.intent, 'reschedule');
  assert.equal(mv.operation.op, 'apply_plan');
  const add = I.respond('Cümə günü təqdimatı bitirməliyəm, 3 saat', d, NOW, { prefs: PREFS });
  assert.equal(add.intent, 'add');
  assert.equal(add.operation.op, 'create');
  const done = I.respond('I finished the email to the professor', d, NOW, { prefs: PREFS, lang: 'en' });
  assert.equal(done.operation.task_id, 't_mail');
});

// ---------------------------------------------------------------- time zones / DST
test('DST transitions (America/New_York) keep wall-clock times', { skip: process.env.TZ !== 'America/New_York' && 'run with TZ=America/New_York' }, () => {
  // DST ends Sun 1 Nov 2026 02:00 (clocks back), starts Sun 14 Mar 2027 02:00 (forward).
  const s = new Date(2026, 9, 26, 9, 0).getTime();
  const occ = P.rruleOccurrences(s, 'FREQ=WEEKLY;BYDAY=MO', s, new Date(2026, 10, 20).getTime());
  occ.forEach((x) => assert.equal(new Date(x).getHours(), 9));
  assert.equal(occ[1] - occ[0], 7 * DAY + HOUR, 'the week containing the change is 1 h longer');
  const daily = P.expandEvents([{ id: 'd', title: 'Meds', start_at: new Date(2027, 2, 12, 8, 0).getTime(), end_at: new Date(2027, 2, 12, 8, 15).getTime(), recurrence: { type: 'daily' } }],
    new Date(2027, 2, 12).getTime(), new Date(2027, 2, 17).getTime());
  daily.forEach((o) => assert.equal(new Date(o.start).getHours(), 8));
  // Scheduling on the 25-hour day uses the local working window.
  const day = new Date(2026, 10, 1, 7, 0).getTime();
  const plan = P.schedule({ tasks: [{ id: 't', title: 'Long', estimated_minutes: 180, status: 'todo' }], events: [], blocks: [], now: day, prefs: { dayStart: '08:00', dayEnd: '22:00' }, lang: 'en' });
  assert.equal(new Date(plan.add[0].start_at).getHours(), 8);
  plan.add.forEach((b) => assert.ok(new Date(b.end_at).getHours() <= 22));
  const rem = P.nextDue(new Date(2027, 2, 13, 8, 0).getTime(), { type: 'daily' }, new Date(2027, 2, 13, 9).getTime());
  assert.equal(new Date(rem).getHours(), 8);
});

// ---------------------------------------------------------------- operation builders
test('plan ops create blocks, reminders and an undoable revision', () => {
  const d = universityWeek();
  const plan = P.schedule({ tasks: d.tasks, events: d.events, blocks: [], now: NOW, prefs: PREFS, lang: 'en' });
  const ops = I.planOps(plan, d.tasks, { now: NOW, prefs: PREFS, lang: 'en', blocks: [] });
  assert.equal(ops.upsert.plan_blocks.length, plan.add.length);
  assert.ok(ops.upsert.reminders.some((r) => r.id.startsWith('rem_blk_')) && ops.upsert.reminders.some((r) => r.id.startsWith('rem_dl_')));
  const rev = ops.upsert.plan_revisions[0];
  const u = I.undoOps(rev, plan.add, d.tasks, { now: NOW });
  assert.equal(u.remove.plan_blocks.length, plan.add.length);
  assert.deepEqual(u.upsert.plan_revisions, [{ id: rev.id, reverted: 1 }]);
});

test('session and task completion ops record execution only from what the user stated', () => {
  const t = { id: 't', title: 'Essay', category: 'study', estimated_minutes: 120 };
  const b = { id: 'b1', task_id: 't', start_at: NOW, end_at: NOW + 60 * MIN };
  const done = I.completeSessionOps(b, t, { now: NOW + 70 * MIN, actual_minutes: 75 });
  assert.equal(done.upsert.execution_logs[0].actual_minutes, 75);
  assert.equal(done.upsert.execution_logs[0].estimate_minutes, 60);
  const plain = I.completeSessionOps(b, t, { now: NOW + 70 * MIN });
  assert.equal(plain.upsert.execution_logs[0].actual_minutes, null, 'no invented duration');
  const miss = I.missSessionOps(b, t, { now: NOW + 70 * MIN });
  assert.equal(miss.upsert.plan_blocks[0].status, 'skipped');
  const ct = I.completeTaskOps(t, { reminders: [{ id: 'r', task_id: 't', done: 0 }], blocks: [Object.assign({}, b, { start_at: NOW + DAY, end_at: NOW + DAY + HOUR })] }, { now: NOW });
  assert.equal(ct.upsert.tasks[0].status, 'done');
  assert.deepEqual(ct.remove.plan_blocks, ['b1']);
});

test('proposal ops: ingest never resets existing proposals; accept is deterministic across devices', () => {
  const r = I.ingestText('Pay rent by Friday, 10 min. Dentist tomorrow at 9 AM.', { id: 'src_x', source_type: 'txt' }, {}, NOW, { lang: 'en' });
  const ops = I.ingestOps(r, { id: 'src_x', source_type: 'txt' }, []);
  assert.equal(ops.upsert.proposals.length, 2);
  const again = I.ingestOps(r, { id: 'src_x' }, ops.upsert.proposals.map((p) => Object.assign({}, p, { status: 'accepted' })));
  assert.equal((again.upsert.proposals || []).length, 0);
  const ev = ops.upsert.proposals.find((p) => p.kind === 'event');
  const a1 = I.acceptProposalOps(ev, {}, { now: NOW, lang: 'en' }), a2 = I.acceptProposalOps(ev, {}, { now: NOW + 5000, lang: 'en' });
  assert.equal(a1.entity_id, a2.entity_id);
  assert.equal(a1.ops.upsert.events[0].source, 'txt');
  assert.equal(a1.ops.upsert.proposals[0].status, 'accepted');
  assert.ok(a1.ops.upsert.reminders.length >= 1);
  assert.equal(I.acceptProposalOps({ id: 'p', kind: 'cancellation' }).needs_server, true);
});
