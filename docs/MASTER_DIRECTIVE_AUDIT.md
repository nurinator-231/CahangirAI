# Master directive: audit and plan (2026-12-10)

Phase 0 of the "Universal personal management" directive. Written from the code, not from older docs.
Repositories at the start: `CahangirAI` `main` = `e9a5d22`; `cahangir-launcher` `main` = `b364fb5`.
Work branch in both: `claude/elegant-cori-kp5wrs`. Production was not touched.

Baselines (cloud container, before any change): backend `pytest` **106 passed**; `planner.js` node tests
**40 passed** (`TZ=Asia/Baku`); launcher `testDebugUnitTest assembleDebug` see §14.

## 1. Architecture (as built)

```
             ┌───────────────────────── Galaxy S25 ─────────────────────────┐
             │ Cahangir Launcher (Compose, one Activity)                     │
             │  Home grid · Dock · Apps panel ─▶ All apps (paged)            │
             │  Tools hub · Cahangir menu ─▶ Tasks/Plan/Timetable/Alarms/…   │
             │  LocalStore (SQLite JSON rows, outbox) ── SyncEngine v2 ──┐   │
             │  planner.js on Rhino (plan/replan/agenda/parse)           │   │
             │  ReminderAlarms ─ AlarmService ─ AlarmActivity            │   │
             └───────────────────────────────────────────────────────────┼───┘
                                                       Tailscale, bearer │
             ┌──────────── Debian: CahangirAI (FastAPI + SQLite) ────────▼───┐
             │ /api/sync (server_rev, base_rev, conflicts, tombstones)       │
             │ /api/{tasks,events,plan-blocks,reminders,...} (REST, idempotent)│
             │ /api/ai/* (opt-in free providers)  /api/account|pairing (owner)│
             │ entities.py (declarative columns)  database.py (migrations v1-5)│
             └────────────────────────────────────────────────────────────────┘
 shared/planner/planner.js = the only scheduling engine (Node tests, Rhino on the phone, Tauri on Windows)
```

## 2. Planner capabilities (`shared/planner/planner.js`, 1,285 lines)

Rule-based az/en `parse` (tasks/events/durations/dates/recurrence), `schedule` (deadline/score order, dependencies,
splitting into sessions, breaks, buffers around events, daily caps, reserve, energy peak, locked blocks never moved,
conflicts with alternatives), `plan` (task analysis + estimates + capacity + quality), `replan` (overrun, early,
missed, urgent, deadline, cancel_event, unavailable, move_unfinished) with diff and undo, `dayAgenda`, `weekOverview`,
`capacityReport`, `freeIntervals`, reminders for deadlines/blocks/events. 40 cross-engine fixtures.

Gaps found: **every `all_day` event is ignored for availability** (a confirmed all-day conference does not block, and
there is no "optional" participation); one waking window for every weekday (`dayStart/dayEnd` + `workDays`);
recurring events have no semester bounds or exceptions (cancelled/moved lesson).

## 3. Entities (`backend/app/entities.py`, schema 5)

Synced: `reminders` (notify_devices ownership, task_id/event_id), `memories`, `projects`, `tasks` (intelligence
fields v4), `events` (`confirmed` is the protect flag), `plan_blocks` (`locked` protect flag, actual times),
`clipboard_items`. Common: id, created_at, updated_at, deleted, server_rev, origin_device.
Server only: devices, accounts, sessions, pairing tables, sync_conflicts, idempotency_keys, ai_usage, security_events.
Relationships are by id (`reminders.task_id/event_id`, `plan_blocks.task_id`, `tasks.parent_id/depends_on`).
Missing: birthdays, holidays, schedule header (semester/version), event time behaviour, provenance (external id,
source reference), task earliest start / preferred time / confirmation state, an ingestion inbox, a personal vocabulary.

## 4. Launcher functionality

Home grid (clock, focus, assistant capsule, apps panel; drag/resize), dock 1-10 apps, paged All apps with folders,
games, custom order, finger-driven expansion; Tools hub; Settings; Cahangir menu → Tasks, Plan (preview/undo),
Timetable (ML Kit OCR on the phone → weekly events `source=timetable` + local history), Alarms, Devices (pairing,
QR approval), Status, Memory, AI chat (server AI router). Voice: honest "unavailable" panel. No widgets.

## 5. API contract

`docs/contract/launcher-contract.json` v1 (sync protocol 2, min schema 3) lists every endpoint/field the launcher uses;
both repos test it. New launcher-facing endpoints must be added to both copies.

## 6. Sync

Revision cursor, per-item `base_rev`, idempotent duplicate pushes (`noop`), conflict log with both versions,
protected flags, tombstones, `Idempotency-Key` on REST. Launcher: outbox rows with `localVersion` so a late ack never
clears a newer edit; rejected rows parked; JobScheduler with backoff. **Adding an entity = server spec + migration +
`SyncPushRequest` field + launcher `LocalStore.SYNCED` + contract.** Old launchers ignore unknown delta keys.

## 7. Notifications

Launcher alerts only for reminders whose `notify_devices` lists it (or unassigned ones). One exact AlarmManager
alarm for the earliest due reminder, `AlarmService` rings until Stop/Snooze/Done, lock-screen `AlarmActivity`, boot and
time-zone re-arm, quiet hours. Only "this phone on/off" can be chosen in the UI; no per-device picker, one trigger per
reminder, no custom sound per reminder.

## 8. Home screen and widgets

`HomeScreen` = Column(top bar, `HomeCanvas` grid filling the remaining height, dock). The grid is exactly one screen
tall; nothing scrolls. Swipe up drives `AppsExpansion` (draggable + nested-scroll post-scroll), swipe down opens the
shade, long-press opens the editor. No `AppWidgetHost`; `CahangirWidgets.kt` is UI pieces for Cahangir pages, not home
widgets. All apps pages are fitted grids (no vertical scrolling inside a page).

## 9. Missing (by directive section)

Python intelligence package and command pipeline (§1, §7, §26); availability with time behaviour (§5); impact
analysis (§6); Sources inbox + server OCR table reader (§8, §9); STT adapter, vocabulary, learning (§10); Gmail /
Calendar (§8.4-8.5); device selector (§11); Workspace (§13); home vertical scroll + widgets (§14, §15); AI registry
foundation (§16).

## 10. Technical debt and risks

- Two OCR paths would be a risk: the phone already reads timetables with ML Kit; the server reader must produce the
  same lesson shape and the same import rules (preview → confirm, versioned replace).
- `planner.js` is copied into the launcher; every change needs `scripts/sync-shared.sh` and new fixtures.
- Production runs schema 5; schema 6 must be additive only and rehearsed before deployment (user decision).
- Speech recognition cannot be measured here (no audio dataset, no device). Claims must stay honest.
- AppWidgetHost and the scroll/gesture work can only be compiled and unit-tested in the cloud; feel and frame times
  need the S25.

## 11. Files to modify

Backend: `entities.py`, `database.py` (v6), `models.py`, `main.py`, `routers/entity_router.py` (search columns),
contract files, `config.py` (version). New: `app/intelligence/**`, `routers/assistant_router.py`,
`routers/sources_router.py`, `routers/planning_router.py`, `app/ai/registry.py`.
Planner: `planner.js` (+ fixtures). Launcher: `LocalStore`, `CahangirApi`, `CahangirRepository`, `CahangirViewModel`,
`AssistantPanel`, `VoicePanel`, `HomeScreen`, `LauncherApp`, `LauncherViewModel`, `Hubs.kt`, `LauncherConfig`, `MainActivity`,
new `feature/workspace/**`, `feature/widgets/**`.

## 12. Files that stay untouched

Pairing/owner/QR code (`pairing*.py`, `account*.py`, `owner_auth.py`, `ApprovePairing.kt`), `security.py`, `backup.py`,
deploy scripts, the deprecated `app/` Android app, the alarm ringing path (`AlarmService`, `AlarmActivity`) except for
reading the new fields, All apps folders/ordering logic.

## 13. Phases (as executed)

1. Schema v6 + validation + provenance + dedup. 2. `app/intelligence` parsing/classification/confidence/learning.
3. Availability + impact analysis + `planner.js` time behaviour and per-weekday windows. 4. Sources inbox, OCR table
reader. 5. STT adapter and vocabulary. 6. Calendar/Gmail normalizers and sync state (mock-tested, no credentials).
7. Device-targeted reminders. 8. Workspace. 9. Home scroll. 10. Widgets. 11-12. Tests, docs, report.

## 14. Regression tests that protect current behaviour

Existing: backend 106 (sync, contract, pairing, migration/backup, AI router), planner 40 fixtures, launcher unit tests
(LocalStore rules, SyncEngine, PlanBridge, Timetable, contract, AppIdentity, HomeGrid, config migrations). Added in
this work: migration v5→v6 keeps every row; old sync clients unaffected; existing fixtures unchanged after the planner
change; legacy `all_day` behaviour kept when `time_behavior` is absent; config without `widgets` loads unchanged.
