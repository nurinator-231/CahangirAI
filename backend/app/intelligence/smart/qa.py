"""Natural questions and day statements, answered from the user's own data with rules (no model).

Handled, in this order (Azerbaijani and English, on folded text):
  day changes   "bu gün işdə 19-a qədər qalacam", "15-də tez çıxacam", "sabah universitetə getmirəm"
  running late  "9-da başlayan iş hələ bitməmiş olacaq", "Fizika 20 dəqiqə uzanacaq"
  starts in     "15 dəqiqə sonra iclas başlayacaq"  -> a temporary reminder
  free at       "saat 10-da boşam?", "am I free at 10"
  now / next    "indi nə var", "növbəti dərs nədir", "what's next"
  suggest       "nə edim?", "boş vaxtımda nə edim"
  goals         "məqsədlərim necə gedir", "bu həftə nə qədər oxumuşam"
  learned       "Fizika adətən nə qədər çəkir"
  when          "Fizika imtahanı nə vaxtdır", "when is the physics exam"
  away now      "indi bərbərə gedirəm", "çölə 1 saatlıq gəzməyə çıxıram", "qayıtdım"  -> busy now, day re-planned
answer() returns None when the text is none of these, so the normal command pipeline handles it.
"""
import re
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from app.intelligence.common.normalization import fold
from app.intelligence.interpret import parse_parts
from app.intelligence.planning.availability import Interval, birthday_on, day_availability, expand_event
from app.intelligence.smart import goals as goals_mod
from app.intelligence.smart import items, learning, profile, slots
from app.intelligence.smart.subjects import GENERIC, subject_key

MIN = 60_000
DAY = 86_400_000

RE_SKIP = re.compile(r"(universitet\w*|ders\w*|is\w*)\s+(getmirem|getmeyecem|gelmirem|gelmeyecem|yoxdur|olmayacaq)|no (university|class(es)?|work) today|\bday off\b|istirahet gunu")
RE_STAY = re.compile(r"gec qal\w*|gec cix\w*|uzun qal\w*|stay\w* late|work\w* late|\bisde\b.*qeder|qeder\s+isde\w*|qeder isleyece\w*")
RE_LEAVE = re.compile(r"(tez|erken|erkən)\s+(cix\w*|ged\w*|qalx\w*)|leav\w* early|ise sonra gelecem")
RE_LATE = re.compile(r"bitmemis olacaq|bitmeyecek|bitmir|hele bitme\w*|gecik\w*|uzan(ir|acaq|ib)|not (be )?(done|finished)|won'?t (be )?(done|finish\w*)|running late|run\w* over|overrun")
RE_STARTS_IN = re.compile(r"(sonra|icinde|in)\b.*(baslay\w*|basla\w*|olacaq|gelecek|start\w*)|(baslay\w*|start\w*)\s+in\b|starts? in")
# "boşam?", "boşammı?", "boşdurmu", "boşuq mu" (folded): the spoken question often ends in the question particle.
RE_FREE = re.compile(r"\bbos(?:am|dur|uq|san|uk)?(?:\s?m[iu])?\b|\bbos ola\w*|\bfree\b|musait\w*|vaxtim var|\bavailab\w*")
RE_AMOUNT = re.compile(r"ne qeder|nece saat|nece deqiqe|how much|how many")
RE_NOW = re.compile(r"^(indi|hazirda|bu an)\b|\bnow\b|hal-hazirda")
RE_NEXT = re.compile(r"\b(novbeti|sonraki|bundan sonra|next)\b")
RE_QUESTION = re.compile(r"\?|\b(ne|nedir|nedi|hansi|kim|what|which|when|haradadir|var\b|varmi)\b")
RE_SUGGEST = re.compile(r"ne edim|ne etmeliyem|ne ede bilerem|ne ile mesgul|teklif\w*|tovsiye\w*|what should i do|\bsuggest\w*|bos vaxtim(da|i)")
RE_GOALS = re.compile(r"meqsed\w*|hedef\w*|\bgoals?\b|bu hefte ne qeder (oxu|isle|calis)")
RE_LEARNED = re.compile(r"(adeten|usually|normalda)?.*(ne qeder|nece saat|nece deqiqe|how long).*(cekir|aparir|chekir|take\w*|suru\w*)")
RE_GO = re.compile(r"\b(?:ged(?:ir|ece|eceg)\w*|cix(?:ir|aca|acag|iram|ram)\w*|yollan\w*|going\b|heading\b|i'?m off\b|stepping out|going out)")
RE_AWAY_NOW = re.compile(r"^(?:men\s+)?(?:indi|hazirda|bu an|birazdan|now)\b|\b(?:saatliq|deqiqelik|saat\w*\s+lik|for (?:an? |\d+ )?(?:hour|min))")
RE_BACK = re.compile(r"^(?:men\s+)?(?:qayitdim|geri qayitdim|geldim|evdeyem|qayitmisam|i'?m back|back home)\b")
# Where the user is going -> (title, usual minutes). The first match wins; anything else is 60 minutes.
AWAY_PLACES = (
    (r"berber|serti?ras|salon\w*|haircut|barber", "Bərbər", 45),
    (r"gezinti|gezme\w*|gezmeye|gezirem|walk", "Gəzinti", 60),
    (r"idman|zal\b|zala|mesq|gym|workout|qacis|qacmaga", "İdman", 90),
    (r"market|magaza|bazarliq|alis-?veris|shop\w*|grocer", "Alış-veriş", 30),
    (r"nahar|sam yemey|yemey|yemek|lunch|dinner", "Yemək", 45),
    (r"hekim|xestexana|poliklinika|doctor|dentist|stomatoloq", "Həkim", 90),
)
AWAY_SOURCE = "smart_away"
RE_WHEN = re.compile(r"\bne vaxt\w*|\bne zaman\w*|\bnecede\b|\bnece de\b|\bhacan\b|\bwhen\b|what time")
QUESTION_WORDS = {"ne", "vaxt", "vaxtdir", "vaxtdi", "zaman", "zamandir", "necede", "nece", "hacan", "when", "what", "time", "is", "the",
                  "my", "menim", "mene", "olacaq", "olur", "var", "baslayir", "baslayacaq", "bitir", "dir", "dur", "saat", "bu", "gun",
                  "sabah", "novbeti", "next", "ki", "mi", "mu", "deyil", "does", "do", "start", "starts", "it"}
KIND_WORDS = (("lesson", r"\bders\w*|\blesson|\bclass|muhazire|seminar"), ("exam", r"imtahan\w*|\bexam"),
              ("event", r"gorus\w*|iclas\w*|meeting|toplanti"), ("work", r"\bis\b|\bwork\b"))


def cap(s: str) -> str:
    """Capitalise the first letter the Azerbaijani way (i -> İ)."""
    if not s:
        return s
    return ("İ" if s[0] == "i" else s[0].upper()) + s[1:]


def mins(m: int) -> str:
    h, r = divmod(int(m or 0), 60)
    return (f"{h} saat" if h else "") + (" " if h and r else "") + (f"{r} dəq" if r else "") or "0 dəq"


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class SmartQA:
    def __init__(self, conn, device_id: str, tz: ZoneInfo, now: datetime):
        self.conn, self.device_id, self.tz = conn, device_id, tz
        self.now = now.astimezone(tz)
        self.now_ms = _ms(self.now)
        self.today = self.now.date()

    # ---- helpers -------------------------------------------------------------------------------
    def hm(self, ms: int) -> str:
        return f"{datetime.fromtimestamp(ms / 1000, self.tz):%H:%M}"

    def day_label(self, ms: int) -> str:
        from app.intelligence.command import WEEKDAYS_AZ, _fmt_date
        d = datetime.fromtimestamp(ms / 1000, self.tz).date()
        label = _fmt_date(d, self.today)
        if (d - self.today).days > 1 and (d - self.today).days < 7:
            label = f"{WEEKDAYS_AZ[d.isoweekday()]} ({label})"
        return label

    def settings(self) -> dict:
        from app.intelligence.command import load_settings
        return load_settings(self.conn)

    def data(self, day: date) -> Dict[str, list]:
        lo = _ms(datetime.combine(day, time(0, 0), self.tz)) - DAY
        hi = lo + 3 * DAY
        q = self.conn.execute
        return {
            "events": [dict(r) for r in q("SELECT * FROM events WHERE deleted = 0 AND (recurrence IS NOT NULL OR (start_at < ? AND COALESCE(end_at, start_at + 3600000) > ?) OR all_day = 1);", (hi, lo))],
            "plan_blocks": [dict(r) for r in q("SELECT * FROM plan_blocks WHERE deleted = 0 AND start_at < ? AND end_at > ?;", (hi, lo))],
            "birthdays": [dict(r) for r in q("SELECT * FROM birthdays WHERE deleted = 0;")],
            "holidays": [dict(r) for r in q("SELECT * FROM holidays WHERE deleted = 0;")],
        }

    def availability(self, day: date):
        return day_availability(day, self.data(day), self.settings())

    def items_of(self, av) -> List[Interval]:
        """Busy time and planned work of a day, with task titles on work blocks."""
        out = list(av.busy)
        for w in av.work:
            r = self.conn.execute("SELECT t.title FROM plan_blocks b LEFT JOIN tasks t ON t.id = b.task_id WHERE b.id = ?;", (w.ref,)).fetchone()
            out.append(Interval(w.start, w.end, "work", (r["title"] if r and r["title"] else "İş"), w.ref))
        return sorted(out, key=lambda i: i.start)

    @staticmethod
    def reply(message: str, intent: str, **kw) -> dict:
        out = {"status": "answered", "message": message, "intent": intent, "smart": True}
        out.update({k: v for k, v in kw.items() if v is not None})
        return out

    def _day_from(self, f: str, p) -> date:
        if p.dates and p.dates[0].value:
            return p.dates[0].value
        return self.today + timedelta(days=1) if re.search(r"\bsabah\b|tomorrow", f) else self.today

    # ---- entry point ---------------------------------------------------------------------------
    def answer(self, text: str) -> Optional[dict]:
        f = fold(text).strip()
        p = parse_parts(text, self.today)
        t = p.times[0].minutes if p.times and p.times[0].minutes is not None else None
        for check in (self._away_now, self._day_change, self._late, self._starts_in, self._free_at, self._now_next, self._suggest,
                      self._goals, self._learned, self._when):
            res = check(f, p, t, text)
            if res is not None:
                return res
        return None

    # ---- away now: "indi bərbərə gedirəm" ------------------------------------------------------
    def _away_now(self, f, p, t, text):
        """The user is leaving now: block that time (a one-off busy event every device sees) and re-plan.

        Only for now: a stated clock time or another day is an ordinary appointment for the pipeline.
        """
        if RE_BACK.search(f) and not RE_QUESTION.search(f.replace("var", "")):
            r = self.conn.execute("SELECT * FROM events WHERE deleted = 0 AND source = ? AND start_at <= ? AND end_at > ? ORDER BY start_at DESC, updated_at DESC LIMIT 1;",
                                  (AWAY_SOURCE, self.now_ms, self.now_ms)).fetchone()
            if not r:
                return None
            from app.sync_engine import server_write
            row = dict(r)
            row["end_at"] = max(row["start_at"] + 5 * MIN, self.now_ms)
            server_write(self.conn, "events", row, self.device_id)
            return self.reply(f"Xoş gəldin. {r['title']} {self.hm(row['end_at'])}-da bitdi; qalan vaxtı yenidən planlayıram.", "back_now",
                              data={"event_id": r["id"]}, client_action={"type": "replan", "change": None})
        if not RE_GO.search(f) or not RE_AWAY_NOW.search(f) or p.times or "?" in text:
            return None
        if p.dates and any(d.value and d.value != self.today for d in p.dates):
            return None
        title, minutes = "Çöldəyəm", 60
        for pat, name, usual in AWAY_PLACES:
            if re.search(pat, f):
                title, minutes = name, usual
                break
        stated = bool(p.duration and p.duration.minutes)
        if stated:
            minutes = max(5, min(12 * 60, int(p.duration.minutes)))
        start, end = self.now_ms, self.now_ms + minutes * MIN
        from app.sync_engine import server_write
        ev = server_write(self.conn, "events", {"title": title, "start_at": start, "end_at": end, "all_day": 0, "recurrence": None,
                                                "source": AWAY_SOURCE, "confirmed": 1, "time_behavior": "BUSY"}, self.device_id)
        how = f"{mins(minutes)}" if stated else f"təxminən {mins(minutes)} (fərqli olsa, \"qayıtdım\" yaz)"
        clash = [i for i in self.items_of(self.availability(self.today)) if i.start < end and i.end > start and i.ref != ev["id"]]
        moved = f" Bu vaxtdakı {', '.join(dict.fromkeys(i.title for i in clash if i.title))} yerini dəyişəcək." if clash else ""
        return self.reply(f"Yaxşı, {self.hm(start)}-{self.hm(end)} vaxtını bağladım ({title}, {how}).{moved} "
                          f"Planı buna görə yeniləyirəm.", "away_now", data={"event_id": ev["id"], "start": start, "end": end},
                          client_action={"type": "replan", "change": {"type": "unavailable", "start": start, "end": end, "label": title}})

    # ---- day changes ---------------------------------------------------------------------------
    def _day_change(self, f, p, t, text):
        day = self._day_from(f, p)
        if RE_SKIP.search(f):
            scope = "university" if re.search(r"universitet|ders|class", f) else "work"
            res = profile.override_day(self.conn, self.device_id, self.tz, day, "skip", scope=scope)
            what = "dərslər" if scope == "university" else "iş"
            if not res["changed"]:
                return self.reply(f"{self._dl(day).capitalize()} cədvəldə {what} tapmadım, dəyişəcək bir şey yoxdur.", "day_change", data=res)
            return self.reply(f"Yaxşı, {self._dl(day)} {what} plandan çıxdı ({len(res['changed'])}). Boşalan vaxtı planlaya bilərəm.", "day_change",
                              data=res, client_action={"type": "plan_upkeep", "date": day.isoformat()})
        if RE_STAY.search(f) and not RE_QUESTION.search(f.replace("var", "")):
            if t is not None:
                res = profile.override_day(self.conn, self.device_id, self.tz, day, "until", at_minutes=t, scope="work")
            else:
                extra = p.duration.minutes if p.duration and p.duration.minutes else 60
                res = profile.override_day(self.conn, self.device_id, self.tz, day, "extend", minutes=extra, scope="work")
            if not res["changed"]:
                return self.reply("İş saatların hələ qeyd olunmayıb. Calendar → İş saatları bölməsindən əlavə et, sonra bunu dərhal nəzərə alacağam.",
                                  "day_change", data=res)
            c = res["changed"][0]
            return self.reply(f"Yaxşı, {self._dl(day)} işdə {self.hm(c['end'])}-a qədər qalırsan. Axşam planını buna görə sıxlaşdırıram.",
                              "day_change", data=res, client_action={"type": "plan_upkeep", "date": day.isoformat()})
        if RE_LEAVE.search(f):
            if t is None:
                return self.reply("Saat neçədə çıxacaqsan? Məsələn: \"bu gün 15:00-da tez çıxacam\".", "day_change")
            scope = "university" if re.search(r"universitet|ders", f) else ("work" if re.search(r"\bis\w*", f) else "all")
            res = profile.override_day(self.conn, self.device_id, self.tz, day, "leave_at", at_minutes=t, scope=scope)
            if not res["changed"]:
                return self.reply(f"{self._dl(day).capitalize()} {t // 60:02d}:{t % 60:02d}-dan sonra iş və ya dərs görmürəm, dəyişən yoxdur.", "day_change", data=res)
            return self.reply(f"Yaxşı, {self._dl(day)} {t // 60:02d}:{t % 60:02d}-da çıxırsan. Ondan sonrakı vaxt boşaldı.", "day_change",
                              data=res, client_action={"type": "plan_upkeep", "date": day.isoformat()})
        return None

    def _dl(self, day: date) -> str:
        from app.intelligence.command import _fmt_date
        return _fmt_date(day, self.today)

    # ---- something runs late -------------------------------------------------------------------
    def _late(self, f, p, t, text):
        if not RE_LATE.search(f):
            return None
        av = self.availability(self.today)
        its = self.items_of(av)
        item = None
        if t is not None:
            at = _ms(datetime.combine(self.today, time(t // 60 % 24, t % 60), self.tz))
            item = min((i for i in its if abs(i.start - at) <= 20 * MIN), key=lambda i: abs(i.start - at), default=None)
        if item is None:
            words = [w for w in re.findall(r"[a-z]{3,}", f) if w not in GENERIC and w not in QUESTION_WORDS]
            item = next((i for i in its if any(w in fold(i.title) for w in words) and i.end > self.now_ms), None)
        if item is None:
            item = next((i for i in its if i.start <= self.now_ms < i.end), None)
        if item is None:
            return self.reply("Hansı işin uzandığını tapmadım. Başlama saatını yaz: \"9:00-dakı iş 30 dəqiqə uzanacaq\".", "running_late")
        extra = p.duration.minutes if p.duration and p.duration.minutes else 30
        new_end = max(item.end, self.now_ms) + extra * MIN
        hits = [i for i in its if i is not item and i.start < new_end and i.end > item.end]
        msg = f"Yaxşı, {item.title} {self.hm(new_end)}-a qədər uzanır (+{extra} dəq)."
        if hits:
            moved = [i for i in hits if i.kind == "work"]
            fixed = [i for i in hits if i.kind != "work"]
            if moved:
                msg += " " + ", ".join(i.title for i in moved[:3]) + " sonraya keçir."
            if fixed:
                msg += " Diqqət: " + ", ".join(f"{i.title} {self.hm(i.start)}" for i in fixed[:2]) + " ilə üst-üstə düşür."
        else:
            msg += " Sonrakı plana təsir etmir."
        return self.reply(msg, "running_late", data={"item": item.to_dict(), "new_end": new_end, "affected": [i.to_dict() for i in hits]},
                          client_action={"type": "replan", "change": {"type": "unavailable", "start": item.end, "end": new_end, "label": item.title}})

    # ---- "X starts in 15 minutes" ----------------------------------------------------------------
    def _starts_in(self, f, p, t, text):
        if not (p.duration and p.duration.minutes and RE_STARTS_IN.search(f)) or RE_QUESTION.search(f.replace("var", "")) and "?" in f:
            return None
        n = p.duration.minutes
        start = self.now_ms + n * MIN
        rest = (text[:p.duration.start] + " " + text[p.duration.stop:])
        rest = re.sub(r"(?i)\b(sonra|içində|icinde|in|başlayacaq|baslayacaq|başlayır|baslayir|olacaq|gələcək|starts?|will|start)\b", " ", rest)
        title = re.sub(r"\s+", " ", rest).strip(" .,!?-") or "Hadisə"
        title = cap(title)
        lead = 5 if n >= 10 else 0
        row = items.remember(self.conn, self.device_id, title, start, lead_minutes=lead, kind="event")
        msg = f"Yadda saxladım: {title} {self.hm(start)}-da başlayır."
        msg += f" {lead} dəqiqə əvvəl xatırladacam." if lead else " Başlayanda xatırladacam."
        return self.reply(msg, "starts_in", entity="reminders", id=row["id"], saved="server",
                          data={"start": start, "title": title, "temporary": True})

    # ---- free at -------------------------------------------------------------------------------
    def _free_at(self, f, p, t, text):
        if t is None or not RE_FREE.search(f) or RE_AMOUNT.search(f):
            return None
        day = self._day_from(f, p)
        if not p.dates and day == self.today and t * MIN + _ms(datetime.combine(day, time(0, 0), self.tz)) < self.now_ms - 30 * MIN:
            day = day + timedelta(days=1)
        at = _ms(datetime.combine(day, time(t // 60 % 24, t % 60), self.tz))
        av = self.availability(day)
        when = f"{self._dl(day)} {self.hm(at)}"
        if av.waking and not (av.waking.start <= at < av.waking.end):
            return self.reply(f"{when.capitalize()} planlama saatlarından kənardır ({self.hm(av.waking.start)}–{self.hm(av.waking.end)}).",
                              "free_at", data={"free": False, "at": at})
        free = next((i for i in av.free if i.start <= at < i.end), None)
        if free:
            return self.reply(f"Bəli, {when}-da boşsan: {self.hm(free.start)}–{self.hm(free.end)} arası boşdur.", "free_at",
                              data={"free": True, "at": at, "interval": free.to_dict()})
        busy = next((i for i in self.items_of(av) if i.start <= at < i.end), None)
        nxt = next((i for i in av.free if i.start >= at and i.minutes >= 15), None)
        what = (f"plan üzrə {busy.title} işi" if busy.kind == "work" else busy.title) if busy else "məşğulluq"
        msg = f"Xeyr, {when}-da {what} var"
        msg += f" ({self.hm(busy.start)}–{self.hm(busy.end)})." if busy else "."
        if nxt:
            msg += f" Növbəti boş vaxt {self.hm(nxt.start)}–{self.hm(nxt.end)}."
        if busy and busy.kind == "work":
            msg += " Bu planlı işdir, istəsən yerini dəyişərəm."
        return self.reply(msg, "free_at", data={"free": False, "at": at, "busy": busy.to_dict() if busy else None,
                                                 "next_free": nxt.to_dict() if nxt else None})

    # ---- now / next ----------------------------------------------------------------------------
    def _kind_filter(self, f):
        for kind, pat in KIND_WORDS:
            if re.search(pat, f):
                return kind
        return None

    def _now_next(self, f, p, t, text):
        is_next = bool(RE_NEXT.search(f)) and bool(RE_QUESTION.search(f) or RE_WHEN.search(f))
        is_now = bool(RE_NOW.search(f)) and bool(RE_QUESTION.search(f)) and not RE_SUGGEST.search(f) and not RE_FREE.search(f)
        if not (is_next or is_now):
            return None
        av = self.availability(self.today)
        its = self.items_of(av)
        if is_now and not is_next:
            cur = next((i for i in its if i.start <= self.now_ms < i.end), None)
            if cur:
                return self.reply(f"İndi {cur.title} ({self.hm(cur.start)}–{self.hm(cur.end)}).", "now", data={"item": cur.to_dict()})
            return self._suggest(f, p, t, text, force=True)
        kind = self._kind_filter(f)

        def ok(i):
            if kind == "exam":
                return "imtahan" in fold(i.title) or "exam" in fold(i.title)
            if kind:
                return i.kind == kind or (kind == "event" and i.kind == "event")
            return True
        for offset in range(0, 8):
            d = self.today + timedelta(days=offset)
            day_items = its if offset == 0 else self.items_of(self.availability(d))
            nxt = next((i for i in day_items if i.start > self.now_ms and ok(i)), None)
            if nxt:
                mins = (nxt.start - self.now_ms) // MIN
                soon = f" ({mins} dəqiqə sonra)" if offset == 0 and mins < 120 else ""
                return self.reply(f"Növbəti: {nxt.title}, {self.day_label(nxt.start)} {self.hm(nxt.start)}{soon}.", "next",
                                  data={"item": nxt.to_dict()})
        return self.reply("Yaxın 7 gündə belə bir şey yoxdur.", "next", data={"item": None})

    # ---- suggestions ---------------------------------------------------------------------------
    def suggestions(self, day: Optional[date] = None) -> List[dict]:
        day = day or self.today
        av = self.availability(day)
        prog = goals_mod.progress(self.conn, self.now)
        return slots.suggest_free_time([i.to_dict() for i in av.free], prog, self.now_ms)

    def _suggest(self, f, p, t, text, force=False):
        if not force and not RE_SUGGEST.search(f):
            return None
        sug = self.suggestions()
        if not sug:
            return self.reply("Bu gün qalan boş vaxt qısadır, dincəl. Sabah üçün planı göstərə bilərəm.", "suggest", data={"suggestions": []})
        first = sug[0]
        msg = f"{self.hm(first['start'])}–{self.hm(first['end'])}: {first['title']}. {first['reason']}"
        if len(sug) > 1:
            msg += " Sonra: " + "; ".join(f"{self.hm(s['start'])} {s['title']}" for s in sug[1:3]) + "."
        return self.reply(msg, "suggest", data={"suggestions": sug}, client_action={"type": "open", "target": "today", "date": self.today.isoformat()})

    # ---- goals ---------------------------------------------------------------------------------
    def _goals(self, f, p, t, text):
        if not RE_GOALS.search(f) or not (RE_QUESTION.search(f) or RE_AMOUNT.search(f) or re.search(r"nece|progress|how", f)):
            return None
        prog = goals_mod.progress(self.conn, self.now)
        if not prog:
            return self.reply("Hələ məqsəd əlavə etməmisən. Calendar → Məqsədlər bölməsində, məsələn, \"Kiber təhlükəsizlik, həftədə 5 saat\" yaz.",
                              "goals", data={"goals": []})
        parts = [f"{g['title']} {mins(g['done_minutes'])} / {mins(g['weekly_minutes'])} ({g['percent']}%)" for g in prog]
        behind = min(prog, key=lambda g: g["percent"])
        msg = "Bu həftə: " + "; ".join(parts) + "."
        if behind["percent"] < 100:
            msg += f" Ən çox geridə qalan: {behind['title']}."
        return self.reply(msg, "goals", data={"goals": prog})

    # ---- learned durations ---------------------------------------------------------------------
    def _learned(self, f, p, t, text):
        if not RE_LEARNED.search(f):
            return None
        stats = learning.stats(self.conn)
        key = subject_key(text)
        hit = next((s for s in stats if key and s["subject"] == key), None)
        if hit:
            return self.reply(f"{hit['text']} ({hit['samples']} dəfəyə əsasən: plan {hit['avg_planned']} dəq, əslində {hit['avg_actual']} dəq.)",
                              "learned", data={"stat": hit})
        if stats:
            return self.reply("Bu mövzu üzrə hələ kifayət qədər məlumat yoxdur. Öyrəndiklərim: " + " ".join(s["text"] for s in stats[:3]),
                              "learned", data={"stats": stats})
        return self.reply("Hələ öyrənməyə məlumat yoxdur: işi bitirəndə \"bitdi\" düyməsinə bas, real vaxtı yadda saxlayım.", "learned",
                          data={"stats": []})

    # ---- when is X -----------------------------------------------------------------------------
    def _when(self, f, p, t, text):
        if not RE_WHEN.search(f):
            return None
        words = [w for w in re.findall(r"[a-z0-9]{3,}", f) if w not in QUESTION_WORDS]
        key = subject_key(text)
        if not words and not key:
            return None
        terms = set(words) | ({key} if key else set())

        def match(title: str) -> bool:
            ft = fold(title or "")
            return bool(ft) and (any(w in ft for w in terms if w not in GENERIC) or (key and subject_key(title) == key)
                                 or all(w in ft for w in words))
        found = []
        horizon = self.now_ms + 120 * DAY
        for r in self.conn.execute("SELECT * FROM events WHERE deleted = 0;"):
            ev = dict(r)
            if not match(ev.get("title")):
                continue
            occ = expand_event(ev, self.now_ms, horizon, self.tz)
            if occ:
                found.append((occ[0][0], ev["title"], "event", occ[0][1]))
        for r in self.conn.execute("SELECT title, deadline FROM tasks WHERE deleted = 0 AND status != 'done' AND deadline IS NOT NULL AND deadline >= ?;", (self.now_ms,)):
            if match(r["title"]):
                found.append((r["deadline"], r["title"], "deadline", None))
        for r in self.conn.execute("SELECT text, due FROM reminders WHERE deleted = 0 AND done = 0 AND due IS NOT NULL AND due >= ?;", (self.now_ms,)):
            if match(r["text"]):
                found.append((r["due"], r["text"], "reminder", None))
        for r in self.conn.execute("SELECT * FROM birthdays WHERE deleted = 0;"):
            if match(r["person"]) or (match("ad gunu " + r["person"]) and re.search(r"ad gun", f)):
                for k in range(0, 370):
                    d = self.today + timedelta(days=k)
                    if birthday_on(dict(r), d):
                        found.append((_ms(datetime.combine(d, time(0, 0), self.tz)), f"{r['person']} – ad günü", "birthday", None))
                        break
        if not found:
            return self.reply(f"\"{' '.join(words) or key}\" ilə bağlı qarşıda heç nə tapmadım.", "when", data={"results": []}, teachable=True)
        found.sort()
        s, title, kind, end = found[0]
        if kind in ("birthday",):
            msg = f"{title}: {self.day_label(s)}."
        elif kind == "deadline":
            msg = f"{title}: son tarix {self.day_label(s)} {self.hm(s)}."
        else:
            msg = f"{title}: {self.day_label(s)} {self.hm(s)}" + (f"–{self.hm(end)}" if end else "") + "."
            mins = (s - self.now_ms) // MIN
            if 0 <= mins < 180:
                msg += f" ({mins} dəqiqə qalıb.)"
        others = [x for x in found[1:3] if x[1] != title]
        if others:
            msg += " Həmçinin: " + "; ".join(f"{x[1]} {self.day_label(x[0])}" for x in others) + "."
        return self.reply(msg, "when", data={"results": [{"at": x[0], "title": x[1], "kind": x[2], "end": x[3]} for x in found[:10]]})
