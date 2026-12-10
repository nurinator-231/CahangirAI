"""Azerbaijani-first text normalization that never loses the user's original words.

`fold()` maps every character to exactly one character, so a match found in the folded text has the
same indices in the original. Folding removes case and the Azerbaijani letters people often type
without (ə→e, ı→i, ö→o, ü→u, ş→s, ç→c, ğ→g), so "gorusum", "görüşüm" and "GÖRÜŞÜM" all match the
same pattern. Patterns in this package are therefore written in folded form.
"""
import re
import unicodedata
from dataclasses import dataclass

_FOLD = str.maketrans({
    "ə": "e", "Ə": "e", "ı": "i", "I": "i", "İ": "i", "ö": "o", "Ö": "o", "ü": "u", "Ü": "u",
    "ş": "s", "Ş": "s", "ç": "c", "Ç": "c", "ğ": "g", "Ğ": "g", "’": "'", "‘": "'", "ʼ": "'", "`": "'",
    "–": "-", "—": "-", "‑": "-", "−": "-", " ": " ", "\t": " ", "\n": " ", "\r": " ",
})


def fold(text: str) -> str:
    """Lowercase + accent folding, one output character per input character."""
    out = []
    for ch in text.translate(_FOLD):
        low = ch.lower()
        if len(low) != 1:  # e.g. 'İ'.lower() is two code points; translate handled it, this is a guard
            low = ch
        if ord(low) > 127:
            base = unicodedata.normalize("NFKD", low)[0]
            low = base if base.isascii() else low
        out.append(low)
    return "".join(out)


def az_lower(text: str) -> str:
    """Azerbaijani lowercase (I→ı, İ→i), keeping the letters."""
    return text.replace("I", "ı").replace("İ", "i").lower()


def az_capitalize(text: str) -> str:
    text = text.strip()
    if not text:
        return text
    first = text[0]
    first = "İ" if first == "i" else ("I" if first == "ı" else first.upper())
    return first + text[1:]


_SPACES = re.compile(r"\s+")


@dataclass(frozen=True)
class Normalized:
    original: str  # exactly what the user typed or the speech engine produced
    text: str      # whitespace-collapsed original (indices below refer to this)
    folded: str    # fold(text), same length as text

    def span(self, start: int, end: int) -> str:
        return self.text[start:end]


def normalize(original: str) -> Normalized:
    text = _SPACES.sub(" ", (original or "").strip())
    # "saat10da" / "10-da" / "10da": keep as typed; patterns accept all forms.
    return Normalized(original=original or "", text=text, folded=fold(text))


# Number words (folded). Used by time and duration parsing.
NUMBER_WORDS = {
    "bir": 1, "iki": 2, "uc": 3, "dord": 4, "bes": 5, "alti": 6, "yeddi": 7, "sekkiz": 8, "doqquz": 9, "on": 10,
    "on bir": 11, "on iki": 12, "on uc": 13, "on dord": 14, "on bes": 15, "on alti": 16, "on yeddi": 17,
    "on sekkiz": 18, "on doqquz": 19, "iyirmi": 20, "iyirmi bir": 21, "iyirmi iki": 22, "iyirmi uc": 23,
    "otuz": 30, "qirx": 40, "qirx bes": 45, "elli": 50, "altmis": 60, "doxsan": 90,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30,
}
NUMBER_ALT = "|".join(sorted((re.escape(k) for k in NUMBER_WORDS), key=len, reverse=True))


def to_number(token: str):
    token = token.strip().replace(",", ".")
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        return float(token) if "." in token else int(token)
    return NUMBER_WORDS.get(token)


# A word boundary that also treats Azerbaijani case suffixes as part of the word.
LB = r"(?<![a-z0-9])"
SUF = r"(?:-?(?:da|de|ta|te|dan|den|tan|ten|a|e|ya|ye|ye|nin|nun|in|un|i|u|si|su|ki|dek|daki|deki|dakı)*)"
