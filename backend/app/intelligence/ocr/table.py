"""Rebuilds a timetable grid from positioned OCR words and turns it into weekly lessons.

Steps: group words into lines (by vertical centre) → join near words into cells → find the header row with
weekday names → columns = header cell centres → each later row: time cell (first column) + one cell per day.
Every lesson carries the OCR confidence and the raw cell text so the preview can show what to check.
Nothing is imported here: the result is a preview for the user to correct and confirm.
"""
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from app.intelligence.common.normalization import fold
from app.intelligence.ocr.engines import Word

# Unambiguous full names first (short forms of Çərşənbə/Cümə collide).
FULL_HEADS = [(1, r"bazar\s?ertesi|monday"), (2, r"cersenbe\s?axsami|tuesday"), (4, r"cume\s?axsami|thursday"),
              (3, r"cersenbe|wednesday"), (5, r"cume|friday"), (6, r"senbe|saturday"), (7, r"bazar|sunday")]
TIME_RANGE = re.compile(r"(\d{1,2})[:.](\d{2})\s*[-–—]\s*(\d{1,2})[:.](\d{2})")


@dataclass
class Cell:
    text: str
    left: int
    right: int
    top: int
    bottom: int
    conf: float

    @property
    def cx(self):
        return (self.left + self.right) / 2


@dataclass
class Lesson:
    weekday: int
    start: str
    end: str
    title: str
    room: str = ""
    teacher: str = ""
    kind: str = ""  # lecture / seminar / lab when the cell says so
    confidence: float = 0.0
    raw: str = ""
    warnings: List[str] = field(default_factory=list)

    def to_dict(self):
        return dict(self.__dict__)


def lines(words: List[Word]) -> List[List[Word]]:
    rows: List[List[Word]] = []
    for w in sorted(words, key=lambda w: w.cy):
        if rows and abs(rows[-1][0].cy - w.cy) <= max(6, 0.6 * rows[-1][0].height):
            rows[-1].append(w)
        else:
            rows.append([w])
    return [sorted(r, key=lambda w: w.left) for r in rows]


def cells(row: List[Word], gap_factor: float = 1.6) -> List[Cell]:
    out: List[Cell] = []
    for w in row:
        avg_h = max(1, w.height)
        if out and w.left - out[-1].right <= gap_factor * avg_h:
            c = out[-1]
            c.text += " " + w.text
            c.right = max(c.right, w.right)
            c.top, c.bottom = min(c.top, w.top), max(c.bottom, w.bottom)
            c.conf = min(c.conf, w.conf)
        else:
            out.append(Cell(w.text, w.left, w.right, w.top, w.bottom, w.conf))
    return out


def weekday_of(text: str) -> Optional[int]:
    f = fold(text).strip(" .:")
    for wd, pat in FULL_HEADS:
        if re.search(pat, f):
            return wd
    return None


def _split_cell(text: str):
    """'Riyaziyyat (müh.) otaq 305 Əliyev R.' → title, kind, room, teacher."""
    f = fold(text)
    room = ""
    m = re.search(r"(?:otaq|aud\.?|room|kab\.?)\s*([\w\-/]+)|\b(\d{3}[a-z]?)\b", f)
    if m:
        room = (m.group(1) or m.group(2) or "").upper()
    kind = "lecture" if re.search(r"muh|lekc|lecture", f) else "seminar" if re.search(r"semin|sem\.", f) else \
        "lab" if re.search(r"\blab", f) else ""
    teacher = ""
    t = re.search(r"([A-ZƏÖÜŞÇĞİ][a-zəöüşçğı]+(?:ov|ev|li|lı|lu|lü|yev|zadə|ova|eva)\s*[A-ZƏÖÜŞÇĞİ]?\.?)", text)
    if t:
        teacher = t.group(1).strip()
    title = text
    for part in (teacher,):
        if part:
            title = title.replace(part, "")
    title = re.sub(r"\((?:[^)]*)\)|(?:otaq|aud\.?|room|kab\.?)\s*[\w\-/]+|\b\d{3}[a-zA-Z]?\b", "", title, flags=re.I)
    title = re.sub(r"\s{2,}", " ", title).strip(" ,.-")
    return title, kind, room, teacher


def extract_timetable(words: List[Word]) -> Dict:
    rows = [cells(r) for r in lines(words)]
    header_i, columns = None, {}
    for i, row in enumerate(rows):
        found = {weekday_of(c.text): c for c in row if weekday_of(c.text)}
        if len(found) >= 3:
            header_i, columns = i, found
            break
    if header_i is None:
        return {"lessons": [], "warnings": ["Cədvəlin başlığında həftə günləri tapılmadı. Əl ilə daxil edin və ya daha aydın şəkil yükləyin."]}
    centres = sorted((c.cx, wd) for wd, c in columns.items())
    lessons: List[Lesson] = []
    warnings: List[str] = []
    for row in rows[header_i + 1:]:
        if not row:
            continue
        joined = " ".join(c.text for c in row)
        m = TIME_RANGE.search(joined)
        if not m:
            continue
        start = f"{int(m.group(1)):02d}:{m.group(2)}"
        end = f"{int(m.group(3)):02d}:{m.group(4)}"
        if start >= end:
            warnings.append(f"{start}-{end}: başlanğıc bitişdən sonradır")
            continue
        for c in row:
            if TIME_RANGE.search(c.text) and c.right < centres[0][0]:
                continue
            wd = min(centres, key=lambda x: abs(x[0] - c.cx))[1]
            text = TIME_RANGE.sub("", c.text).strip()
            if not text or text in ("-", "—"):
                continue
            title, kind, room, teacher = _split_cell(text)
            les = Lesson(wd, start, end, title or text, room, teacher, kind, round(c.conf / 100, 2), c.text)
            if c.conf < 70:
                les.warnings.append("low_confidence")
            if not title:
                les.warnings.append("no_title")
            lessons.append(les)
    return {"lessons": [l.to_dict() for l in lessons], "warnings": warnings, "header_row": header_i}
