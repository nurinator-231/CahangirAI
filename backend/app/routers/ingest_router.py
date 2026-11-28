"""Ingestion of TXT files, typed text and audio (MP3/WAV/OGG/M4A) into `sources`.

The server validates, normalizes, transcribes (audio, locally) and stores the source
with its content hash, so the same file uploaded twice returns the same source. It does
NOT interpret the text: the devices run the shared planner's ingestText() on it (one
natural-language engine for every input) and create proposals the user confirms.

Uploads are sent as the raw request body (Content-Type: application/octet-stream) with
the file name in the query string: no multipart parser is needed on the server.
"""
import hashlib
import os
import tempfile
import unicodedata
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import config
from app.auth import verify_device_token
from app.database import get_db
from app.ingest import stt
from app.sync_engine import get_row, server_write

router = APIRouter(prefix="/api/ingest", tags=["Ingestion (TXT, audio)"])


async def _read_limited(request: Request, limit: int) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(status_code=413, detail={"error": "too_large", "message": f"File larger than {limit // 1024} KB."})
    if not buf:
        raise HTTPException(status_code=400, detail={"error": "empty", "message": "The file is empty."})
    return bytes(buf)


def decode_text(raw: bytes) -> str:
    """UTF-8 (with/without BOM), UTF-16 (BOM), then Windows-1254 (Turkish/Azerbaijani
    Latin) as a last resort. Binary data is refused."""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        if b"\x00" in raw[:4096]:
            raise HTTPException(status_code=415, detail={"error": "binary", "message": "This is not a text file."})
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1254", errors="strict") if _plausible_cp1254(raw) else None
            if text is None:
                raise HTTPException(status_code=415, detail={"error": "encoding", "message": "Unknown text encoding; save the file as UTF-8."})
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    ctrl = sum(1 for ch in text if unicodedata.category(ch) == "Cc" and ch not in "\n\t")
    if ctrl > max(5, len(text) // 50):
        raise HTTPException(status_code=415, detail={"error": "binary", "message": "This is not a text file."})
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc").strip()


def _plausible_cp1254(raw: bytes) -> bool:
    try:
        raw.decode("cp1254")
        return True
    except UnicodeDecodeError:
        return False


def _store(source_type: str, title: str, text: str, detail: str, device_id: str, external_ref: str = ""):
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()
    sid = "src_" + source_type + "_" + h[:16]
    with get_db() as conn:
        existing = get_row(conn, "sources", sid)
        if existing and not existing["deleted"]:
            return existing, True
        row = server_write(conn, "sources", {"id": sid, "source_type": source_type, "external_ref": external_ref, "title": title[:500],
                                             "content_hash": h, "content": text[:100000], "status": "received", "detail": detail[:2000]}, device_id)
    return row, False


class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=100000)
    title: str = Field("", max_length=500)
    # "txt" when the text is the content of a file the device read itself (Android
    # WebView reads the picked file locally); keeps the file as the traceable source.
    kind: str = Field("text", pattern="^(text|txt)$")
    filename: str = Field("", max_length=255)


@router.post("/text")
def ingest_text(req: TextIn, device_id: str = Depends(verify_device_token)):
    text = decode_text(req.text.encode("utf-8"))
    if req.kind == "txt":
        name = os.path.basename(req.filename or req.title or "upload.txt")
        row, dup = _store("txt", name, text, "file read on device", device_id, "file:" + name)
    else:
        row, dup = _store("text", req.title or text[:60], text, "typed text", device_id)
    return {"source": row, "duplicate": dup, "text": row["content"], "truncated": len(text) > 100000}


@router.post("/txt")
async def ingest_txt(request: Request, filename: str = Query("upload.txt", max_length=255), device_id: str = Depends(verify_device_token)):
    if not filename.lower().endswith((".txt", ".text", ".md")):
        raise HTTPException(status_code=415, detail={"error": "type", "message": "Only .txt files are accepted."})
    raw = await _read_limited(request, config.INGEST_MAX_TXT_BYTES)
    text = decode_text(raw)
    if not text:
        raise HTTPException(status_code=400, detail={"error": "empty", "message": "The file contains no text."})
    row, dup = _store("txt", os.path.basename(filename), text, f"{len(raw)} bytes", device_id, "file:" + os.path.basename(filename))
    return {"source": row, "duplicate": dup, "text": row["content"], "truncated": len(text) > 100000}


@router.get("/stt")
def stt_status(device_id: str = Depends(verify_device_token)):
    return stt.status()


@router.post("/audio")
async def ingest_audio(request: Request, filename: str = Query("audio.mp3", max_length=255), device_id: str = Depends(verify_device_token)):
    st = stt.status()
    if not st["available"]:
        # Checked before reading the upload, and nothing is stored: transcription is
        # never pretended to have happened.
        raise HTTPException(status_code=503, detail={"error": "stt_unavailable", "message": st["detail"], "backend": st["backend"]})
    raw = await _read_limited(request, config.INGEST_MAX_AUDIO_BYTES)
    kind = stt.sniff_audio(raw[:16])
    if not kind:
        raise HTTPException(status_code=415, detail={"error": "not_audio", "message": "Not an MP3/WAV/OGG/M4A file."})
    with tempfile.TemporaryDirectory(prefix="cg_audio_") as td:
        path = os.path.join(td, "in." + kind)
        with open(path, "wb") as f:
            f.write(raw)
        try:
            tr = stt.transcribe_file(path)
        except stt.AudioInvalid as e:
            raise HTTPException(status_code=415, detail={"error": "invalid_audio", "message": str(e)})
        except stt.SttUnavailable as e:
            raise HTTPException(status_code=503, detail={"error": "stt_failed", "message": str(e)})
    if not tr.text:
        raise HTTPException(status_code=422, detail={"error": "no_speech", "message": "No speech was recognised in the audio."})
    row, dup = _store("mp3", os.path.basename(filename), tr.text, f"{tr.backend}:{tr.model}, {tr.duration_s:.0f} s, lang {tr.language}", device_id,
                      "audio:" + hashlib.sha256(raw).hexdigest()[:16])
    return {"source": row, "duplicate": dup, "text": tr.text, "transcript": {"backend": tr.backend, "model": tr.model, "language": tr.language, "duration_s": tr.duration_s}}


@router.post("/sources/{source_id}/status")
def set_source_status(source_id: str, status: str = Query(..., pattern="^(received|parsed|failed)$"), detail: Optional[str] = Query(None, max_length=2000),
                      device_id: str = Depends(verify_device_token)):
    with get_db() as conn:
        if not get_row(conn, "sources", source_id):
            raise HTTPException(status_code=404, detail="Unknown source")
        upd = {"id": source_id, "status": status}
        if detail is not None:
            upd["detail"] = detail
        return server_write(conn, "sources", upd, device_id, partial=True)
