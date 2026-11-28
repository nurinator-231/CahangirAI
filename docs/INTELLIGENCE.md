# Planning intelligence — algorithms and rules

All of this is deterministic JavaScript in `shared/planner/planner.js` and
`shared/planner/intelligence.js`, identical on Windows and Android, offline, no AI
service. Every default below is a named constant (`DEFAULT_PREFS`, `INTEL_DEFAULTS`,
`WEIGHTS`, `PRIO_WEIGHTS`) and can be overridden through the planner preferences.

## Flow

```
text / TXT / audio transcript / Gmail proposal
   → parse() / ingestText()       candidates + confidence + ambiguity + duplicates
   → proposals (Inbox) or direct save (clear items only)
   → analyzeTask()  estimateDuration() (calibrated from execution_logs)
   → evaluatePriority()/rankTasks()
   → schedule()  (hard constraints, then preferences)  → plan with explanations
   → detectConflicts()  evaluatePlan()
   → planOps() → plan_blocks + reminders + plan_revisions (undo)   → sync → devices
   → session done/missed → execution_logs → calibrate() → next estimates
   → change (event/task/missed/overrun/Google) → replan() (only affected sessions)
```

## Understanding input (`parse`, `ingestText`, `respond`)

* Rule-based English + Azerbaijani: dates (today/sabah/weekdays incl. "cümə axşamı",
  "15 May", "20.11", ISO, "in 3 days"), times ("saat 10-da", "axşam 7", "3pm"), durations
  ("2 saat", "yarım saat", "1.5h"), deadlines ("-dək", "qədər", "due", "by"), recurrence,
  priority words, categories.
* Missing facts stay `null`. "gələn həftə / next week" → a question, never a date.
  "end of the week" → an *assumed* date that is flagged.
* `ingestText` scores each candidate: start 0.9; −0.35 vague date, −0.1 missing duration,
  −0.3 past deadline/−0.4 past time, −0.2 assumed date, −0.3 unclear title, −0.3 vague
  intention ("bir az", "bəlkə", "işləyərəm", "maybe", "if I have time" — becomes an
  optional *intention*), −0.5 exact duplicate / −0.2 possible duplicate.
  `auto_ok` (saved immediately) only when confidence ≥ 0.75 and none of: vague/assumed/
  past date, unclear title, intention, duplicate. Everything else becomes a pending
  proposal with its question.
* Duplicates: token-overlap similarity (stop words removed, crude 5-letter stemming for
  Azerbaijani suffixes) ≥ 0.6 on the same deadline day (tasks) or ≥ 0.4 within 30 min
  (events). Duplicates are reported, never merged.
* `respond()` answers questions **from the stored data** (availability now/day/week,
  can-I-fit, most important, this week's deliverables, today/tomorrow agenda), and
  turns commands into structured operations (create, apply_plan, complete_task) that the
  UI executes — with confirmation when `requires_confirmation`.

## Task analysis (`analyzeTask`)

Complexity = weighted mean of available factors (weights renormalised when a factor is
unknown):

| factor | weight | value |
|---|---|---|
| duration | 0.35 | log scale: 15 min → 0, 8 h → 1 |
| nature of work | 0.35 | thinking-heavy keywords 1.0, routine/admin 0.1, other 0.4 |
| stated difficulty | 0.20 | (difficulty − 1)/4, only if the user rated it |
| prerequisites | 0.10 | min(1, count/3) |

Why these weights: duration and kind of work are the two signals available for almost
every task; a user rating is the most reliable but usually absent; dependencies matter
mainly for ordering, so they weigh least. Level: ≥ 0.66 high, ≥ 0.33 medium.
Cognitive load high when difficulty ≥ 4, focus required, or thinking-heavy work ≥ 45 min.
Uncertainty: unknown estimate = 1, else 0.15 (user-stated) or 0.3 + 0.35·complexity (+0.15
if > 4 h).

`decompose()` splits only multi-step work (templates: presentation, writing, programming,
exam) that is ≥ 120 min or high complexity; step estimates are proportional suggestions
whose sum equals the stated estimate. Subtasks are chained by `depends_on`, carry the
parent's deadline; the parent becomes a container (not scheduled itself) and is never
marked done automatically.

## Duration prediction and learning (`calibrate`, `estimateDuration`)

Evidence: `execution_logs` with outcome *completed*, a planned/estimated duration and an
**actual duration the user stated** (minutes or start/stop), not excluded, newer than the
learning reset.

1. r = ln(actual / estimate) per record (log-ratios make 2× and 0.5× symmetric).
2. With ≥ 5 records: drop |r − median| > 3·max(0.1, 1.4826·MAD) (robust outliers — one
   10× day is ignored).
3. Shrink towards "your estimates are right": r̂ = n·mean / (n + k), k = 4 (a prior worth
   four observations), ratio = clamp(e^r̂, 0.5, 3).
4. Range: optimistic from the 25th percentile, pessimistic from the 90th (shrunk the same
   way, +0.2 in log space while n < 8).
5. Applied per category with ≥ 3 records, else pooled over all categories, else not at all
   (method `stated`). Confidence = (n/(n+k)) / (1 + sd).

Scheduling uses the calibrated *recommended* duration (`durations` input) and says so in
the explanation; the stored estimate is never changed. Users can switch calibration off
(`apply_calibration` preference), reset it (`learning_reset_at`), or exclude records.
Without an estimate the engine offers a labelled suggestion (20/60/120 min by complexity)
and still asks; nothing is scheduled on a guess.

## Priority (`evaluatePriority`, `rankTasks`)

score = 0.40·urgency + 0.35·importance + 0.15·blocking + 0.10·quick-win, where
importance urgent 1 / high 0.75 / medium 0.5 / low 0.2; urgency = 1/(1 + hours/24),
raised by low slack (free working minutes before the deadline minus the estimate);
blocking = open tasks waiting for it (/3); quick-win = estimate ≤ 30 min.
**Hard facts outrank the score**: overdue first, then deadline-infeasible (slack < 0),
blocked tasks last. Classes: urgent_important, time_sensitive, important_not_urgent,
flexible, optional, blocked.

## Scheduling (`schedule`)

Greedy constructive scheduler in dependency order (Kahn's algorithm, ties by effective
deadline − priority shift). OR-Tools was evaluated and not used: it is a ~100 MB native
dependency unavailable in the WebView and on old 32/64-bit Atom hardware; the instance
sizes (tens of tasks, two weeks) are handled well by the greedy method, which is also
fully explainable.

Hard constraints (never violated): working window per day; fixed events expanded with
RRULE/exceptions, each blocked with max(transition buffer, travel time) on both sides plus
preparation before; extra unavailable periods; locked/done sessions kept; a prerequisite's
last session ends before a dependent starts; deadlines (unless the user allows late work);
daily capacity (480 min total, 180 min per task, 240 min of demanding work); unsplittable
tasks need one slot of the full length; minimum session 25 min (no useless fragments).
Preferences: earliest feasible slot (reduces deadline risk), ≤ 90-min sessions with 10-min
breaks, demanding work placed in the focus window when that is possible **the same day**.
Effective deadline of a prerequisite = min(own, dependent's deadline − dependent's work).
What does not fit is reported (`deadline_at_risk`, `no_free_time`, `needs_estimate`,
`blocked_by_dependency`, `dependency_cycle`) with alternatives — never dropped silently.

## Availability (`availability`, `availabilityAt`, `findSlot`)

Segments: busy / tentative (commitments), transition (prep/travel/buffer), planned (work
sessions), focus (≥ 60 min free), short (≥ 25), low_effort (≥ 10), fragment (< 10),
outside_hours, sleep. Unknown event length (60 min assumed) and unknown travel time are
reported as notes; they are never filled with invented numbers.

## Conflicts (`detectConflicts`)

Event overlap (high; medium if tentative), insufficient travel (known travel > gap,
different locations), travel unknown (info), insufficient preparation, session overlaps
event/session, session outside hours, session after deadline, dependency order,
dependency cycle, impossible deadline (critical: estimate > free working time before it),
overloaded day, possible duplicate. Each has `why`, `solutions` with consequences and
`requires_confirmation` (always for anything that changes a fixed commitment).

## Re-planning, revisions, undo (`replan`, `planOps`, `undoOps`)

`replan(change)` releases only affected sessions: those clashing with a new/changed event
(incl. buffers), of a changed task and its dependents, overlapped by an overrun, or chosen
by the user; a missed session is marked skipped and exactly its time is re-planned.
Everything else is kept unchanged. Re-adding a session at the same time is not a change.
Confirmation is required when a deadline becomes at risk, a pinned session is involved, or
more than 3 sessions move. Every applied plan stores a `plan_revisions` row (added,
removed and updated sessions); undo deletes what it added (unless already worked on) and
restores what it removed.

## Quality metrics (`evaluatePlan`)

hard_violations (must be 0), deadline_compliance, fragments, sessions_per_task,
max_daily_minutes, context_switches_per_day, conflicts_by_type. The university-week
fixture in `intelligence.test.js` asserts 0 hard violations, 100 % deadline compliance and
0 fragments.

## Time zones and DST

All times are epoch ms; calendar arithmetic uses the device's local zone with
`setDate`/`setHours`, so recurring times keep their wall-clock time across DST (tested in
America/New_York). Google events are converted with the event/calendar time zone on the
server; RRULE occurrences are expanded on the device in local time, which is exact when the
device and calendar share a zone (documented limitation otherwise).
