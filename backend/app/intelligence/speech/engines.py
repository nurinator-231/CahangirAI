"""Speech-to-text adapters. Every engine turns audio into a transcript; the transcript then goes through the
same command pipeline as typed text. Accuracy is never claimed: it is measured with word_error_rate() on a
dataset of the user's own recordings (dataset format in docs/SPEECH.md).

On Android the launcher uses the system recogniser (RecognizerIntent, az-AZ), so audio never reaches the
server and no engine here is needed for that path. Server engines are optional (e.g. whisper.cpp).
"""
import shutil
import subprocess
from dataclasses import dataclass
from typing import Dict, List, Optional, Protocol


@dataclass
class Transcript:
    text: str
    language: str
    engine: str
    confidence: Optional[float] = None
    alternatives: Optional[List[str]] = None


class SpeechUnavailable(RuntimeError):
    pass


class SpeechEngine(Protocol):
    name: str

    def available(self) -> bool: ...

    def transcribe(self, audio_path: str, language: str = "az") -> Transcript: ...


class NullSpeechEngine:
    name = "none"

    def available(self) -> bool:
        return False

    def transcribe(self, audio_path: str, language: str = "az") -> Transcript:
        raise SpeechUnavailable("No server speech engine is configured. Use the phone's speech recognition.")


class WhisperCppEngine:
    """whisper.cpp command-line binary (optional). Model path from CAHANGIR_WHISPER_MODEL."""
    name = "whisper.cpp"

    def __init__(self, model_path: Optional[str], binary: Optional[str] = None, timeout_s: int = 120):
        self.model_path = model_path
        self.binary = binary or shutil.which("whisper-cli") or shutil.which("whisper-cpp")
        self.timeout_s = timeout_s

    def available(self) -> bool:
        return bool(self.binary and self.model_path)

    def transcribe(self, audio_path: str, language: str = "az") -> Transcript:
        if not self.available():
            raise SpeechUnavailable("whisper.cpp is not installed or has no model")
        proc = subprocess.run([self.binary, "-m", self.model_path, "-l", language, "-nt", "-f", audio_path],
                              capture_output=True, text=True, timeout=self.timeout_s)
        if proc.returncode != 0:
            raise SpeechUnavailable("transcription failed")
        return Transcript(" ".join(proc.stdout.split()), language, self.name)


class SpeechRegistry:
    def __init__(self):
        self._engines: Dict[str, SpeechEngine] = {"none": NullSpeechEngine()}

    def register(self, engine: SpeechEngine):
        self._engines[engine.name] = engine

    def best(self) -> SpeechEngine:
        for e in self._engines.values():
            if e.available():
                return e
        return self._engines["none"]

    def describe(self) -> List[dict]:
        return [{"name": n, "available": e.available()} for n, e in self._engines.items()]


def word_error_rate(reference: str, hypothesis: str) -> float:
    """(substitutions + deletions + insertions) / reference words, on folded words."""
    from app.intelligence.common.normalization import fold
    r = fold(reference.lower()).split()
    h = fold(hypothesis.lower()).split()
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        cur = [i] + [0] * len(h)
        for j, hw in enumerate(h, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (rw != hw))
        prev = cur
    return prev[-1] / len(r)
