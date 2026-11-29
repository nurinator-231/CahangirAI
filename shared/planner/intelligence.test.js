// Task intelligence and the schedule engine (Phases 2-3). Run with:  TZ=Asia/Baku node --test shared/planner/
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const P = require('./planner.js');

const MIN = 60000, HOUR = 3600000;
// Saturday 14 Nov 2026, 09:00 local (same clock as planner.test.js)
const NOW = new Date(2026, 10, 14, 9, 0).getTime();
const at = (d, h, m = 0) => new Date(2026, 10, d, h, m).getTime();
const task = (id, extra) => Object.assign({ id, title: id, category: 'study', priority: 'medium', status: 'todo', created_at: 1 }, extra);
const blocksOf = (r, id) => r.add.filter((b) => b.task_id === id).sort((a, b) => a.start_at - b.start_at);

test('difficulty: words, length, explicit value and familiarity', () => {
  assert.equal(P.classifyDifficulty({ title: 'Prepare a difficult presentation' }).level, 4);
  assert.equal(P.classifyDifficulty({ title: 'Finish the thesis' }).level, 5);
  assert.equal(P.classifyDifficulty({ title: 'Call mom' }).level, 2);
  assert.equal(P.classifyDifficulty({ title: 'Təqdimat hazırla' }).level, 4);
  const plain = P.classifyDifficulty({ title: 'Something' });
  assert.equal(plain.level, 3); assert.equal(plain.source, 'unknown');
  const explicit = P.classifyDifficulty({ title: 'Call mom', difficulty: 5 });
  assert.deepEqual([explicit.level, explicit.source, explicit.confidence], [5, 'explicit', 1]);
  const hist = Array.from({ length: 5 }, () => ({ category: 'study', estimated_minutes: 60, actual_minutes: 60 }));
  assert.equal(P.classifyDifficulty({ title: 'Research cybersecurity', category: 'study' }, hist).level, 3); // familiar work: one level easier
});

test('learned duration ratio adapts gradually and needs 3 samples', () => {
  const h = (n, est, act) => Array.from({ length: n }, () => ({ category: 'study', estimated_minutes: est, actual_minutes: act }));
  assert.equal(P.learnedRatio(h(2, 60, 100), 'study'), null);
  assert.equal(P.learnedRatio(h(5, 60, 100), 'study').ratio, 1.33); // half weight with 5 samples
  assert.equal(P.learnedRatio(h(12, 60, 100), 'study').ratio, 1.67); // full weight from 10 samples
  assert.equal(P.learnedRatio(h(12, 10, 100), 'study').ratio, 2.5); // clamped
});

test('duration: explicit estimates are never overwritten, only a correction is suggested', () => {
  const hist = Array.from({ length: 12 }, () => ({ category: 'study', estimated_minutes: 60, actual_minutes: 100 }));
  const e = P.estimateDuration({ title: 'Study Python', category: 'study', estimated_minutes: 60 }, hist);
  assert.equal(e.minutes, 60); assert.equal(e.source, 'explicit'); assert.equal(e.suggested_minutes, 100);
  const guess = P.estimateDuration({ title: 'Prepare a presentation', category: 'work' });
  assert.equal(guess.source, 'estimated'); assert.equal(guess.minutes, 95); assert.ok(guess.min < guess.minutes && guess.max > guess.minutes);
  assert.ok(guess.confidence < 0.5);
  const learned = P.estimateDuration({ title: 'Study', category: 'study' }, hist);
  assert.equal(learned.source, 'learned'); assert.equal(learned.minutes, 105); // familiar (one level easier) x learned 1.67
});

test('priority score uses slack, importance and waiting tasks, and explains itself', () => {
  const soon = P.priorityScore({ id: 'a', title: 'Essay', estimated_minutes: 180, deadline: at(15, 12) }, NOW);
  const later = P.priorityScore({ id: 'b', title: 'Essay', estimated_minutes: 180, deadline: at(24, 12) }, NOW);
  assert.ok(soon.score > later.score);
  const blocker = P.priorityScore({ id: 'a', title: 'Read chapter 1', estimated_minutes: 30 }, NOW, { tasks: [task('x', { depends_on: ['a'] })] });
  assert.ok(blocker.reasons.some((r) => r.factor === 'blocks_others'));
  const exam = P.priorityScore({ id: 'e', title: 'Exam revision', estimated_minutes: 60, deadline: at(16, 9) }, NOW);
  assert.ok(exam.reasons.some((r) => r.factor === 'importance'));
  assert.match(P.explainPriority(exam, 'en'), /deadline in \d+ h \+\d+/);
  assert.match(P.explainPriority(exam, 'az'), /son tarix \d+ saat sonra/);
});

test('decompose: chained steps that add up, nothing for trivial tasks', () => {
  const d = P.decompose({ title: 'Prepare an academic presentation', estimated_minutes: 300 }, { lang: 'en' });
  assert.equal(d.subtasks.length, 6);
  assert.equal(d.subtasks.reduce((a, s) => a + s.estimated_minutes, 0), 300);
  assert.deepEqual(d.subtasks.map((s) => s.depends_on_order), [null, 0, 1, 2, 3, 4]);
  assert.equal(d.subtasks[0].title, 'Research the topic');
  assert.equal(P.decompose({ title: 'Buy milk', estimated_minutes: 15 }).subtasks.length, 0);
  assert.equal(P.decompose({ title: 'Kibertəhlükəsizlik araşdırması', estimated_minutes: 240 }, { lang: 'az' }).subtasks[0].title, 'Sualları müəyyənləşdir');
});

test('commands in free text become intents, not tasks (English and Azerbaijani)', () => {
  let r = P.parse('Move the unfinished tasks to tomorrow.', NOW, { lang: 'en' });
  assert.equal(r.tasks.length, 0); assert.deepEqual(r.intents, [{ type: 'move_unfinished', to: 'tomorrow' }]);
  r = P.parse("I cannot complete everything today. Reorganize my schedule.", NOW, { lang: 'en' });
  assert.equal(r.tasks.length, 0); assert.equal(r.intents[0].type, 'replan');
  r = P.parse('I have three assignments and only four hours available.', NOW, { lang: 'en' });
  assert.deepEqual(r.intents, [{ type: 'capacity', minutes: 240, count: 3 }]);
  r = P.parse('Divide this project into smaller steps.', NOW, { lang: 'en' });
  assert.equal(r.intents[0].type, 'decompose');
  r = P.parse('Qalan işləri sabaha keçir', NOW);
  assert.deepEqual(r.intents, [{ type: 'move_unfinished', to: 'tomorrow' }]);
  // Ordinary input has no 'intents' key at all (results identical to before).
  assert.equal(P.parse('Tomorrow I need to study Python for two hours.', NOW, { lang: 'en' }).intents, undefined);
});

test('plan: dependencies, energy window, reserve and long breaks', () => {
  const tasks = [
    task('read', { title: 'Read the sources', estimated_minutes: 60 }),
    task('write', { title: 'Write the essay draft', estimated_minutes: 120, depends_on: ['read'], deadline: at(18, 23, 59) }),
    task('thesis', { title: 'Thesis chapter', estimated_minutes: 240, deadline: at(17, 23, 59) }),
  ];
  const r = P.plan({ tasks, events: [], blocks: [], now: at(14, 7, 0), lang: 'en' });
  assert.equal(r.quality.valid, true, JSON.stringify(r.quality));
  const lastRead = Math.max(...blocksOf(r, 'read').map((b) => b.end_at));
  assert.ok(blocksOf(r, 'write')[0].start_at >= lastRead, 'write starts after read ends');
  // The very difficult task starts inside the 09:00-13:00 peak window.
  const firstThesis = blocksOf(r, 'thesis')[0];
  assert.ok(new Date(firstThesis.start_at).getHours() >= 9 && new Date(firstThesis.start_at).getHours() < 13);
  // 15% of every day's free time stays unplanned.
  const perDay = {};
  r.add.forEach((b) => { const d = P.sod(b.start_at); perDay[d] = (perDay[d] || 0) + (b.end_at - b.start_at) / MIN; });
  Object.values(perDay).forEach((m) => assert.ok(m <= 14 * 60 * 0.85 + 1));
  // Same input, same plan.
  assert.deepEqual(P.plan({ tasks, events: [], blocks: [], now: at(14, 7, 0), lang: 'en' }).add, r.add);
});

test('plan: long break after two hours of demanding work', () => {
  const r = P.plan({ tasks: [task('t', { title: 'Very difficult thesis', estimated_minutes: 300, deadline: at(14, 22) })],
    events: [], blocks: [], now: at(14, 9, 0), lang: 'en', prefs: { maxTaskMinutesPerDay: 600 } });
  const b = blocksOf(r, 't');
  assert.ok(b.length >= 3);
  const gaps = b.slice(1).map((x, i) => (x.start_at - b[i].end_at) / MIN);
  assert.ok(gaps.some((g) => g >= 20), 'a long break appears: ' + gaps);
});

test('plan: missing durations are estimated and marked, capacity shortage is reported honestly', () => {
  const tasks = [task('a', { title: 'Assignment 1', deadline: at(14, 18) }), task('b', { title: 'Assignment 2', estimated_minutes: 180, deadline: at(14, 18) }),
    task('c', { title: 'Assignment 3', estimated_minutes: 180, deadline: at(14, 18) })];
  const events = [{ id: 'e1', title: 'Lecture', start_at: at(14, 10), end_at: at(14, 14) }];
  const r = P.plan({ tasks, events, blocks: [], now: at(14, 9, 0), lang: 'en' });
  assert.deepEqual(r.estimated, ['a']);
  assert.equal(r.analysis.a.duration.source, 'estimated');
  assert.ok(r.capacity.shortages.length > 0, 'not enough time before 18:00');
  assert.ok(r.capacity.short_minutes >= 0);
  assert.ok(r.quality.deadline_risks > 0);
  assert.equal(r.quality.valid, true); // risky, but no hard violation
});

test('replan: an overrun moves only the affected later session and is recorded for learning', () => {
  const tasks = [task('py', { title: 'Study Python', estimated_minutes: 60 }), task('rep', { title: 'Write report', estimated_minutes: 120 })];
  const blocks = [
    { id: 'b1', task_id: 'py', start_at: at(14, 9), end_at: at(14, 10), status: 'confirmed', locked: 0 },
    { id: 'b2', task_id: 'rep', start_at: at(14, 10, 15), end_at: at(14, 11, 15), status: 'confirmed', locked: 0 },
    { id: 'b3', task_id: 'rep', start_at: at(15, 9), end_at: at(15, 10), status: 'done', locked: 0 },
  ];
  const r = P.replan({ tasks, events: [], blocks, now: at(14, 10, 40), lang: 'en' }, { type: 'overrun', block_id: 'b1', actual_minutes: 100 });
  assert.deepEqual(r.history_entry, { task_id: 'py', category: 'study', estimated_minutes: 60, actual_minutes: 100 });
  assert.equal(r.diff.moved.length, 1);
  assert.equal(r.diff.moved[0].block_id, 'b2');
  assert.ok(r.diff.moved[0].to.start_at >= at(14, 10, 40));
  assert.ok(r.plan.keep.some((b) => b.id === 'b3' && b.status === 'done'), 'completed work is never moved');
  assert.equal(r.undo.blocks, blocks);
  assert.match(r.summary, /1 session\(s\) moved/);
});

test('replan: missed session is re-planned; unfinished work moves to tomorrow', () => {
  const tasks = [task('s', { title: 'Study', estimated_minutes: 60 })];
  const blocks = [{ id: 'm', task_id: 's', start_at: at(14, 9), end_at: at(14, 10), status: 'confirmed', locked: 0 }];
  const missed = P.replan({ tasks, events: [], blocks, now: at(14, 10, 30), lang: 'en' }, { type: 'missed', block_id: 'm' });
  assert.equal(missed.plan.add.filter((b) => b.task_id === 's').reduce((a, b) => a + (b.end_at - b.start_at) / MIN, 0), 60);
  const later = [{ id: 'u', task_id: 's', start_at: at(14, 16), end_at: at(14, 17), status: 'confirmed', locked: 0 }];
  const moved = P.replan({ tasks, events: [], blocks: later, now: at(14, 12), lang: 'en' }, { type: 'move_unfinished', to: 'tomorrow' });
  assert.equal(moved.diff.moved.length, 1);
  assert.ok(moved.diff.moved[0].to.start_at >= at(15, 8));
});

test('evaluate flags hard violations', () => {
  const tasks = [task('x', { estimated_minutes: 60, deadline: at(14, 12) })];
  const result = { add: [{ id: 'z', task_id: 'x', start_at: at(14, 23), end_at: at(15, 0), status: 'confirmed', locked: 0 }], keep: [], remove: [], conflicts: [], unscheduled: [] };
  const q = P.evaluate(result, { tasks, events: [], now: at(14, 9) });
  assert.equal(q.valid, false); assert.equal(q.outside_hours, 1); assert.equal(q.after_deadline, 1);
});

test('birthdays and anniversaries become yearly 00:00 reminders, not tasks (az + en)', () => {
  const now = new Date(2026, 10, 29, 22, 0).getTime();
  const r = P.parse("Anamın ad günü iyunun 12-sidir. Leyla's birthday is March 3, remind me every year. Toyumuzun ildönümü 20 avqust", now, {});
  assert.strictEqual(r.tasks.length, 0);
  assert.deepStrictEqual(r.reminders.map((x) => x.text), ['Anamın ad günü', "Leyla's birthday", 'Toyumuzun ildönümü']);
  r.reminders.forEach((x) => {
    const d = new Date(x.due);
    assert.strictEqual(d.getHours() * 60 + d.getMinutes(), 0, 'midnight');
    assert.ok(x.due > now, 'next occurrence is ahead');
    assert.deepStrictEqual(x.repeat, { type: 'yearly' });
  });
  assert.strictEqual(r.reminders[2].kind, 'anniversary');
  // every later year at 00:00, once a year
  const next = P.nextDue(r.reminders[0].due, { type: 'yearly' }, r.reminders[0].due);
  assert.strictEqual(new Date(next).getFullYear(), new Date(r.reminders[0].due).getFullYear() + 1);
  // typed without Azerbaijani letters (common on phones)
  const plain = P.parse('Vaqifin ad gunu 3 mart. Toyumuzun ildonumu 20 avqust', now, {});
  assert.deepStrictEqual(plain.reminders.map((x) => [x.text, x.kind]), [['Vaqifin ad gunu', 'birthday'], ['Toyumuzun ildonumu', 'anniversary']]);
  assert.strictEqual(P.parse('Clean the garage', now, {}).reminders, undefined);
});
