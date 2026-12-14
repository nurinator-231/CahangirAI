"""OCR engines. The engine only returns positioned words; table structure is rebuilt in table.py.

TesseractEngine runs the system `tesseract` binary (optional: apt install tesseract-ocr tesseract-ocr-aze)
in a subprocess with a timeout, one at a time. Without it NullEngine reports "OCR unavailable" honestly;
nothing is invented.
"""
import csv
import io
import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import List, Optional, Protocol


@dataclass
class Word:
    text: str
    left: int
    top: int
    width: int
    height: int
    conf: float  # 0..100

    @property
    def right(self):
        return self.left + self.width

    @property
    def bottom(self):
        return self.top + self.height

    @property
    def cx(self):
        return self.left + self.width / 2

    @property
    def cy(self):
        return self.top + self.height / 2


class OcrUnavailable(RuntimeError):
    pass


class OcrEngine(Protocol):
    name: str

    def available(self) -> bool: ...

    def words(self, image_path: str) -> List[Word]: ...


class NullEngine:
    name = "none"

    def available(self) -> bool:
        return False

    def words(self, image_path: str) -> List[Word]:
        raise OcrUnavailable("No OCR engine is installed on the server (tesseract-ocr).")


class TesseractEngine:
    name = "tesseract"
    _lock = threading.Semaphore(1)  # OCR is CPU heavy: one image at a time

    def __init__(self, languages: str = "aze+eng", timeout_s: int = 60, binary: Optional[str] = None):
        self.languages = languages
        self.timeout_s = timeout_s
        self.binary = binary or shutil.which("tesseract")

    def available(self) -> bool:
        return bool(self.binary)

    def _langs(self) -> str:
        try:
            out = subprocess.run([self.binary, "--list-langs"], capture_output=True, text=True, timeout=10).stdout
            have = set(out.split())
            wanted = [l for l in self.languages.split("+") if l in have]
            return "+".join(wanted) or "eng"
        except Exception:
            return "eng"

    def words(self, image_path: str) -> List[Word]:
        if not self.available():
            raise OcrUnavailable("tesseract is not installed")
        with self._lock:
            proc = subprocess.run([self.binary, image_path, "stdout", "-l", self._langs(), "--psm", "11", "tsv"],
                                  capture_output=True, text=True, timeout=self.timeout_s)
        if proc.returncode != 0:
            raise OcrUnavailable("OCR failed: " + proc.stderr.strip()[:200])
        return parse_tsv(proc.stdout)


def parse_tsv(tsv: str) -> List[Word]:
    out = []
    for r in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        text = (r.get("text") or "").strip()
        try:
            conf = float(r.get("conf") or -1)
        except ValueError:
            conf = -1
        if text and conf >= 0:
            out.append(Word(text, int(r["left"]), int(r["top"]), int(r["width"]), int(r["height"]), conf))
    return out


def default_engine() -> OcrEngine:
    t = TesseractEngine()
    return t if t.available() else NullEngine()
