"""Commitment extraction from email (Azerbaijani + English), deterministic.

Two sources of evidence, in order of reliability:
1. Calendar attachments (text/calendar, .ics): METHOD REQUEST/PUBLISH -> event,
   CANCEL -> cancellation, with UID (= Google Calendar iCalUID), exact times and time
   zones. Confidence 0.95.
2. The message text: dates, times and keywords. A date alone is never a commitment;
   classification needs a commitment/deadline/cancellation/update cue in the same
   sentence as the date. Confidence 0.35-0.75 depending on the evidence.

Classification: commitment | possible_commitment | deadline | update | cancellation |
informational | irrelevant. Nothing here writes data: results become proposals that
the user confirms (Gmail-derived events are never created automatically).
"""
import html
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

MONTHS = {
    "january": 1, "jan": 1, "yanvar": 1, "february": 2, "feb": 2, "fevral": 2, "march": 3, "mar": 3, "mart": 3,
    "april": 4, "apr": 4, "aprel": 4, "may": 5, "iyun": 6, "june": 6, "jun": 6, "july": 7, "jul": 7, "iyul": 7,
    "august": 8, "aug": 8, "avqust": 8, "september": 9, "sep": 9, "sept": 9, "sentyabr": 9, "october": 10, "oct": 10,
    "oktyabr": 10, "november": 11, "nov": 11, "noyabr": 11, "december": 12, "dec": 12, "dekabr": 12,
}
MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))
WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
            "bazar ertəsi": 0, "çərşənbə axşamı": 1, "çərşənbə": 2, "cümə axşamı": 3, "cümə": 4, "şənbə": 5, "bazar": 6}

CUE_COMMIT = re.compile(r"\b(appointment|meeting|interview|reservation|booking|booked|reserved|consultation|class|lecture|lesson|exam|webinar|"
                        r"seminar|session|visit|check-?in|flight|departure|event|invitation|invited|scheduled|confirm(?:ed|ation))\b|"
                        r"görüş|qəbul|rezervasiya|bron|müsahibə|iclas|toplantı|imtahan|dərs|mühazirə|seminar|vebinar|konsultasiya|"
                        r"dəvət|uçuş|təsdiq", re.I)
CUE_DEADLINE = re.compile(r"\b(deadline|due|submit|submission|no later than|by the end of|expires?|expiry|pay by|payment due)\b|"
                          r"son tarix|son müddət|son gün|təhvil|təqdim edilməlidir|ödəniş(?:in)? son|qədər göndər|-dək", re.I)
CUE_CANCEL = re.compile(r"\b(cancel(?:l)?ed|cancellation|called off|will not take place|won't take place)\b|ləğv (?:edil|olun)|baş tutmayacaq|keçirilməyəcək", re.I)
CUE_UPDATE = re.compile(r"\b(rescheduled|moved to|postponed|new time|changed to|updated|time change|has been changed)\b|"
                        r"təxirə salın|köçürül|dəyişdiril|yeni vaxt|yeni tarix|vaxtı dəyiş", re.I)
CUE_INFO = re.compile(r"\b(newsletter|unsubscribe|digest|promotion|sale|discount|offer|webinar recording|weekly update|tips)\b|"
                      r"abunə(?:likdən)? çıx|endirim|kampaniya|xəbər bülleteni|aksiya", re.I)


@dataclass
class Candidate:
    classification: str
    title: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    all_day: bool = False
    deadline_ms: Optional[int] = None
    location: str = ""
    uid: str = ""
    sequence: int = 0
    confidence: float = 0.0
    evidence: List[str] = field(default_factory=list)
    excerpt: str = ""
    uncertain: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


# ---------------------------------------------------------------- ICS
def _unfold(ics: str) -> List[str]:
    out: List[str] = []
    for line in ics.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        elif line:
            out.append(line)
    return out


def _ics_unescape(v: str) -> str:
    return v.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def _ics_dt(value: str, params: Dict[str, str], default_tz) -> Tuple[Optional[int], bool]:
    v = value.strip()
    try:
        if params.get("VALUE") == "DATE" or len(v) == 8:
            d = datetime.strptime(v[:8], "%Y%m%d").replace(tzinfo=default_tz)
            return int(d.timestamp() * 1000), True
        if v.endswith("Z"):
            return int(datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp() * 1000), False
        tz = default_tz
        if params.get("TZID"):
            try:
                tz = ZoneInfo(params["TZID"].strip('"'))
            except Exception:
                tz = default_tz
        return int(datetime.strptime(v, "%Y%m%dT%H%M%S").replace(tzinfo=tz).timestamp() * 1000), False
    except ValueError:
        return None, False


def parse_ics(ics: str, default_tz=timezone.utc) -> List[Candidate]:
    lines = _unfold(ics)
    method = ""
    out: List[Candidate] = []
    cur: Optional[Dict[str, Any]] = None
    for line in lines:
        head, _, val = line.partition(":")
        name, *ps = head.split(";")
        name = name.upper()
        params = {}
        for p in ps:
            if "=" in p:
                k, v = p.split("=", 1)
                params[k.upper()] = v
        if name == "METHOD":
            method = val.strip().upper()
        elif name == "BEGIN" and val.strip().upper() == "VEVENT":
            cur = {}
        elif name == "END" and val.strip().upper() == "VEVENT" and cur is not None:
            status = cur.get("STATUS", "").upper()
            cancelled = method == "CANCEL" or status == "CANCELLED"
            c = Candidate(
                classification="cancellation" if cancelled else "commitment",
                title=_ics_unescape(cur.get("SUMMARY", "")).strip()[:300] or "(untitled)",
                start_ms=cur.get("DTSTART"), end_ms=cur.get("DTEND"), all_day=cur.get("ALLDAY", False),
                location=_ics_unescape(cur.get("LOCATION", "")).strip()[:300], uid=cur.get("UID", "").strip()[:500],
                sequence=int(cur.get("SEQUENCE", "0") or 0) if str(cur.get("SEQUENCE", "0")).isdigit() else 0,
                confidence=0.95, evidence=["calendar attachment (ICS)", "METHOD=" + (method or "none")],
            )
            if c.start_ms is None:
                c.confidence = 0.5
                c.uncertain.append("no_start")
            if method == "REQUEST" and c.sequence > 0 and not cancelled:
                c.classification = "update"
            out.append(c)
            cur = None
        elif cur is not None:
            if name in ("DTSTART", "DTEND"):
                ms, allday = _ics_dt(val, params, default_tz)
                cur[name] = ms
                if name == "DTSTART":
                    cur["ALLDAY"] = allday
            elif name in ("SUMMARY", "LOCATION", "UID", "STATUS", "SEQUENCE"):
                cur[name] = val
    return out


# ---------------------------------------------------------------- text
def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return html.unescape(s)


def strip_quoted(text: str) -> str:
    """Drops quoted replies and signatures: dates in old quoted mail are not new facts."""
    lines, out = text.splitlines(), []
    for ln in lines:
        l = ln.strip()
        if l.startswith(">"):
            continue
        if re.match(r"^(on .+ wrote:|-----original message-----|from: .+@.+|.+ yazdı:)$", l, re.I):
            break
        if l in ("--", "-- "):
            break
        out.append(ln)
    return "\n".join(out)


def _lower(s: str) -> str:
    # "I" -> "i" (not dotless ı) so English text matches; Azerbaijani "İ" -> "i".
    return s.replace("İ", "i").replace("I", "i").lower()


def _sentences(text: str) -> List[str]:
    t = re.sub(r"[ \t]+", " ", text)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-ZƏÖÜŞÇĞİ])|\n+", t)
    return [p.strip() for p in parts if p.strip()]


DATE_PATTERNS = [
    ("iso", re.compile(r"\b(2\d{3})-(\d{1,2})-(\d{1,2})\b")),
    ("dmy", re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](2\d{3}|\d{2})\b")),
    ("d_month_y", re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + MONTH_RE + r")[a-zəıöüşçğ]*\.?,?\s*(2\d{3})?\b", re.I)),
    ("month_d_y", re.compile(r"\b(" + MONTH_RE + r")[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(2\d{3})?\b", re.I)),
]
TIME_RANGE = re.compile(r"\b(?:saat\s*)?(\d{1,2})[:.](\d{2})\s*(?:-|–|—|to|ilə|dək)\s*(\d{1,2})[:.](\d{2})\b", re.I)
TIME_AMPM = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])", re.I)
TIME_HM = re.compile(r"(?:\bsaat\s*|\bat\s+|\b)(\d{1,2}):(\d{2})\b", re.I)
TIME_SAAT = re.compile(r"\bsaat\s+(\d{1,2})(?![\d:.])", re.I)
RELATIVE = re.compile(r"\b(today|tomorrow|tonight)\b|\bbu gün\w*|\bsabah\w*|\bbu axşam\b", re.I)


def find_dates(s: str, ref: date) -> List[Tuple[date, str, bool]]:
    """(date, matched text, ambiguous). Day-first is assumed for numeric dates (as in
    Azerbaijan); a numeric date that is valid both ways is flagged ambiguous."""
    out = []
    low = _lower(s)
    for kind, rx in DATE_PATTERNS:
        for m in rx.finditer(low):
            try:
                amb = False
                if kind == "iso":
                    d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                elif kind == "dmy":
                    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    y = y + 2000 if y < 100 else y
                    d = date(y, b, a)
                    amb = a <= 12 and b <= 12 and a != b
                elif kind == "d_month_y":
                    mon = MONTHS.get(m.group(2).lower().rstrip("."), None) or next(v for k, v in MONTHS.items() if m.group(2).lower().startswith(k))
                    y = int(m.group(3)) if m.group(3) else ref.year
                    d = date(y, mon, int(m.group(1)))
                    if not m.group(3) and d < ref - timedelta(days=60):
                        d = date(y + 1, mon, int(m.group(1)))
                else:
                    mon = next(v for k, v in MONTHS.items() if m.group(1).lower().startswith(k))
                    y = int(m.group(3)) if m.group(3) else ref.year
                    d = date(y, mon, int(m.group(2)))
                    if not m.group(3) and d < ref - timedelta(days=60):
                        d = date(y + 1, mon, int(m.group(2)))
                out.append((d, m.group(0), amb))
            except (ValueError, StopIteration):
                continue
    if not out:
        m = RELATIVE.search(low)
        if m:
            w = m.group(0)
            d = ref + timedelta(days=1) if (w == "tomorrow" or w.startswith("sabah")) else ref
            out.append((d, w, True))  # relative to the email's date: treated as uncertain
    return out


def find_time(s: str) -> Optional[Tuple[int, int, Optional[Tuple[int, int]], str]]:
    low = _lower(s)
    m = TIME_RANGE.search(low)
    if m:
        h1, m1, h2, m2 = map(int, m.groups())
        if h1 < 24 and m1 < 60 and h2 < 24 and m2 < 60:
            return h1, m1, (h2, m2), m.group(0)
    m = TIME_AMPM.search(low)
    if m:
        h = int(m.group(1)) % 12 + (12 if m.group(3).startswith("p") else 0)
        mi = int(m.group(2) or 0)
        if h < 24 and mi < 60:
            return h, mi, None, m.group(0)
    for m in TIME_HM.finditer(low):
        h, mi = int(m.group(1)), int(m.group(2))
        # "03.12.2026" is a date, not 03:12 — TIME_HM only accepts ':'.
        if h < 24 and mi < 60:
            return h, mi, None, m.group(0)
    m = TIME_SAAT.search(low)
    if m and int(m.group(1)) < 24:
        return int(m.group(1)), 0, None, m.group(0)
    return None


def _title_from(subject: str, sentence: str) -> str:
    subj = re.sub(r"^\s*((re|fw|fwd|ynt|cvb)\s*:\s*)+", "", subject or "", flags=re.I).strip()
    subj = re.sub(r"^(invitation|updated invitation|reminder|meeting|event|appointment|dəvət|yenilənmiş dəvət|xatırlatma|görüş|tədbir)\s*:\s*", "", subj, flags=re.I)
    subj = re.sub(r"\s*@\s.*$", "", subj)  # Google's "Title @ Wed Dec 2..." suffix
    return (subj or sentence)[:200].strip()


def _location(s: str) -> str:
    m = re.search(r"\b(?:location|where|venue|address|ünvan|yer|məkan)\s*[:\-]\s*([^\n]{3,120})", s, re.I)
    return m.group(1).strip() if m else ""


def extract(subject: str, body_text: str, ics_parts: List[str], ref_ms: int, tz_name: str = "UTC",
            headers: Optional[Dict[str, str]] = None, labels: Optional[List[str]] = None) -> Dict[str, Any]:
    """-> {classification, candidates:[Candidate], reasons:[str]}"""
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    labels = labels or []
    try:
        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:
        tz = timezone.utc
    reasons: List[str] = []
    cands: List[Candidate] = []
    for ics in ics_parts:
        cands += parse_ics(ics, tz)
    if cands:
        reasons.append("calendar attachment")
        cls = "cancellation" if any(c.classification == "cancellation" for c in cands) else ("update" if any(c.classification == "update" for c in cands) else "commitment")
        return {"classification": cls, "candidates": cands, "reasons": reasons}

    bulk = bool(headers.get("list-unsubscribe")) or headers.get("precedence", "").lower() in ("bulk", "list") or \
        any(l in labels for l in ("CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"))
    text = strip_quoted(body_text or "")[:20000]
    ref = datetime.fromtimestamp(ref_ms / 1000, tz).date()
    full = (subject or "") + "\n" + text
    sentences = _sentences(full)[:400]
    for s in sentences:
        dates = find_dates(s, ref)
        if not dates:
            continue
        cancel, update = bool(CUE_CANCEL.search(s) or CUE_CANCEL.search(subject or "")), bool(CUE_UPDATE.search(s))
        commit, dl = bool(CUE_COMMIT.search(s) or CUE_COMMIT.search(subject or "")), bool(CUE_DEADLINE.search(s))
        if not (cancel or update or commit or dl):
            continue  # a date without any commitment cue is just information
        d, dtext, amb = dates[-1] if update and len(dates) > 1 else dates[0]
        tm = find_time(s)
        c = Candidate(classification="", title=_title_from(subject, s), excerpt=s[:500], location=_location(text))
        c.evidence.append("date '" + dtext + "'")
        if amb:
            c.uncertain.append("ambiguous_or_relative_date")
        if dl and not commit:
            c.classification = "deadline"
            h, mi = (tm[0], tm[1]) if tm else (23, 59)
            c.deadline_ms = int(datetime(d.year, d.month, d.day, h, mi, tzinfo=tz).timestamp() * 1000)
            c.confidence = 0.6 if tm or not amb else 0.4
            c.evidence.append("deadline wording")
        else:
            c.classification = "cancellation" if cancel else "update" if update else "commitment"
            if tm:
                c.start_ms = int(datetime(d.year, d.month, d.day, tm[0], tm[1], tzinfo=tz).timestamp() * 1000)
                if tm[2]:
                    e = datetime(d.year, d.month, d.day, tm[2][0], tm[2][1], tzinfo=tz)
                    if e.timestamp() * 1000 <= c.start_ms:
                        e += timedelta(days=1)
                    c.end_ms = int(e.timestamp() * 1000)
                c.evidence.append("time '" + tm[3] + "'")
                c.confidence = 0.75
            else:
                c.start_ms = int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * 1000)
                c.all_day = True
                c.uncertain.append("no_time")
                c.confidence = 0.5 if c.classification != "commitment" else 0.45
                if c.classification == "commitment":
                    c.classification = "possible_commitment"
            c.evidence.append({"cancellation": "cancellation wording", "update": "change wording"}.get(c.classification, "commitment wording"))
        if amb:
            c.confidence = round(c.confidence - 0.15, 2)
        if bulk:
            c.confidence = round(c.confidence - 0.25, 2)
            c.uncertain.append("bulk_mail")
        if c.start_ms is not None and c.start_ms < ref_ms - 86_400_000 and c.classification not in ("cancellation",):
            c.uncertain.append("in_the_past")
            c.confidence = round(c.confidence - 0.3, 2)
        cands.append(c)
        if len(cands) >= 5:
            break
    # One candidate per (classification, time): later sentences repeating it add nothing.
    uniq, seen = [], set()
    for c in cands:
        k = (c.classification, c.start_ms, c.deadline_ms)
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    cands = [c for c in uniq if c.confidence >= 0.3]
    if not cands:
        cls = "informational" if (bulk or CUE_INFO.search(full)) else "irrelevant"
        return {"classification": cls, "candidates": [], "reasons": ["no commitment with a date found"]}
    order = ["cancellation", "update", "commitment", "deadline", "possible_commitment"]
    cls = min((c.classification for c in cands), key=order.index)
    if bulk and cls in ("possible_commitment",):
        cls = "informational"
    return {"classification": cls, "candidates": cands, "reasons": reasons or ["text heuristics"]}
