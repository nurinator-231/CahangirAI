"""Intent recognition: a table of small rules, each with a weight and the words that trigger it.

The highest total score wins; ties and weak scores are reported as uncertain so the pipeline asks
instead of guessing. Rules are data (easy to extend and to test one by one), not nested conditions.
A date in the text alone never makes an event: "events" need an event word, "tasks" need an
obligation or task word.
"""
import re
from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Tuple


class Intent(str, Enum):
    CREATE_TASK = "create_task"
    CREATE_EVENT = "create_event"
    CREATE_REMINDER = "create_reminder"
    CREATE_BIRTHDAY = "create_birthday"
    CREATE_HOLIDAY = "create_holiday"
    CREATE_SCHEDULE = "create_schedule"      # recurring lesson / activity
    ADD_NOTE = "add_note"
    QUERY_FREE_TIME = "query_free_time"
    QUERY_PLAN = "query_plan"
    REPLAN = "replan"
    POSTPONE = "postpone"                    # move unfinished work ("sabaha keçir")
    MOVE_EVENT = "move_event"                # "15-dəki görüşü 16-ya keçir"
    COMPLETE_TASK = "complete_task"
    DELETE = "delete"
    SEARCH = "search"
    IMPORT_SOURCE = "import_source"
    CANCEL = "cancel"                        # only meaningful inside a pending command session
    CONFIRM = "confirm"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Rule:
    intent: Intent
    pattern: str
    weight: float


EVENT_WORDS = r"gorus|gorush|toplanti|iclas|randevu|qebul|konfrans|tedbir|seminar|webinar|muhazire|imtahan|mesgele|zeng|meeting|appointment|interview|conference|call\b|exam|lecture|dinner|nahar|sam yemeyi|konsert|oyun|mac\b"
LESSON_WORDS = r"ders|mesgele|muhazire|leksiya|seminar|laboratoriya|lab\b|lesson|class|lecture"
# Names of public holidays (folded): "Novruz 20 mart" is a holiday even without the word "bayram". Weaker than "bayram"
# itself, so "Novruz konserti saat 19:00" stays an event and "Yeni il üçün hədiyyə almaq lazımdır" stays a task.
HOLIDAY_NAMES = (r"\bnovruz|\byeni il\b|\byeni ili\b|\bqurban\b|\bramazan\b|\bmusteqillik gunu|\bqelebe gunu|\bzefer gunu|\bkonstitusiya gunu"
                 r"|\brespublika gunu|\bmilli dircelis|\bsilahli quvveler gunu|\bdovlet bayragi gunu|\bhemreylik gunu|\bqadinlar gunu"
                 r"|\bmilli qurtulus|\bsehidler gunu|\bmilad\b|\bchristmas|\bnew year")
HOLIDAY_WORDS = r"\bbayram|\btetil\b|\btetildir|\bqeyri-?is gunu|\bholiday|\bistirahet gunu"

RULES: List[Rule] = [
    Rule(Intent.CREATE_BIRTHDAY, r"\bad gun|\bdogum gun|\bbirthday", 5),
    Rule(Intent.CREATE_HOLIDAY, HOLIDAY_WORDS, 4),
    Rule(Intent.CREATE_HOLIDAY, HOLIDAY_NAMES, 3),
    Rule(Intent.CREATE_REMINDER, r"xatirlat|yada sal|yadima sal|yadimdan cixmasin|remind", 4),
    Rule(Intent.QUERY_FREE_TIME, r"bos vaxt|azad vaxt|free time|bosam(?:\s?mi)?\b|bos oldugum|ne qeder vaxtim", 5),
    Rule(Intent.QUERY_PLAN, r"\bplan(?:im|imi|imda|imiz|i)?\b.*\b(goster|nedir|ne var|var\b|de\b|soyle)|(?:planimda|cedvelimde) ne var|\bne var\b|what'?s (?:on|my)|show (?:my )?plan|\bgundem", 3),
    Rule(Intent.REPLAN, r"plan(?:imi|i)? yenile|yeniden planla|uygunlasdir|replan|update (?:my )?plan|plani deyis", 5),
    Rule(Intent.POSTPONE, r"(?:sabaha|sonraya|gelen heftey?e|basqa gune)\s+(?:kecir|saxla|qoy|at)|ede bilmedim|edemedim|catdira bilmedim|postpone|move .* to tomorrow", 5),
    Rule(Intent.MOVE_EVENT, r"(\d{1,2})(?::\d{2})?-?(?:deki|daki|da|de).*\b(\d{1,2})(?::\d{2})?-?(?:ya|ye|a|e)\s+(?:kecir|saxla|deyis)|reschedule|kocur", 6),
    Rule(Intent.COMPLETE_TASK, r"tamamladim|bitirdim|etdim\b|hazirdir|tamamlanmis kimi|tamamlandi|done with|finished|completed|qeyd et ki", 4),
    Rule(Intent.DELETE, r"\bsil\b|\bsilin\b|\bpozun\b|\bpoz\b|delete|remove", 5),
    Rule(Intent.SEARCH, r"\btap\b|axtar|harada|search|find\b", 3),
    Rule(Intent.ADD_NOTE, r"\bqeyd et\b|yadda saxla|not et|\bnote\b|qeyd:", 2),
    Rule(Intent.IMPORT_SOURCE, r"import et|yukle|cedveli yukle|sekli oxu|gmail(?:i)? (?:yoxla|oxu)|teqvimi (?:yoxla|qos)", 3),
    Rule(Intent.CREATE_EVENT, EVENT_WORDS, 2.5),
    Rule(Intent.CREATE_SCHEDULE, LESSON_WORDS, 1),
    Rule(Intent.CREATE_TASK, r"m[ea]l[ie]y[ea]m\b|m[ea]l[ie]y[ie]k\b|m[ea]l[ie]dir\b", 2.5),
    Rule(Intent.CREATE_TASK, r"m[ea]liy[ea]m|m[ea]liyik|lazimdir|lazim\b|gerek\b|tapsiriq|ev isi|layihe|referat|hazirlas|bitir|yaz(?:maliyam|mag)|oxu(?:maliyam|mag)|need to|have to|must|todo|task", 2),
]

CANCEL_WORDS = r"^(?:legv(?: et)?|imtina|vazkec|boşver|bosver|lazim deyil|yox,? lazim deyil|dayan|cancel|never ?mind|stop)\b"
CONFIRM_WORDS = r"^(?:beli|he|hə|ok|oldu|tesdiq|tesdiqle|razi|yes|confirm|olsun|elave et)\b"


def classify(folded: str, has_time: bool, has_date: bool, has_recurrence: bool, has_duration: bool) -> Tuple[Intent, float, Dict[str, float]]:
    """Returns (intent, margin, scores). margin < 1 means the top two intents are close."""
    text = folded.strip()
    if re.search(CANCEL_WORDS, text):
        return Intent.CANCEL, 9, {"cancel": 9}
    if re.fullmatch(CONFIRM_WORDS + r"[.! ]*", text):
        return Intent.CONFIRM, 9, {"confirm": 9}
    scores: Dict[str, float] = {}
    for r in RULES:
        if re.search(r.pattern, text):
            scores[r.intent.value] = scores.get(r.intent.value, 0) + r.weight
    # Structural evidence.
    if has_recurrence and (re.search(LESSON_WORDS, text) or re.search(EVENT_WORDS, text)):
        scores[Intent.CREATE_SCHEDULE.value] = scores.get(Intent.CREATE_SCHEDULE.value, 0) + 4
    if scores.get(Intent.CREATE_EVENT.value) and has_time:
        scores[Intent.CREATE_EVENT.value] += 1.5
    if re.search(LESSON_WORDS, text) and has_time and not has_recurrence:
        scores[Intent.CREATE_EVENT.value] = scores.get(Intent.CREATE_EVENT.value, 0) + 1.5
    if scores.get(Intent.CREATE_TASK.value) and (has_duration or "qeder" in text or "until" in text):
        scores[Intent.CREATE_TASK.value] += 1.5
    if scores.get(Intent.CREATE_REMINDER.value):
        # "remind me to study" is a reminder even though "study" looks like a task/lesson.
        scores[Intent.CREATE_REMINDER.value] += 2
    if scores.get(Intent.QUERY_FREE_TIME.value) or scores.get(Intent.QUERY_PLAN.value):
        for k in (Intent.CREATE_EVENT.value, Intent.CREATE_TASK.value, Intent.CREATE_SCHEDULE.value):
            scores.pop(k, None)
    if scores.get(Intent.POSTPONE.value) or scores.get(Intent.MOVE_EVENT.value) or scores.get(Intent.COMPLETE_TASK.value) or scores.get(Intent.DELETE.value):
        for k in (Intent.CREATE_EVENT.value, Intent.CREATE_TASK.value, Intent.CREATE_SCHEDULE.value, Intent.QUERY_PLAN.value):
            scores.pop(k, None)
    if scores.get(Intent.CREATE_TASK.value) and scores.get(Intent.CREATE_HOLIDAY.value) and not re.search(HOLIDAY_WORDS, text):
        # Work around a holiday ("Yeni il üçün hədiyyə almaq lazımdır") is a task; only the holiday itself is a holiday.
        scores.pop(Intent.CREATE_HOLIDAY.value, None)
    if scores.get(Intent.REPLAN.value):
        scores.pop(Intent.QUERY_PLAN.value, None)
    if not scores:
        return Intent.UNKNOWN, 0, {}
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    top, top_score = ranked[0]
    margin = top_score - (ranked[1][1] if len(ranked) > 1 else 0)
    return Intent(top), margin, scores
