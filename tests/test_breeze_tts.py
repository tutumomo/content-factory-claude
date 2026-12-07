"""BreezeTTS 2 toolchain tests: voice design, text-to-speech/cloning payload rules,
designed voice library API, episode-level voice anchoring, and UI key alignment.

Run:  .venv/bin/python -m pytest tests/test_breeze_tts.py -q
"""
from __future__ import annotations

import base64
import io
import wave
from pathlib import Path

import httpx
import pytest

from app import media, sources, store

from .conftest import set_settings


def _tiny_wav(seconds: float = 0.25, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    n = int(rate * seconds)
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * n)
    return buf.getvalue()


class _Resp:
    def __init__(self, status_code: int = 200, payload=None, content: bytes = b""):
        self.status_code = status_code
        self._payload = payload
        self.content = content
        self.text = content.decode("utf-8", "replace")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=httpx.Request("GET", "http://x"), response=None)


class _FakeHttpx:
    HTTPError = httpx.HTTPError

    def __init__(self, get=None, post=None):
        self._get, self._post = get, post

    def get(self, *a, **kw):
        return self._get(*a, **kw)

    def post(self, *a, **kw):
        return self._post(*a, **kw)


@pytest.fixture(autouse=True)
def _clean_settings_and_voices():
    before = store.get_settings()
    yield
    store.save_settings(before)
    d = media.voices_dir()
    if d.exists():
        for p in d.glob("*"):
            p.unlink(missing_ok=True)


# ---------- payload rules (_tts_body) ----------

def test_breeze_vdes_omits_voice_language_and_emotion_options():
    """VoiceDesign mode must never send leftover voice_dir names or unsupported emotion/language options."""
    cfg = {
        **store.DEFAULT_SETTINGS["tts"],
        "model": "breeze-tts",
        "voice": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天",
        "voice_ref": "",
        "reference_text": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天",
        "instruct": "溫暖沉穩的中文科技男主播",
        "language": "chinese",
        "convert_simplified": True,
        "breeze_guidance_scale": 1.5,
        "breeze_temperature": 0.8,
        "breeze_depth_temperature": 0.85,
        "breeze_top_k": 40,
        "breeze_top_p": 0.95,
        "breeze_seed": 42,
        "breeze_max_tokens": 1200,
    }
    body = media._tts_body(cfg, "臺灣的軟體發展", emotion="興奮")
    assert body["model"] == "breeze-tts"
    assert body["input"] == "台湾的软体发展"
    assert "voice" not in body
    assert "voice_ref" not in body
    assert "reference_text" not in body
    opts = body["options"]
    assert "language" not in opts
    assert "emotion" not in opts
    assert "emotion_alpha" not in opts
    assert opts["instruct"] == "溫暖沉穩的中文科技男主播，語氣：興奮"
    assert opts["guidance_scale"] == "1.5"
    assert opts["temperature"] == "0.8"
    assert opts["depth_temperature"] == "0.85"
    assert opts["top_k"] == "40"
    assert opts["top_p"] == "0.95"
    assert opts["seed"] == "42"
    assert opts["max_tokens"] == "1200"


def test_breeze_clone_sends_voice_reference_text_and_instruct():
    """breeze-tts-clone sends library voice + reference_text + instruct, never emotion/language."""
    cfg = {
        **store.DEFAULT_SETTINGS["tts"],
        "model": "breeze-tts-clone",
        "voice": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天",
        "voice_ref": "",
        "reference_text": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天",
        "instruct": "自然清楚的節目語氣",
        "emotion": "沉穩",
        "breeze_seed": -1,
    }
    body = media._tts_body(cfg, "歡迎收看今天的節目")
    assert body["model"] == "breeze-tts-clone"
    assert body["voice"] == "我相信很多听友听到这首歌应该是在96年90年代的那个夏天"
    assert body["reference_text"] == "我相信很多听友听到这首歌应该是在96年90年代的那个夏天"
    assert "voice_ref" not in body
    opts = body["options"]
    assert "emotion" not in opts
    assert "emotion_alpha" not in opts
    assert "language" not in opts
    assert opts["instruct"] == "自然清楚的節目語氣，語氣：沉穩"
    assert opts["seed"] == "-1"


def test_breeze_with_explicit_voice_ref_omits_voice():
    """Explicit voice_ref on breeze-tts switches to reference cloning and drops voice to avoid conflicts."""
    cfg = {
        **store.DEFAULT_SETTINGS["tts"],
        "model": "breeze-tts",
        "voice": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天",
        "voice_ref": "/tmp/designed.wav",
        "reference_text": "這是一段設計好的參考音檔",
        "instruct": "語速平穩",
        "convert_simplified": False,
    }
    body = media._tts_body(cfg, "開始測試")
    assert body["voice_ref"] == "/tmp/designed.wav"
    assert body["reference_text"] == "這是一段設計好的參考音檔"
    assert "voice" not in body
    assert body["options"]["instruct"] == "語速平穩"


# ---------- discovery & health ----------

def test_voices_proxy_returns_design_kind_for_breeze_vdes(client, monkeypatch):
    def fake_get(url, **kw):
        assert url.endswith("/v1/models")
        return _Resp(payload={"data": [{"id": "breeze-tts", "family": "breeze_tts", "task": "vdes"}]})

    monkeypatch.setattr(media, "httpx", _FakeHttpx(get=fake_get))
    body = client.get("/api/tts/voices?model=breeze-tts").json()
    assert body["kind"] == "design"
    assert body["family"] == "breeze_tts"
    assert body["task"] == "vdes"
    assert body["voices"] == []
    assert body["error"] is None


def test_tts_health_reports_breeze_family_and_missing_reference_text(client, monkeypatch):
    def fake_get(url, **kw):
        return _Resp(payload={"data": [
            {"id": "breeze-tts", "family": "breeze_tts", "task": "vdes"},
            {"id": "breeze-tts-clone", "family": "breeze_tts", "task": "clon"},
        ]})

    monkeypatch.setattr(media, "httpx", _FakeHttpx(get=fake_get))
    set_settings(client, tts={
        "model": "breeze-tts-clone",
        "voice": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天",
        "voice_ref": "",
        "reference_text": "",
    })
    h = media.tts_health()
    assert h["ok"] is True
    assert h["family"] == "breeze_tts"
    assert h["needs_voice_ref"] is False
    assert h["reference_text_missing"] is True
    assert "reference_text" in h["detail"]

    set_settings(client, tts={"reference_text": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天"})
    h2 = media.tts_health()
    assert h2["reference_text_missing"] is False
    assert h2["detail"] == "就緒"


# ---------- voice design & designed library API ----------

def test_design_endpoint_preview_save_list_audio_delete(client, monkeypatch):
    wav = _tiny_wav(0.3)
    seen_bodies = []

    def fake_get(url, **kw):
        return _Resp(payload={"data": [
            {"id": "index-tts2.5", "family": "index_tts2", "task": "clon"},
            {"id": "breeze-tts", "family": "breeze_tts", "task": "vdes"},
        ]})

    def fake_post(url, **kw):
        seen_bodies.append(kw.get("json") or {})
        return _Resp(status_code=200, content=wav)

    monkeypatch.setattr(media, "httpx", _FakeHttpx(get=fake_get, post=fake_post))
    # Even when current tts.model is index-tts2.5 with a voice set, design picks breeze-tts and sends no voice.
    set_settings(client, tts={"model": "index-tts2.5", "voice": "speaker-a"})

    # 1) Preview as JSON
    r = client.post("/api/tts/design", json={
        "instruct": "溫暖沉穩的中文科技男主播",
        "text": "歡迎來到今天的節目。",
        "response_format": "json",
    })
    assert r.status_code == 200
    j = r.json()
    assert j["model"] == "breeze-tts"
    assert j["duration_s"] == 0.3
    assert j["reference_text"] == "欢迎来到今天的节目。"
    assert base64.b64decode(j["audio_base64"]).startswith(b"RIFF")
    assert seen_bodies[-1]["model"] == "breeze-tts"
    assert "voice" not in seen_bodies[-1]
    assert "voice_ref" not in seen_bodies[-1]

    # 2) Preview as raw WAV
    r_wav = client.post("/api/tts/design", json={
        "instruct": "知性女旁白",
        "text": "試聽一句",
    })
    assert r_wav.status_code == 200
    assert r_wav.headers["content-type"].startswith("audio/wav")
    assert r_wav.content == wav
    assert r_wav.headers["x-tts-model"] == "breeze-tts"

    # 3) Save the previewed clip into data/voices/
    r_save = client.post("/api/tts/designed", json={
        "name": "沉穩科技男聲",
        "audio_base64": j["audio_base64"],
        "instruct": j["instruct"],
        "reference_text": j["reference_text"],
        "model": j["model"],
        "params": j["params"],
    })
    assert r_save.status_code == 200
    rec = r_save.json()
    vid = rec["id"]
    assert rec["name"] == "沉穩科技男聲"
    assert Path(rec["wav_path"]).exists()

    # 4) List saved voices
    listed = client.get("/api/tts/designed").json()["items"]
    assert len(listed) == 1
    assert listed[0]["id"] == vid
    assert listed[0]["reference_text"] == "欢迎来到今天的节目。"

    # 5) Fetch WAV audio
    aud = client.get(f"/api/tts/designed/{vid}/audio")
    assert aud.status_code == 200
    assert aud.content == wav

    # 6) Delete saved voice
    dele = client.delete(f"/api/tts/designed/{vid}")
    assert dele.status_code == 200
    assert dele.json()["ok"] is True
    assert client.get("/api/tts/designed").json()["items"] == []
    assert client.get(f"/api/tts/designed/{vid}/audio").status_code == 404


def test_designed_voice_rejects_bad_id(client):
    assert client.delete("/api/tts/designed/..%2Fevil").status_code in (400, 404)
    assert client.get("/api/tts/designed/nonexistent-id/audio").status_code == 404


# ---------- episode-level voice anchoring in Narrator ----------

def test_narrator_anchors_first_chunk_for_breeze_voice_design(client, monkeypatch, tmp_path):
    """Chunk 0 designs the voice from instruct; chunk 1+ lock onto chunk 0 WAV + transcript."""
    wav = _tiny_wav(0.2)
    sent_requests: list[dict] = []

    def fake_post(url, **kw):
        sent_requests.append(kw.get("json") or {})
        return _Resp(status_code=200, content=wav)

    monkeypatch.setattr(media, "_post_busy_retry", fake_post)
    monkeypatch.setitem(media.TTS_SOURCES, "audiocpp", media.tts)

    set_settings(client, tts={
        "model": "breeze-tts",
        "voice": "我相信很多听友听到这首歌应该是在96年90年代的那个夏天",
        "voice_ref": "",
        "reference_text": "",
        "instruct": "沉穩中文男旁白",
        "breeze_anchor_voice": True,
        "convert_simplified": True,
    })
    plan = sources.Plan({"voice": ["audiocpp"]}, {"voice": {"audiocpp": {"ok": True}}})
    br = sources.Breaker()
    logs: list[str] = []
    nar = sources.Narrator(plan, br, lambda eid, msg: logs.append(msg), "ep-breeze")

    p0 = tmp_path / "s00_00.wav"
    p1 = tmp_path / "s01_00.wav"
    nar.say("第一段臺灣軟體測試", p0)
    nar.say("第二段延續同樣聲線", p1)

    assert len(sent_requests) == 2
    # Chunk 0: pure voice design (no voice / no voice_ref / no reference_text)
    assert "voice" not in sent_requests[0]
    assert "voice_ref" not in sent_requests[0]
    assert "reference_text" not in sent_requests[0]
    # Chunk 1: anchored to chunk 0's WAV + simplified transcript, keeping instruct
    assert sent_requests[1]["voice_ref"] == str(p0.resolve())
    assert sent_requests[1]["reference_text"] == "第一段台湾软体测试"
    assert sent_requests[1]["options"]["instruct"] == "沉穩中文男旁白"
    assert any("已鎖定首段音色" in m for m in logs)


def test_breeze_ui_and_store_keys_match():
    """Every BreezeTTS 2 field in store.DEFAULT_SETTINGS['tts'] must be wired in static/modals.js."""
    js = (store.ROOT / "static" / "modals.js").read_text(encoding="utf-8")
    for key in (
        "reference_text",
        "breeze_anchor_voice",
        "breeze_guidance_scale",
        "breeze_temperature",
        "breeze_depth_temperature",
        "breeze_top_k",
        "breeze_top_p",
        "breeze_seed",
        "breeze_max_tokens",
    ):
        assert key in store.DEFAULT_SETTINGS["tts"]
        assert f'id="t-{key}"' in js
    assert "/api/tts/design" in js
    assert "/api/tts/designed" in js
