"""shared/planner/fixtures/smart.json also runs on planner.js (smart.test.js): subject keys, learned
ratios and free-time suggestions are the same on the phone and on the server."""
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.intelligence.smart.activities import activity_kind
from app.intelligence.smart.learning import learned_ratio
from app.intelligence.smart.slots import suggest_free_time
from app.intelligence.smart.subjects import subject_key

TZ = ZoneInfo("Asia/Baku")
F = json.loads((Path(__file__).resolve().parents[2] / "shared/planner/fixtures/smart.json").read_text("utf-8"))


def resolve(v):
    if isinstance(v, list):
        return [resolve(x) for x in v]
    if isinstance(v, dict):
        if "$local" in v:
            y, mo, d, h, mi = map(int, re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$", v["$local"]).groups())
            return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp() * 1000)
        return {k: resolve(x) for k, x in v.items()}
    return v


@pytest.mark.parametrize("case", F["subjects"], ids=[c["title"] for c in F["subjects"]])
def test_subject_key(case):
    assert subject_key(case["title"]) == case["expected"]


@pytest.mark.parametrize("case", F["ratio_cases"])
def test_learned_ratio(case):
    assert learned_ratio(F["ratio_history"], case["category"], case["subject"]) == case["expected"]


@pytest.mark.parametrize("case", F["slot_cases"], ids=[c["name"] for c in F["slot_cases"]])
def test_suggest_free_time(case):
    got = [{k: x[k] for k in ("start", "end", "minutes", "kind", "goal_id", "title")}
           for x in suggest_free_time(resolve(case["free"]), resolve(case["goals"]), resolve(case["now"]))]
    assert got == resolve(case["expected"])


@pytest.mark.parametrize("case", F["activities"], ids=[c["title"] for c in F["activities"]])
def test_activity_kind(case):
    got = activity_kind(case["title"])
    assert (got["kind"] if got else None) == case["kind"]
