// Typed access to the shared intelligence engine (shared/planner/intelligence.js), the
// same code the Android app runs. All actions are built as storage-agnostic operations
// by the shared engine; this file only applies them to the local Rust store.
// @ts-ignore - plain JS module shared with the Android WebView
import "../../../shared/planner/planner.js";
// @ts-ignore
import * as IntelModule from "../../../shared/planner/intelligence.js";
import { api, EntityName } from "./api";

export const Intel: any = (window as any).CahangirIntelligence || (IntelModule as any).default || IntelModule;

export interface Ops {
  upsert: Partial<Record<EntityName, any[]>>;
  remove: Partial<Record<EntityName, string[]>>;
  skipped?: { id: string; reason: string }[];
}

/** Applies shared-engine operations: removals first, then upserts (each entity saved in one batch). */
export async function applyOps(ops: Ops) {
  for (const [entity, ids] of Object.entries(ops.remove || {})) {
    for (const id of ids || []) await api.remove(entity as EntityName, id);
  }
  for (const [entity, rows] of Object.entries(ops.upsert || {})) {
    if (rows && rows.length) await api.saveMany(entity as EntityName, rows);
  }
}

export interface PlanData {
  tasks: any[];
  events: any[];
  blocks: any[];
  reminders: any[];
  execution_logs: any[];
  preferences: any[];
  plan_revisions: any[];
  proposals: any[];
}

/** Durations to schedule with, learned from execution history (never overwrites estimates). */
export function learnedDurations(d: PlanData, prefs: any, lang: string) {
  return Intel.scheduleDurations(d.tasks, d.execution_logs, d.preferences, { prefs, lang });
}

export async function loadPlanData(): Promise<PlanData> {
  const [tasks, events, blocks, reminders, execution_logs, preferences, plan_revisions, proposals] = await Promise.all([
    api.list("tasks"), api.list("events"), api.list("plan_blocks"), api.getReminders(false),
    api.list("execution_logs"), api.list("preferences"), api.list("plan_revisions"), api.list("proposals"),
  ]);
  return { tasks, events, blocks, reminders, execution_logs, preferences, plan_revisions, proposals };
}
