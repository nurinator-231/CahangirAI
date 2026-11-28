# Testing

## Automated tests (Linux build environment, release 1.1)

| Suite | Command | Result |
|---|---|---|
| Backend: API, auth, sync incl. v3 entities/old-client compatibility/completion-wins/deletion-wins, migrations v1→v3 and v2→v3, backup/restore, AI router, **Google** (fake Google), email extraction, TXT/audio ingestion | `cd backend && python -m pytest -q tests` | **81 passed** |
| Shared engine (NLU, scheduler, intelligence, operation builders) | `TZ=Asia/Baku node --test shared/planner/*.test.js` | **56 passed** |
| Same + DST transitions | `TZ=America/New_York node --test shared/planner/*.test.js` | **57 passed** |
| Windows app — Rust unit (incl. v2→v3 migration, server-API allow-list) | `cd desktop/src-tauri && cargo test --lib` | **11 passed**, clippy 0 warnings |
| Windows app — type check / production build | `cd desktop && npx tsc --noEmit && npm run build` | pass |
| Android — JVM unit (schema drift vs backend v3, reminders, P2P, sync protocol) | `./gradlew :app:testDebugUnitTest` | **10 passed**; `assembleDebug` ok; lint 0 errors |
| Cross-component sync (live backend + Rust engine + Kotlin engine) | `scripts/integration-test.sh` | pass |
| Both UIs headless vs live backend | `node scripts/ui-e2e.js` | **19 checks passed** |

### Failure / recovery scenarios and where they are proven

| # | Scenario | Test |
|---|---|---|
| 1 | Duplicate task submitted twice | `intelligence.test.js` duplicates/idempotent; `test_ingest.py` idempotent sources |
| 2 | Conflicting deadlines / 5 impossible workload / 30 schedule impossible after new commitment | `intelligence.test.js` conflict detection, "schedule becoming impossible" |
| 3 | Missing task duration | "never invents…", "insufficient history", `needs_estimate` |
| 4 | Ambiguous date / 12 incorrectly recognised date | ingestion tests (`gələn həftə`, past/assumed dates); `test_email_extract.py` ambiguous dd.mm |
| 6 | New urgent task/commitment | "new urgent commitment: only clashing sessions move" |
| 7 | Rescheduled class / 8 cancelled event | "rescheduled class (event moved) and cancelled event"; `test_google.py` moved/deleted |
| 9 | Task taking longer / 10 missed task | overrun, missed-session and estimate-raised replan tests |
| 11 | MP3 transcription failure / 13 invalid TXT | `test_ingest.py` (engine unavailable, no speech, corrupt audio, binary/oversized TXT) |
| 14 | Phone offline / 15 backend unavailable / 17 Windows offline / 19 interrupted sync | integration test (offline queue, reconnect, retried pushes are no-ops) |
| 18 | Simultaneous edits on two devices | `test_sync.py` conflicts, completion-wins, deletion-wins; `test_google.py` concurrent changes |
| 20 | Duplicate notification prevention | deterministic reminder ids (`eventReminders`, plan ops) |
| 21 | Time-zone change / 22 DST | DST test (America/New_York); Android/Rust reminder DST tests |
| 23 | Recurring event exception | "recurring event exceptions"; `test_google.py` recurring |
| 24 | Task/event crossing midnight | "event crossing midnight" |
| 25 | Migration / 26 backup restoration | `test_migration_backup.py` |
| 27 | Learning from repeated errors / 28 insufficient history / 29 user correction | calibration tests (outliers, shrinkage, reset, opt-out, exclusion) |
| 16 | Phone reboot | not automatable here — manual step 5 below |

Google acceptance tests 1–16 (new/changed/deleted/recurring events, appointment vs informational mail, invitation
already in the calendar, verified cancellation, lost Gmail/Calendar push recovered, token expiry, revocation, invalid sync
token, concurrent changes, planner recalculation notice, no unauthorized writes): `backend/tests/test_google.py`, run
against `tests/fake_google.py` (models sync tokens/410, ETags/412, history/404, 401/invalid_grant, 429/5xx/quota).

**Not verified in this environment:** real Google accounts (no credentials here — use the 10-minute check below), real
speech-to-text (faster-whisper installs, but its model download is blocked by the build sandbox's network policy),
physical Android/Windows devices.

### End-to-end UI checks (headless Chromium)

* **Windows UI** (production bundle, Tauri IPC mocked in memory): the brief's example sentence → 1 task (deadline Fri 23:59, 120 min, *study*) + 1 commitment (tomorrow 10:00) + a question about the lesson length → save → plan split into 90 + 30 min sessions around the lesson with explanations → accept → blocks + deadline/event/block reminders created; every view opened without console errors.
* **Android WebView UI** (real `www/` assets, `CahangirBridge` mocked in memory): legacy localStorage items migrated into native storage keeping their ids (merged with the row v1 had already mirrored, no duplicate), same planner flow in Azerbaijani, task completion marks its reminders done, the existing reminder list and chat reminder command still work, no console errors.

### Real desktop binary (Linux build under Xvfb, live backend)

The actual Tauri app was started headless twice: it created and migrated its database, rendered the UI with the production CSP, accepted pairing data, opened the P2P port (unsigned request → HTTP 401), **fired a due reminder from the Rust engine** while running, pulled a task created by another device through the **background sync loop**, pushed its local reminder, reported its P2P address, and fetched the mesh key.

### Google — 10-minute check with a real account

1. Configure the OAuth client (GOOGLE.md), connect from *Assistant → Google*. Status shows your e-mail and "poll every 3 min".
2. Create an event in Google Calendar for tomorrow → within 3 min (or *Sync now*) it is in the planner's Today/Week view.
3. Move it so it overlaps a planned session → the Inbox shows a *calendar_change* notice → *Re-plan* moves only that session.
4. Delete it in Google → disappears from Cahangir; its reminder does not fire.
5. Send yourself "Görüş 3 dekabr saat 15:00-da təsdiq edildi" → a pending *event* proposal appears; a newsletter with a date does not.
6. Forward a Google Calendar invitation for an event already in your calendar → recognised (no proposal in the Inbox).
7. Remove Cahangir at myaccount.google.com → permissions → next sync shows *revoked*; reconnect works.

## What could not be verified here (needs physical devices)

No Windows machine or Android device/emulator was available in the build environment. The following must be checked by hand; the procedure below takes about 20 minutes.

* Windows: toast notifications, autostart after reboot, tray behaviour, clipboard watcher, firewall prompt, the MinGW-built installer on a real Windows 10/11.
* Android: AlarmManager delivery with the screen off / Doze, full-screen alarm, notification actions, boot/time-zone re-arming, share sheet, real P2P with the PC over Wi-Fi/Tailscale, speech recognition/TTS.

## Manual verification procedure

Preparation: server running (`curl http://<server>:8000/api/health`), Windows app and Android app installed and paired (see INSTALL.md). On the phone set *Battery → Unrestricted* and grant the permissions shown in Settings.

1. **Task sync Android → Windows.** Phone → Planlayıcı: “Cüməyə qədər hesabat, 2 saat” → Anla → Saxla. Within ~1 min (or press *Sync* on Windows) the task appears in Windows → Planner → Tasks.
2. **Edit sync.** On Windows change the estimate to 90 min. Phone: pull to refresh by opening the tab after ≤15 min or *Ayarlar → İndi sinxron et* → shows 90 min.
3. **Daily plan.** Windows → Planner → *Plan my time* → read the reasons → *Accept*. Check *Today/Week*; sessions avoid commitments and have 10-min breaks. The same sessions appear on the phone after sync.
4. **Persistence.** Quit both apps completely (Windows: tray → Çıxış; Android: swipe away) and reopen — everything is still there offline.
5. **Reminders.**
   * Windows: create a reminder 2 min ahead, close the window (tray) → a Windows toast appears on time.
   * Android: create a reminder 2 min ahead, lock the phone → alarm notification/full-screen alarm on time; tap *💤 10 dəq.* → rings again 10 min later; tap *✓ Oldu* → marked done on both devices after sync.
   * Android reboot test: reminder 5 min ahead, reboot phone, don't open the app → still rings.
   * Recurring: “hər gün saat 8-də dərman” → rings next morning; the due date advances on both devices.
6. **Offline.** Turn on airplane mode on the phone; add a task; turn it off → within one sync interval it appears on Windows (Ayarlar shows *gözləyən: 0* afterwards).
7. **File transfer.** Windows → File transfer → choose the phone (Tailscale or LAN address) → *Check* (shows the phone's name) → send a file. On the phone it appears in `Download/Cahangir`. Both histories show the same SHA-256. Repeat phone → PC from *Fayllar*.
8. **Clipboard.** Windows: enable *Share automatically*, copy text → phone toast; the text is on the phone's clipboard. Phone: copy text, *Pano → Kopyaladığımı göndər* → paste on Windows. Copying the same text again does not ping-pong.
9. **AI fallback.** With two providers configured, temporarily set an invalid key for the first one → planner still parses with AI via the second (Settings shows the first as `auth_failed`). Remove all keys → the planner says “AI əlçatmazdır… daxili qaydalar” and still works.
10. **No paid usage.** `curl -H "Authorization: Bearer <device token>" http://<server>:8000/api/ai/providers` shows only enabled providers, their free-tier budgets and today's usage.
11. **Revocation.** Windows → Devices → revoke a test device with the admin token → that device's sync shows “girişi ləğv edilib”, and P2P from it is refused.
