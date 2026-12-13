"""Weekly goals (cyber security, physics exam...) and how far this week has got.

A goal is a synced entity (goals): title, category, weekly_minutes, optional deadline (exam day),
priority, active. Progress counts finished plan blocks of tasks linked to the goal (tasks.goal_id) or,
for unlinked tasks, tasks whose subject matches the goal's subject ("Fizika ev tapşırığı" counts for
the "Fizika imtahanı" goal).
"""
from datetime import datetime, time, timedelta
from typing import List
from zoneinfo import ZoneInfo

from app.intelligence.smart.subjects import subject_key

MIN = 60_000


def week_bounds(now: datetime):
    start = datetime.combine((now - timedelta(days=now.weekday())).date(), time(0, 0), now.tzinfo)
    end = start + timedelta(days=7)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def active_goals(conn) -> List[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM goals WHERE deleted = 0 AND active = 1 ORDER BY created_at;")]


def progress(conn, now: datetime) -> List[dict]:
    lo, hi = week_bounds(now)
    goals = active_goals(conn)
    keys = {g["id"]: (g.get("subject") or subject_key(g["title"])) for g in goals}
    done = {g["id"]: 0 for g in goals}
    planned = {g["id"]: 0 for g in goals}
    rows = conn.execute(
        "SELECT b.start_at, b.end_at, b.actual_start, b.actual_end, b.status, t.title, t.goal_id FROM plan_blocks b "
        "JOIN tasks t ON t.id = b.task_id WHERE b.deleted = 0 AND b.status != 'skipped' AND b.start_at < ? AND b.end_at > ?;",
        (hi, lo)).fetchall()
    for r in rows:
        gid = r["goal_id"] if r["goal_id"] in done else None
        if gid is None:
            k = subject_key(r["title"] or "")
            gid = next((g for g, key in keys.items() if key and key == k), None)
        if gid is None:
            continue
        if r["status"] == "done":
            a0, a1 = r["actual_start"] or r["start_at"], r["actual_end"] or r["end_at"]
            done[gid] += max(0, (a1 - a0) // MIN)
        else:
            planned[gid] += max(0, (r["end_at"] - r["start_at"]) // MIN)
    out = []
    for g in goals:
        w = g.get("weekly_minutes") or 0
        out.append({**{k: g[k] for k in ("id", "title", "category", "weekly_minutes", "deadline", "priority")},
                    "done_minutes": done[g["id"]], "planned_minutes": planned[g["id"]],
                    "percent": int(min(100, done[g["id"]] * 100 // w)) if w else 0})
    return out
