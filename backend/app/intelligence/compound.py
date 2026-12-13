"""One message, several things to do: "Bu gün fizika eləməliyəm, vaxt qalsa Cahangiri inkişaf etdirməliyəm".

Pure (no database, no clock). `split` cuts a message into clauses only where a new item clearly starts:

  * a line break, ";" or a sentence end;
  * "həmçinin", "həm də", "bir də", "üstəlik", "sonra", "və sonra", "bundan əlavə" (also "and then", "also");
  * ", vaxt qalsa …" / ", imkan olsa …" and the other "if there is time" phrases (that clause is OPTIONAL);
  * ", " or " və " between two clauses that each carry an obligation ("…məliyəm", "…malıyam", "lazımdır").

A clause that only starts with "if there is time" is optional: it is planned after the others, gets low
priority and no deadline, so it never turns into overdue work. Everything else stays one clause, so
"Sabah saat 10-da, ofisdə görüş" is never cut in two.
"""
import re
from dataclasses import dataclass
from typing import List

from app.intelligence.common.normalization import fold

# "If there is time" (folded). The phrase is removed from the clause's text.
OPTIONAL = re.compile(
    r"\b(?:(?:bos\s+)?vaxt(?:im|imiz)?\s+(?:qals[ae]|olsa|qalarsa|olarsa|tapsam)|imkan(?:im)?\s+(?:olsa|olarsa)|"
    r"macal\s+(?:olsa|tapsam)|mumkun\s+olsa|bacarsam|catdirsam|if\s+(?:i\s+have\s+)?(?:there\s+is\s+)?time(?:\s+left)?|"
    r"if\s+possible|time\s+permitting)\b")
# Words that start a new item mid-sentence.
JOINERS = r"(?:ve\s+sonra|sonra\s+da|bundan\s+sonra|bundan\s+elave|hemcinin|hem\s+de|bir\s+de|ustelik|elave\s+olaraq|and\s+then|and\s+also|also|then)"
OBLIGATION = re.compile(r"(?:m[ea]liy[ea]m|m[ea]liyik|m[ea]lidir|lazimdir|gerekir|must|have\s+to|need\s+to|should)\b")


@dataclass
class Clause:
    text: str       # the user's own words for this item (original letters)
    optional: bool  # "vaxt qalsa …": plan only if time is left


def _cut(text: str, folded: str, pattern: str) -> List[tuple]:
    """Cuts text at every match of `pattern` on the folded copy (same length), dropping the separator."""
    out, last = [], 0
    for m in re.finditer(pattern, folded):
        out.append((text[last:m.start()], folded[last:m.start()]))
        last = m.end()
    out.append((text[last:], folded[last:]))
    return out


def split(text: str) -> List[Clause]:
    text = (text or "").strip()
    folded = fold(text)
    if len(folded) != len(text):  # fold must keep positions; if it ever does not, do not cut
        return [Clause(text, bool(OPTIONAL.search(folded)))]
    pieces = [(text, folded)]
    # 1. Hard breaks: new line, ";", a sentence end followed by a space.
    pieces = [p for t, f in pieces for p in _cut(t, f, r"\n+|;|(?<=[a-z\)\]])[.!?]+(?=\s)")]
    # 2. "…, vaxt qalsa X": keep the phrase in the second clause (it marks it optional).
    out = []
    for t, f in pieces:
        last = 0
        for m in re.finditer(r",\s*(?=" + OPTIONAL.pattern + r")", f):
            out.append((t[last:m.start()], f[last:m.start()]))
            last = m.end()
        out.append((t[last:], f[last:]))
    pieces = out
    # 3. Joining words that start a new item.
    pieces = [p for t, f in pieces for p in _cut(t, f, r",?\s+" + JOINERS + r"\s+")]
    pieces = [p for t, f in pieces for p in _cut(t, f, r",\s*(?:sonra|daha\s+sonra|after\s+that)\s+")]
    # 4. ", " or " və " right after an obligation ("fizika oxumalıyam, referat yazmalıyam").
    out = []
    sep = re.compile(r"(?:m[ea]liy[ea]m|m[ea]liyik|m[ea]lidir|lazimdir|gerekir)(\s*,\s*|\s+ve\s+)(?=\S)")
    for t, f in pieces:
        last = 0
        for m in sep.finditer(f):
            rest = f[m.end():]
            if not OBLIGATION.search(rest):
                continue  # the next part is not a second item ("..., sabah saat 10-da")
            out.append((t[last:m.start(1)], f[last:m.start(1)]))
            last = m.end()
        out.append((t[last:], f[last:]))
    pieces = out
    clauses = []
    for t, f in pieces:
        t = t.strip(" ,.;-–")
        if not t:
            continue
        lead = re.match(r"(?:" + JOINERS + r"|sonra|da)\s+", fold(t))
        if lead:
            t = t[lead.end():]
        opt = bool(OPTIONAL.search(fold(t)))
        if opt:
            ft = fold(t)
            m = OPTIONAL.search(ft)
            t = (t[:m.start()] + " " + t[m.end():]).strip(" ,.;-–")
            t = re.sub(r"\s+", " ", t)
        if t:
            clauses.append(Clause(t, opt))
    return clauses or [Clause(text, False)]
