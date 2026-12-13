"""Titles and people from the user's own words (the original text minus everything parsed)."""
import re
from typing import List, Optional, Tuple

from app.intelligence.common.normalization import az_capitalize, fold

# Words that carry the command, not the content (folded). Removed from titles.
FILLER = [
    r"cahangir,?", r"i (?:need|have|must|should|want)(?: to)?", r"(?:by|until|before|due)(?=\s*$)", r"zehmet olmasa", r"xahis edirem", r"please",
    r"men\b", r"biz\b", r"mene", r"menim", r"bunu", r"onu", r"bu isi", r"bu tapsirigi",
    r"elave et", r"elave ele", r"yarat", r"qeyd et", r"yaz\b", r"add", r"create",
    r"xatirlat", r"yada sal", r"yadima sal", r"remind me(?: to)?",
    r"var\b", r"olur\b", r"olacaq\b", r"olacag\b", r"edecem", r"etmeliyem\b", r"lazimdir", r"lazim\b", r"gerek\b",
    r"tecili", r"tecilidir", r"cox vacib", r"vacib", r"muhum", r"urgent", r"important", r"derhal",
    r"tarixinde", r"tarixde", r"gunu\b", r"saat", r"vaxt", r"ucun",
]
OBLIGATION = re.compile(r"(m[ea]liy[ea]m|m[ea]liyik|m[ea]lidir)\b")


def clean_title(text: str, folded: str, spans: List[Tuple[int, int, str]]) -> str:
    keep = [True] * len(text)
    for s, e, _ in spans:
        for i in range(max(0, s), min(len(text), e)):
            keep[i] = False
    chars = [c if k else " " for c, k in zip(text, keep)]
    t = "".join(chars)
    f = fold(t)
    for pat in FILLER:
        for m in reversed(list(re.finditer(rf"(?<![a-z]){pat}(?![a-z])", f))):
            t = t[:m.start()] + " " * (m.end() - m.start()) + t[m.end():]
            f = fold(t)
    t = re.sub(r"\s+", " ", t).strip(" .,!?;:-–")
    # "layihəni bitirməliyəm" → "Layihəni bitirmək"; keep the user's words but drop the obligation ending.
    t, obliged = re.subn(r"(?i)(m[əa]l[iı]y[əa]m|m[əa]l[iı]y[iı]k)\b", "", t)
    t = t.strip()
    words = t.split()
    if len(words) > 1 and fold(words[-1]) in ("ele", "eyle"):
        # "fizika eləməliyəm" → "Fizika": "elə" after a noun only says "do it"; the noun is the work.
        t = " ".join(words[:-1])
    elif t and (obliged or fold(t).endswith(("bitir", "yaz", "oxu", "hazirlas", "gonder"))):
        # "sənədləri hazırlamalıyam" → "Sənədləri hazırlamaq"; vowel harmony picks -maq / -mək.
        vowels = [ch for ch in t.lower() if ch in "aıoueəiöü"]
        t = t + ("maq" if vowels and vowels[-1] in "aıou" else "mək")
    t = re.sub(r"\s+", " ", t).strip(" .,!?;:-–")
    t = _drop_possessive(t)
    if fold(t) in GENERIC:
        return ""
    return az_capitalize(t)


# Nouns people say with "my" ("dərsim", "görüşüm"): the title keeps the noun ("Dərs", "Görüş").
POSSESSIVE_NOUNS = {"dersim": "dərs", "gorusum": "görüş", "imtahanim": "imtahan", "toplantim": "toplantı", "iclasim": "iclas",
                    "mesgelem": "məşğələ", "muhazirem": "mühazirə", "seminarim": "seminar", "randevum": "randevu",
                    "qebulum": "qəbul", "dersimiz": "dərs", "gorusumuz": "görüş"}
# A title that is only a generic verb or pronoun says nothing about the item ("bu işi görməliyəm").
GENERIC = {"gormek", "etmek", "bitirmek", "bunu", "onu", "is", "isi", "tapsiriq", "tapsirigi", "bir sey", "sey", ""}


def _drop_possessive(t: str) -> str:
    words = t.split(" ")
    if words and fold(words[-1]) in POSSESSIVE_NOUNS:
        repl = POSSESSIVE_NOUNS[fold(words[-1])]
        words[-1] = repl if len(words) > 1 else az_capitalize(repl)
    return " ".join(words)


GENITIVE = re.compile(r"(?i)(?:'?(?:nın|nin|nun|nün|ın|in|un|ün))$")


def birthday_person(text: str) -> Optional[str]:
    """'Anamın ad günü' → 'Anam'; 'Əli Həsənovun ad günü' → 'Əli Həsənov'; 'mother's birthday' → 'Mother'."""
    f = fold(text)
    m = re.search(r"([^\s,.:;!?]+(?:\s+[^\s,.:;!?]+)?)\s+(?:ad gun|dogum gun)", f)
    if m:
        raw = text[m.start(1):m.end(1)]
        words = raw.split()
        # Keep the second word only when both look like a name (capitalised in the original).
        if len(words) == 2 and not (words[0][:1].isupper() and words[1][:1].isupper()):
            words = words[1:]
        name = " ".join(words)
        name = GENITIVE.sub("", name)
        if fold(name) in ("menim", "bu", "onun", "sabah", "bugun", "gelen", "elave", "et"):
            return None
        return az_capitalize(name) if name else None
    m = re.search(r"([a-z]+)'s birthday", f)
    if m:
        return az_capitalize(text[m.start(1):m.end(1)])
    return None
