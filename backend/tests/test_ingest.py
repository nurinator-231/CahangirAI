"""TXT / typed-text / audio ingestion: validation, encodings, idempotency, STT adapter."""
import shutil
import subprocess

import pytest

import app.config as config
from app.ingest import stt

AZ = "Sabah saat 10-da həkimə getməliyəm.\nCümə günü təqdimatı bitirməliyəm, 3 saat.\n"


def up(client, h, path, data, **params):
    return client.post(path, headers=dict(h, **{"Content-Type": "application/octet-stream"}), content=data, params=params)


def test_txt_utf8_and_idempotent(client, make_device):
    _, h = make_device("ing")
    r = up(client, h, "/api/ingest/txt", AZ.encode("utf-8"), filename="plan.txt")
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["text"].startswith("Sabah saat 10-da") and b["source"]["source_type"] == "txt" and b["duplicate"] is False
    again = up(client, h, "/api/ingest/txt", AZ.encode("utf-8"), filename="plan-copy.txt").json()
    assert again["duplicate"] is True and again["source"]["id"] == b["source"]["id"]


def test_txt_other_encodings(client, make_device):
    _, h = make_device("ing2")
    bom = up(client, h, "/api/ingest/txt", b"\xef\xbb\xbf" + AZ.encode("utf-8"), filename="bom.txt").json()
    assert bom["text"].startswith("Sabah"), "UTF-8 BOM removed"
    u16 = up(client, h, "/api/ingest/txt", b"\xff\xfe" + ("UTF16 " + AZ).encode("utf-16-le"), filename="u16.txt").json()
    assert u16["text"].startswith("UTF16 Sabah") and "həkimə" in u16["text"]
    # Windows-1254 (no "ə" in that code page; ş/ç/ğ/ı/ö/ü are)
    w = up(client, h, "/api/ingest/txt", "Şənbə".replace("ə", "e").encode("cp1254") + " görüş, çay, ağac, ılıq".encode("cp1254"), filename="w.txt").json()
    assert w["text"] == "Şenbe görüş, çay, ağac, ılıq"


def test_txt_rejections(client, make_device, monkeypatch):
    _, h = make_device("ing3")
    assert up(client, h, "/api/ingest/txt", b"\x00\x01\x02binary", filename="x.txt").status_code == 415
    assert up(client, h, "/api/ingest/txt", b"hello", filename="x.exe").status_code == 415
    assert up(client, h, "/api/ingest/txt", b"", filename="x.txt").status_code == 400
    monkeypatch.setattr(config, "INGEST_MAX_TXT_BYTES", 10)
    assert up(client, h, "/api/ingest/txt", b"a" * 11, filename="x.txt").status_code == 413
    assert client.post("/api/ingest/txt", content=b"hi").status_code == 401


def test_typed_text(client, make_device):
    _, h = make_device("ing4")
    r = client.post("/api/ingest/text", headers=h, json={"text": AZ})
    assert r.status_code == 200 and r.json()["source"]["source_type"] == "text"


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")


@pytest.fixture
def mp3(tmp_path):
    p = tmp_path / "tone.mp3"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-q:a", "9", str(p)], check=True)
    return p.read_bytes()


@needs_ffmpeg
def test_audio_unavailable_is_reported_not_faked(client, make_device, mp3, monkeypatch):
    _, h = make_device("aud")
    monkeypatch.setattr(config, "STT_BACKEND", "none")
    r = up(client, h, "/api/ingest/audio", mp3, filename="note.mp3")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "stt_unavailable"
    assert "disabled" in r.json()["detail"]["message"]
    assert client.get("/api/sources", headers=h, params={"q": "note"}).json() == []


@needs_ffmpeg
def test_audio_pipeline_with_local_backend(client, make_device, mp3, monkeypatch):
    _, h = make_device("aud2")
    seen = {}

    def fake_engine(wav_path, lang):
        import wave
        with wave.open(wav_path) as w:
            seen["rate"], seen["channels"] = w.getframerate(), w.getnchannels()
        return {"text": "Sabah saat 10-da həkimə getməliyəm.", "language": lang}

    stt.register_backend("test_engine", fake_engine)
    monkeypatch.setattr(config, "STT_BACKEND", "test_engine")
    r = up(client, h, "/api/ingest/audio", mp3, filename="note.mp3")
    assert r.status_code == 200, r.text
    b = r.json()
    assert seen == {"rate": 16000, "channels": 1}, "decoded to 16 kHz mono before transcription"
    assert b["text"].startswith("Sabah") and b["source"]["source_type"] == "mp3" and 1.5 < b["transcript"]["duration_s"] < 3
    # Not audio / corrupted audio / too long
    assert up(client, h, "/api/ingest/audio", b"ID3" + b"\x00" * 200, filename="bad.mp3").status_code == 415
    assert up(client, h, "/api/ingest/audio", b"hello world, not audio", filename="x.mp3").status_code == 415
    monkeypatch.setattr(config, "INGEST_MAX_AUDIO_SECONDS", 1)
    r = up(client, h, "/api/ingest/audio", mp3, filename="long.mp3")
    assert r.status_code == 415 and "limit" in r.json()["detail"]["message"]
    # Engine returns nothing -> reported as no speech
    stt.register_backend("silent", lambda w, l: {"text": ""})
    monkeypatch.setattr(config, "STT_BACKEND", "silent")
    monkeypatch.setattr(config, "INGEST_MAX_AUDIO_SECONDS", 1800)
    assert up(client, h, "/api/ingest/audio", mp3, filename="s.mp3").status_code == 422


def test_stt_status_explains_missing_dependencies(client, make_device, monkeypatch):
    _, h = make_device("aud3")
    monkeypatch.setattr(config, "STT_BACKEND", "whisper_cpp")
    monkeypatch.setattr(config, "STT_WHISPER_CPP_BIN", "definitely-not-installed-bin")
    s = client.get("/api/ingest/stt", headers=h).json()
    assert s["available"] is False and "not found" in s["detail"]


def test_text_read_on_device_keeps_file_provenance(client, make_device):
    _, h = make_device("ing5")
    r = client.post("/api/ingest/text", headers=h, json={"text": AZ, "kind": "txt", "filename": "../../etc/plan.txt"}).json()
    assert r["source"]["source_type"] == "txt" and r["source"]["external_ref"] == "file:plan.txt", "path components stripped"
