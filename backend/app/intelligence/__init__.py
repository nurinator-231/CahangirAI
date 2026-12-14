"""Cahangir's deterministic (rule-based) intelligence.

Everything here works without any AI provider. Layers, each testable on its own:

  common/          normalization (Azerbaijani-first, span-preserving folding), field confidence states, schemas
  parsing/         dates, times, durations, recurrence, intents
  classification/  which entity an input describes
  extraction/      titles, people, structured drafts
  validation/      required fields, temporal sanity, conflicts
  learning/        personal vocabulary and confirmed corrections (auditable, reversible, bounded)
  planning/        availability (waking/busy/work/free intervals) and change impact analysis;
                   the scheduling algorithm itself stays in shared/planner/planner.js
  ingestion/       the Sources inbox pipeline (RECEIVE → … → APPROVE/IMPORT)
  ocr/             timetable table reconstruction from OCR word boxes; replaceable OCR engines
  speech/          replaceable speech-to-text engines and accuracy metrics
  integrations/    Google Calendar / Gmail normalizers and incremental-sync state (no network here)

The command pipeline (`command.py`) ties them together for the home-screen chat box and microphone:
TEXT/TRANSCRIPT → NORMALIZE → INTENT → ENTITIES → VALIDATE → CONFIRMATION POLICY → EXECUTE → RESPONSE.
"""
