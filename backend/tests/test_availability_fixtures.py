"""The shared availability fixture (shared/planner/fixtures/availability.json) also runs on planner.js
(availability.test.js): the backend and every client compute free time the same way."""
import json
import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.intelligence.planning.availability import day_availability

TZ = ZoneInfo("Asia/Baku")
CASES = json.loads((Path(__file__).resolve().parents[2] / "shared/planner/fixtures/availability.json").read_text("utf-8"))["cases"]


def resolve(v):
    if isinstance(v, list):
        return [resolve(x) for x in v]
    if isinstance(v, dict):
        if "$local" in v:
            y, mo, d, h, mi = map(int, re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$", v["$local"]).groups())
            return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp() * 1000)
        return {k: resolve(x) for k, x in v.items()}
    return v


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_availability_case(case):
    data = {"events": resolve(case["events"]), "plan_blocks": resolve(case["blocks"]), "birthdays": [], "holidays": []}
    av = day_availability(date.fromisoformat(case["day"]), data, {"timezone": "Asia/Baku", "waking": case["waking"]})
    assert av.free_minutes == case["expected_free"]
