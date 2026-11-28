"""Replaceable, offline speech-to-text.

Backends (CAHANGIR_STT_BACKEND):
* none            - transcription disabled; uploads are refused with an explanation.
* faster_whisper  - `pip install faster-whisper`; model downloaded once (e.g. "base",
                    "small"); runs on CPU with int8. Loaded per request and released
                    afterwards, so no model stays in RAM on the small server.
* whisper_cpp     - whisper.cpp CLI (`whisper-cli`) + a ggml model file; builds without
                    AVX, which suits old CPUs such as the Atom D525.
Audio is decoded with ffmpeg to 16 kHz mono WAV first. Arguments are fixed by
configuration; nothing from the uploaded file is ever executed or used as a command.
"""
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from app import config


class SttUnavailable(Exception):
    pass


class AudioInvalid(Exception):
    pass


@dataclass
class Transcript:
    text: str
    language: str
    backend: str
    model: str
    duration_s: float


_custom: Dict[str, Callable[[str, str], Dict]] = {}  # tests / future backends


def register_backend(name: str, fn: Callable[[str, str], Dict]):
    _custom[name] = fn


def ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def status() -> Dict:
    b = config.STT_BACKEND
    out = {"backend": b, "model": config.STT_MODEL, "language": config.STT_LANGUAGE, "ffmpeg": ffmpeg_available(), "available": False, "detail": ""}
    if b == "none":
        out["detail"] = "Speech-to-text is disabled (CAHANGIR_STT_BACKEND=none). See docs/CONFIGURATION.md to enable a local engine."
    elif b in _custom:
        out["available"] = out["ffmpeg"]
    elif b == "faster_whisper":
        try:
            import faster_whisper  # noqa: F401
            out["available"] = out["ffmpeg"]
        except ImportError:
            out["detail"] = "faster-whisper is not installed (pip install faster-whisper)."
    elif b == "whisper_cpp":
        ok_bin = bool(shutil.which(config.STT_WHISPER_CPP_BIN))
        ok_model = os.path.isfile(config.STT_MODEL)
        out["available"] = out["ffmpeg"] and ok_bin and ok_model
        if not ok_bin:
            out["detail"] = f"whisper.cpp binary '{config.STT_WHISPER_CPP_BIN}' not found."
        elif not ok_model:
            out["detail"] = f"whisper.cpp model file '{config.STT_MODEL}' not found."
    else:
        out["detail"] = f"Unknown STT backend '{b}'."
    if not out["ffmpeg"]:
        out["detail"] = (out["detail"] + " " if out["detail"] else "") + "ffmpeg/ffprobe are not installed (apt install ffmpeg)."
    return out


def sniff_audio(head: bytes) -> Optional[str]:
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"OggS":
        return "ogg"
    if head[4:8] == b"ftyp":
        return "m4a"
    return None


def probe_duration(path: str) -> float:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", path],
                           capture_output=True, timeout=30, check=False)
        info = json.loads(r.stdout or b"{}")
    except (subprocess.TimeoutExpired, ValueError, OSError):
        raise AudioInvalid("The file could not be read as audio.")
    if not any(s.get("codec_type") == "audio" for s in info.get("streams", [])):
        raise AudioInvalid("The file contains no audio stream.")
    try:
        return float(info["format"]["duration"])
    except (KeyError, ValueError, TypeError):
        raise AudioInvalid("The audio duration could not be determined.")


def to_wav16k(src: str, dst: str):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-ac", "1", "-ar", "16000", "-f", "wav", dst],
                       capture_output=True, timeout=600, check=False)
    if r.returncode != 0 or not os.path.exists(dst):
        raise AudioInvalid("The audio could not be decoded.")


def transcribe_file(path: str) -> Transcript:
    st = status()
    if not st["available"]:
        raise SttUnavailable(st["detail"] or "Speech-to-text is not available.")
    dur = probe_duration(path)
    if dur > config.INGEST_MAX_AUDIO_SECONDS:
        raise AudioInvalid(f"Audio is {dur:.0f} s long; the limit is {config.INGEST_MAX_AUDIO_SECONDS} s.")
    lang = config.STT_LANGUAGE
    with tempfile.TemporaryDirectory(prefix="cg_stt_") as td:
        wav = os.path.join(td, "in.wav")
        to_wav16k(path, wav)
        b = config.STT_BACKEND
        if b in _custom:
            res = _custom[b](wav, lang)
        elif b == "faster_whisper":
            from faster_whisper import WhisperModel
            model = WhisperModel(config.STT_MODEL, device="cpu", compute_type="int8", cpu_threads=config.STT_THREADS)
            try:
                segs, info = model.transcribe(wav, language=lang or None, vad_filter=True)
                res = {"text": " ".join(s.text.strip() for s in segs), "language": info.language}
            finally:
                del model  # release the model: nothing stays loaded between requests
        else:  # whisper_cpp
            out = os.path.join(td, "out")
            r = subprocess.run([config.STT_WHISPER_CPP_BIN, "-m", config.STT_MODEL, "-l", lang or "auto", "-t", str(config.STT_THREADS),
                                "-f", wav, "-otxt", "-of", out, "-np"], capture_output=True, timeout=3600, check=False)
            if r.returncode != 0 or not os.path.exists(out + ".txt"):
                raise SttUnavailable("whisper.cpp failed to transcribe the audio.")
            with open(out + ".txt", encoding="utf-8", errors="replace") as f:
                res = {"text": f.read().strip(), "language": lang}
    return Transcript(text=(res.get("text") or "").strip(), language=res.get("language") or lang, backend=b, model=config.STT_MODEL, duration_s=dur)
