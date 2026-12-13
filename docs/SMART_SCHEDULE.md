# Smart schedule (4.4.0, schema 7)

Rule-based "brain" for the Cahangir Launcher's Calendar hub and chat box. No language model, no network, no paid API.
Everything is computed from the user's own synced data; the phone computes the same day offline with planner.js.

## What it does

| Need | How |
| --- | --- |
| Learn how long work really takes | Done plan blocks (`actual_start`/`actual_end`) per **subject** (2+ samples) → category (3+) → all (3+); median of the last 20, trusted gradually, clamped 0.5..2.5. Early finishes shorten the next session, overruns lengthen it. Same rule in `planner.js learnedRatioFor`. |
| Goals (cyber security, physics exam...) | `goals` entity: weekly minutes, optional deadline, priority. Progress = done blocks of tasks with `goal_id`, or tasks with the same subject key. |
| Use free time well | `suggestFreeTime` / `slots.py`: <15 min nothing, 15–29 review, 30–49 sport (if a sport goal needs time), 50–99 a 50-min focus, ≥100 a 90-min deep session; 10 min stay free after each block; a goal ranks lower after each block and gets at most 3 a day; goals ranked by missing minutes × exam urgency (last 14 days) × priority. With no goals: sport and self-development. Suggestions are never saved until accepted. |
| University and work hours | Lessons are the timetable's weekly events. Work hours are weekly BUSY events with `source = work` (`PUT /api/smart/work-hours`). |
| Staying late / leaving early / a day off | One-day `events.exceptions` (moved / cancelled) on those series (`POST /api/smart/day-override`, or the chat: "bu gün işdə 19:00-a qədər qalacam", "15-də tez çıxacam", "sabah universitetə getmirəm"). |
| Temporary things | "15 dəqiqə sonra iclas başlayacaq" → reminder for this device (`source = smart`, 5-min early alert). Mail text → candidates only (`POST /api/smart/mail/parse`). Over by a day → one line in `smart_archive`, the reminder is removed; archive lines older than 120 days are forgotten. |
| Questions | when is X · am I free at 10 · what now / next · the 9:00 work will run late (returns a `replan` client action) · what should I do · how are my goals · how long does X usually take. |
| Teaching | `öyrən: <ifadə> = <mənası>` (alias: run the meaning) or `öyrən: <ifadə> = cavab: <cavab>` (fixed answer). Unknown messages reply with `teachable: true`. |

## API (`/api/smart`, device token)
`GET today` · `POST ask` · `POST teach` · `GET phrases` · `DELETE phrases/{id}` · `GET goals/progress` · `GET learning` ·
`GET|PUT work-hours` · `POST day-override` · `POST items` · `POST maintenance` · `GET archive` · `POST mail/parse`.
Goals CRUD: `/api/goals`. Goals sync through `/api/sync` like tasks.

## Rollback
Schema 7 is additive (new tables `goals`, `smart_phrases`, `smart_archive`; nullable `tasks.goal_id`). A 4.3.0 backend
ignores them. A schema-6 server ignores the launcher's `goals` array, so goal rows stay pending on the phone.

## Later: a local model
`reasoner.py` defines the `Reasoner` seam. A local model may be added behind `CAHANGIR_LOCAL_REASONER` (explicit opt-in);
it gets the question plus a small explicit context and may only answer what the rules could not.
