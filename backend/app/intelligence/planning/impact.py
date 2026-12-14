"""Change impact analysis: what a change touches, and the smallest planning scope that handles it.

The scheduling itself is planner.js (`replan`/`plan`, on the phone); this module decides WHAT needs
recalculation and reports protected conflicts, so nothing unrelated is moved:

  local   one task's sessions or one interval (a new meeting over two sessions)
  daily   one day (waking window changed for a weekday, a day-long event)
  weekly  wider (timetable version replaced, many tasks changed)

Protected blocks (locked, done) and confirmed fixed commitments are never proposed for moving; a clash
with them is reported as a conflict for the user to decide.
"""
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from app.intelligence.planning.availability import DEFAULT_TZ, blocks_time, expand_event

DAY = 86_400_000


@dataclass
class Impact:
    change: str
    scope: str                       # none | local | daily | weekly
    range_start: Optional[int] = None
    range_end: Optional[int] = None
    affected_blocks: List[str] = field(default_factory=list)   # unlocked sessions to re-plan
    protected_conflicts: List[dict] = field(default_factory=list)
    tasks: List[str] = field(default_factory=list)
    replan_change: Optional[dict] = None   # the planner.js replan() change to run on the device
    reasons: List[str] = field(default_factory=list)

    def to_dict(self):
        return self.__dict__.copy()


def _blk_overlaps(b, s, e):
    return int(b["start_at"]) < e and s < int(b["end_at"])


def analyze(entity: str, before: Optional[dict], after: Optional[dict], blocks: List[dict], now_ms: int,
            settings: Optional[dict] = None) -> Impact:
    tz = ZoneInfo((settings or {}).get("timezone") or DEFAULT_TZ)
    live = [b for b in blocks if not b.get("deleted") and b.get("status") not in ("done", "skipped") and int(b.get("end_at", 0)) > now_ms]

    if entity == "events":
        ev = after or before or {}
        horizon = now_ms + 14 * DAY
        occ = []
        for e in (x for x in (before, after) if x):
            if blocks_time(e.get("time_behavior"), bool(e.get("all_day")), e.get("participation")) and not e.get("deleted"):
                occ += expand_event(e, now_ms, horizon, tz)
        if not occ:
            return Impact("event_info_only" if after else "event_removed", "none",
                          reasons=["does not block time (information only)" if after else "nothing was planned around it"])
        s, e = min(o[0] for o in occ), max(o[1] for o in occ)
        hit = [b for b in live if any(_blk_overlaps(b, os, oe) for os, oe in occ)]
        imp = Impact("event", "local", s, e)
        for b in hit:
            if b.get("locked"):
                imp.protected_conflicts.append({"block_id": b["id"], "task_id": b.get("task_id"), "reason": "locked session overlaps the event"})
            else:
                imp.affected_blocks.append(b["id"])
                imp.tasks.append(b.get("task_id"))
        recurring = bool(ev.get("recurrence"))
        if recurring:
            imp.scope = "weekly"
        elif e - s >= 8 * 3600_000:
            imp.scope = "daily"
        imp.reasons.append(f"{len(imp.affected_blocks)} session(s) overlap; {len(imp.protected_conflicts)} protected")
        if imp.affected_blocks:
            imp.replan_change = {"type": "unavailable", "start": s, "end": e, "label": ev.get("title", "")}
        return imp

    if entity == "tasks":
        t = after or before or {}
        mine = [b for b in live if b.get("task_id") == t.get("id")]
        if after and (after.get("status") in ("done", "cancelled") or after.get("deleted")):
            return Impact("task_closed", "local" if mine else "none", affected_blocks=[b["id"] for b in mine if not b.get("locked")],
                          tasks=[t.get("id")], reasons=["future sessions of a finished task are removed"])
        if before and after and before.get("deadline") != after.get("deadline"):
            imp = Impact("deadline", "local", tasks=[t["id"]], affected_blocks=[b["id"] for b in mine if not b.get("locked")])
            late = [b for b in mine if after.get("deadline") and int(b["end_at"]) > int(after["deadline"])]
            imp.protected_conflicts = [{"block_id": b["id"], "reason": "locked session after the new deadline"} for b in late if b.get("locked")]
            imp.replan_change = {"type": "deadline", "task_id": t["id"], "deadline": after.get("deadline")}
            imp.reasons.append("only this task's sessions are re-planned")
            return imp
        if before is None and after:
            return Impact("new_task", "local", tasks=[after.get("id")], replan_change={"type": "urgent", "task": after} if after.get("priority") == "urgent" else None,
                          reasons=["the new task is placed in free time; existing sessions stay"])
        if before and after and before.get("estimated_minutes") != after.get("estimated_minutes"):
            return Impact("estimate", "local", tasks=[t["id"]], affected_blocks=[b["id"] for b in mine if not b.get("locked")])
        return Impact("task_edit", "none", reasons=["no planning field changed"])

    if entity == "plan_blocks":
        b = after or before or {}
        if after and after.get("status") == "skipped":
            return Impact("missed", "local", tasks=[b.get("task_id")], replan_change={"type": "missed", "block_id": b.get("id")},
                          reasons=["the missed session's remaining work is re-planned; the deadline stays"])
        if before and after and (before.get("start_at"), before.get("end_at")) != (after.get("start_at"), after.get("end_at")):
            s, e = int(after["start_at"]), int(after["end_at"])
            others = [x for x in live if x.get("id") != after.get("id") and _blk_overlaps(x, s, e)]
            return Impact("block_moved", "local" if others else "none", s, e,
                          affected_blocks=[x["id"] for x in others if not x.get("locked")],
                          protected_conflicts=[{"block_id": x["id"], "reason": "locked session at that time"} for x in others if x.get("locked")])
        return Impact("block_edit", "none")

    if entity == "settings":
        return Impact("waking_window", "daily", reasons=["sessions outside the new window are re-planned"],
                      affected_blocks=[b["id"] for b in live if not b.get("locked")])

    if entity == "schedules":
        return Impact("timetable", "weekly", affected_blocks=[b["id"] for b in live if not b.get("locked")],
                      reasons=["a new timetable version changes every week"])
    return Impact(entity, "none")
