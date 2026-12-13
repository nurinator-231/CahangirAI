"""A stable subject key for a title, shared with planner.js (subjectKey), checked by the fixture.

"Fizika imtahanına hazırlıq" -> "fizika", "Kiber təhlükəsizlik araşdırması" -> "kiber",
"Physics homework" -> "physics". The first meaningful word decides; generic words (exam, preparation,
homework, read...) are skipped and one Azerbaijani case ending is removed ("fizikadan" -> "fizika").
"""
import re

from app.intelligence.common.normalization import fold

# Folded generic words that never name a subject.
GENERIC = {
    "imtahan", "imtahani", "imtahanina", "imtahana", "hazirliq", "hazirlasmaq", "hazirlas", "tapsiriq", "tapsirigi",
    "ders", "dersi", "derse", "dersin", "oxu", "oxumaq", "oxumaliyam", "temrin", "tekrar", "tekrari", "ev", "isi",
    "yazmaq", "etmek", "uzre", "ucun", "ile", "ve", "bir", "yeni", "son", "sabah", "bugun", "gun", "hefte",
    "arasdirma", "arasdirmasi", "mesele", "meseleler", "test", "testi", "quiz", "seminar", "muhazire", "laboratoriya",
    "exam", "the", "and", "for", "study", "studying", "review", "homework", "prep", "preparation", "practice",
    "read", "reading", "lecture", "lesson", "class", "task", "session", "work", "with", "final", "midterm",
}
# One case ending, longest first; only removed when at least 4 letters remain.
SUFFIXES = ("sinin", "sinden", "nin", "nun", "dan", "den", "nan", "nen", "ya", "ye", "na", "ne", "da", "de", "ni", "nu", "si", "su", "in", "un")


def _stem(w: str) -> str:
    for s in SUFFIXES:
        if w.endswith(s) and len(w) - len(s) >= 4:
            return w[: -len(s)]
    return w


def subject_key(title: str) -> str:
    for w in re.findall(r"[a-z0-9]+", fold(title or "")):
        if len(w) < 3 or w.isdigit() or w in GENERIC:
            continue
        return _stem(w)
    return ""
