"""Narration (audio.cpp TTS + forced alignment), subtitles and ffmpeg assembly, with measured checks."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import time
import wave
from pathlib import Path

import httpx

from . import store

PUNCT = "，。！？；：、,.!?;:…—「」『』（）()\"'"
_CC = None  # lazily built OpenCC converter (tw2s); False when the package is missing


class MediaError(RuntimeError):
    pass


def run(cmd: list[str], timeout: int = 1800) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise MediaError(f"{cmd[0]} 失敗：{r.stderr[-600:]}")
    return r.stdout + r.stderr


def _post_busy_retry(url: str, wait_total: float = 900, **kw) -> httpx.Response:
    """audio.cpp answers 503 server_busy while another client holds its single model slot; wait and retry."""
    import time
    deadline = time.time() + wait_total
    delay = 3.0
    while True:
        r = httpx.post(url, **kw)
        if r.status_code != 503 or time.time() > deadline:
            return r
        time.sleep(delay)
        delay = min(delay * 1.5, 30)
        for v in (kw.get("files") or {}).values():  # rewind uploaded file handles
            if hasattr(v[1], "seek"):
                v[1].seek(0)


def is_breeze_model(model: str, family: str = "") -> bool:
    """True when the model belongs to audio.cpp's BreezeTTS 2 family (`breeze_tts`)."""
    if (family or "").strip().lower() == "breeze_tts":
        return True
    return "breeze" in (model or "").strip().lower()


def is_voice_design_model(model: str, task: str = "") -> bool:
    """True for instruction-driven voice-design models (`task=vdes`) that don't take a reference voice."""
    t = (task or "").strip().lower()
    if t == "vdes":
        return True
    if t in ("clon", "tts"):
        return False
    m = (model or "").strip().lower()
    if any(tok in m for tok in ("voicedesign", "voicegen", "vdesign", "vdes")):
        return True
    # audio.cpp's catalog registers BreezeTTS 2 VoiceDesign as `breeze-tts` and Clone as `breeze-tts-clone`.
    if "breeze" in m and "clon" not in m:
        return True
    return False


def tts_input_text(cfg: dict, text: str) -> str:
    """Apply the 繁轉簡 toggle using the exact same rule as `_tts_body`."""
    if cfg.get("convert_simplified", True) and str(cfg.get("language", "")).lower() in ("chinese", "中文", "zh"):
        return to_simplified(text)
    return text


def has_reference_voice(cfg: dict) -> bool:
    """True when a clon model would get a reference voice (library name, file path, or builtin voice)."""
    if (cfg.get("ref_voice") or "").strip() or (cfg.get("voice_ref") or "").strip():
        return True
    return bool((cfg.get("voice") or "").strip())


def tts_health(timeout: float = 5) -> dict:
    cfg = store.get_settings()["tts"]
    out = {"ok": False, "models": [], "model": cfg["model"], "family": "", "task": "",
           "needs_voice_ref": False, "reference_text_missing": False, "detail": ""}
    try:
        r = httpx.get(cfg["base_url"].rstrip("/") + "/v1/models", timeout=timeout)
        r.raise_for_status()
        rows = r.json().get("data", [])
    except httpx.HTTPError as e:
        out["detail"] = f"audio.cpp 伺服器連不上：{e}（請先執行 audiocpp-webui 或啟動 audiocpp_server）"
        return out
    out["models"] = [m.get("id") for m in rows]
    out["ok"] = cfg["model"] in out["models"]
    row = next((m for m in rows if m.get("id") == cfg["model"]), {})
    out["family"] = (row.get("family") or "").strip()
    out["task"] = (row.get("task") or "").strip()
    # index-tts2.5 / qwen3 Base / breeze-tts-clone answer task=clon: without a reference voice the
    # server fails (or falls back to unconditioned design on Breeze) so flag it before render starts.
    out["needs_voice_ref"] = out["task"] == "clon" and not has_reference_voice(cfg)
    breeze = is_breeze_model(cfg["model"], out["family"])
    has_ref_audio = bool((cfg.get("voice_ref") or "").strip()) or (out["task"] == "clon" and has_reference_voice(cfg))
    out["reference_text_missing"] = breeze and has_ref_audio and not (cfg.get("reference_text") or "").strip()
    if not out["ok"]:
        out["detail"] = f"伺服器上沒有 {cfg['model']}"
    elif out["needs_voice_ref"]:
        out["detail"] = f"{cfg['model']} 是聲音複製模型，但沒有設定參考聲音；配音會失敗並降級成備援聲音。請到系統設定的「參考聲音」挑一個。"
    elif out["reference_text_missing"]:
        out["detail"] = f"就緒（提醒：BreezeTTS 2 聲音複製需要參考音檔逐字稿，若伺服器 prompt_text 未填，請在設定頁補填 reference_text）"
    else:
        out["detail"] = "就緒"
    return out


VOICE_TASKS = {"tts", "clon", "vdes"}  # audio.cpp task tokens that produce narration
BUILTIN_VOICES = ("vivian", "serena", "uncle_fu", "dylan", "eric", "ryan", "aiden", "ono_anna", "sohee")


def list_models(base_url: str | None = None) -> dict:
    """Every model the audio.cpp server has registered, split into voice-capable and the rest.

    `voices` is the server-side reference library (voice_dir WAVs + presets), which is what
    the settings page offers as 參考音色; `builtin` are the model's own speaker names.
    """
    cfg = store.get_settings()["tts"]
    base = (base_url or cfg["base_url"]).rstrip("/")
    out = {"base_url": base, "models": [], "other": [], "current": cfg["model"],
           "voices": [], "builtin": list(BUILTIN_VOICES), "ok": False, "detail": ""}
    try:
        r = httpx.get(base + "/v1/models", timeout=5)
        r.raise_for_status()
        rows = r.json().get("data", [])
    except httpx.HTTPError as e:
        out["detail"] = f"audio.cpp 伺服器連不上：{e}"
        return out
    for m in rows:
        item = {"id": m.get("id"), "family": m.get("family") or "", "task": m.get("task") or "",
                "loaded": bool(m.get("loaded"))}
        (out["models"] if item["task"] in VOICE_TASKS else out["other"]).append(item)
    out["ok"] = bool(out["models"])
    out["detail"] = f"{len(out['models'])} 個語音模型" if out["ok"] else "伺服器上沒有語音模型"
    try:
        vr = httpx.get(base + "/v1/audio/voices", params={"model": cfg["model"]}, timeout=5)
        if vr.status_code == 200:
            out["voices"] = [v for v in vr.json().get("voices", []) if v not in BUILTIN_VOICES]
    except httpx.HTTPError:
        pass
    return out


def _model_info(base: str, model: str, timeout: float = 8) -> dict:
    try:
        r = httpx.get(base + "/v1/models", timeout=timeout)
        r.raise_for_status()
        for m in r.json().get("data", []):
            if m.get("id") == model:
                return {
                    "id": m.get("id") or model,
                    "family": (m.get("family") or "").strip(),
                    "task": (m.get("task") or "").strip(),
                    "mode": (m.get("mode") or "").strip(),
                    "loaded": bool(m.get("loaded")),
                }
    except (httpx.HTTPError, ValueError):
        return {}
    return {}


def _model_task(base: str, model: str, timeout: float = 8) -> str:
    return (_model_info(base, model, timeout=timeout).get("task") or "").strip()


def list_voices(base_url: str | None = None, model: str | None = None) -> dict:
    """Voices for the settings dropdown, shaped by the model's task.

    audio.cpp answers the same voice_dir library for every model id (measured 2026-11-22), so the
    builtin-vs-library-vs-design split is made here:
      - task=vdes -> voice design (no reference voice required; driven by `instruct`)
      - qwen3 …-customvoice (not clon) -> the model's builtin speaker names
      - task=clon or anything else -> the reference library (the only list the server can resolve)
    A human-readable `error` is returned when the server is down or the library is empty, so the UI
    never shows a blank unexplained select.
    """
    cfg = store.get_settings()["tts"]
    base = (base_url or cfg["base_url"]).rstrip("/")
    mdl = (model or cfg["model"]).strip()
    info = _model_info(base, mdl)
    task = info.get("task") or ""
    family = info.get("family") or ("breeze_tts" if is_breeze_model(mdl) else "")
    builtin = task != "clon" and "customvoice" in mdl
    design = task == "vdes"
    kind = "builtin" if builtin else ("design" if design else "library")
    out: dict = {"base_url": base, "model": mdl, "family": family, "task": task,
                 "kind": kind, "voices": [], "error": None}
    if builtin:
        out["voices"] = list(BUILTIN_VOICES)
        return out
    if design:
        return out
    try:
        r = httpx.get(base + "/v1/audio/voices", params={"model": mdl}, timeout=8)
        r.raise_for_status()
        raw = r.json().get("voices", [])
    except (httpx.HTTPError, ValueError) as e:
        out["error"] = f"audio.cpp 聲音清單讀不到：{e}"
        return out
    out["voices"] = [v for v in raw if isinstance(v, str) and v and v not in BUILTIN_VOICES]
    if not out["voices"]:
        out["error"] = f"audio.cpp 沒有回傳任何參考聲音（{mdl} 的 voice_dir 是空的？）"
    return out


def _breeze_options(cfg: dict) -> dict:
    """Validated BreezeTTS 2 sampling/generation options per audio.cpp model_specs/breeze_tts.json."""
    opts: dict = {}

    def _num(key: str, cast):
        v = cfg.get(key)
        if v is None or v == "":
            return None
        try:
            return cast(v)
        except (TypeError, ValueError):
            return None

    gs = _num("breeze_guidance_scale", float)
    if gs is not None and gs >= 0.0:
        opts["guidance_scale"] = f"{gs:g}"
    temp = _num("breeze_temperature", float)
    if temp is not None and temp > 0.0:
        opts["temperature"] = f"{temp:g}"
    dtemp = _num("breeze_depth_temperature", float)
    if dtemp is not None and dtemp > 0.0:
        opts["depth_temperature"] = f"{dtemp:g}"
    top_k = _num("breeze_top_k", int)
    if top_k is not None:
        opts["top_k"] = str(top_k)
    top_p = _num("breeze_top_p", float)
    if top_p is not None and top_p > 0.0:
        opts["top_p"] = f"{top_p:g}"
    seed = _num("breeze_seed", int)
    if seed is not None and seed >= -1:
        # audio.cpp resolves seed="-1" to a fresh random seed; >=0 is deterministic uint64.
        opts["seed"] = str(seed)
    max_tok = _num("breeze_max_tokens", int)
    if max_tok is not None and max_tok >= 1:
        opts["max_tokens"] = str(max_tok)
    return opts


def _tts_body(cfg: dict, text: str, emotion: str = "") -> dict:
    """Request body for /v1/audio/speech; shared by narration, voice design, and the settings test.

    The 繁轉簡 toggle is applied here so every path goes through the exact same conversion.
    BreezeTTS 2 (`family=breeze_tts`) validates options strictly against `breeze_tts.json`:
      - accepts `instruct`, `reference_text`, `guidance_scale`, `temperature`, `depth_temperature`,
        `top_k`, `top_p`, `seed`, `max_tokens` (and rejects unknown keys like `language`, `emotion`,
        `emotion_alpha`, `x_vector_only_mode`);
      - pure voice design (`vdes` without `voice_ref`) must omit `voice` so a leftover voice_dir
        name does not silently switch BreezeTTS 2 into cloning mode and fail on missing reference_text;
      - voice cloning (`voice_ref` or `clon` model + `voice`) sends `reference_text` when configured.
    """
    text = tts_input_text(cfg, text)
    model = cfg["model"]
    qwen = model.startswith("qwen3")
    breeze = is_breeze_model(model, str(cfg.get("_family") or ""))
    task = str(cfg.get("_task") or "").strip()
    design_model = is_voice_design_model(model, task)
    opts: dict = {}
    if qwen and str(cfg.get("language") or "").strip():
        # qwen3 needs the language hint. IndexTTS2.5 also *declares* a `language` param, but it
        # reads the value aloud at the start of every chunk (measured 2026-11-22: sending
        # "chinese" made ASR hear "柴尼是第一段旁白…"), and BreezeTTS 2 rejects `language` outright.
        # The 繁轉簡 check above still keys off cfg["language"], independent of the wire payload.
        opts["language"] = cfg["language"]
    if (cfg.get("instruct") or "").strip():
        opts["instruct"] = str(cfg["instruct"]).strip()
    emo = (emotion or "").strip() or (cfg.get("emotion") or "").strip()
    if emo:
        if qwen or breeze or design_model:
            # Instruction-conditioned models take free-text `instruct` and reject `emotion`/`emotion_alpha`.
            opts["instruct"] = "，".join(x for x in (opts.get("instruct"), f"語氣：{emo}") if x)
        else:
            opts["emotion"] = emo
            opts["emotion_alpha"] = float(cfg.get("emotion_alpha") or 1.0)
    if breeze:
        opts.update(_breeze_options(cfg))

    body: dict = {"model": model, "input": text}
    # `voice` is the one field the settings UI writes; `ref_voice` is the deprecated field from
    # PR #4 and only seeds `voice` when that is empty (store.get_settings does the same).
    voice = (cfg.get("voice") or "").strip() or (cfg.get("ref_voice") or "").strip()
    voice_ref = (cfg.get("voice_ref") or "").strip()
    ref_text = (cfg.get("reference_text") or "").strip()
    if ref_text:
        ref_text = tts_input_text(cfg, ref_text)
    library_voice = bool(voice) and voice not in BUILTIN_VOICES
    design_only = bool(cfg.get("_design_only")) or (design_model and not voice_ref)

    if design_only:
        # Pure voice design: omit voice/voice_ref/reference_text so audio.cpp runs instruction-only vdes.
        pass
    elif voice_ref:
        body["voice_ref"] = voice_ref
        if ref_text:
            body["reference_text"] = ref_text
        if not breeze and voice and (qwen or library_voice):
            # Preserve legacy non-breeze behavior; audio.cpp warns against mixing voice + voice_ref on Breeze.
            body["voice"] = voice
            if library_voice and qwen:
                opts["x_vector_only_mode"] = True
    elif voice and (qwen or library_voice):
        # audio.cpp resolves `voice` against its reference library first; measured working with
        # model=index-tts2.5 and breeze-tts-clone (with reference_text).
        body["voice"] = voice
        if library_voice and qwen:
            # voice_dir recordings carry no transcript, so ask Qwen3 for the speaker-embedding
            # clone instead of ICL (which would demand reference_text).
            opts["x_vector_only_mode"] = True
        if ref_text:
            body["reference_text"] = ref_text

    if opts:
        body["options"] = opts
    return body


def test_tts(text: str = "這是參考聲音測試", emotion: str = "", cfg: dict | None = None) -> bytes:
    """Synthesise one short line with the current (or given) settings; returns WAV bytes.

    Raises MediaError carrying audio.cpp's own message so the settings page can show it verbatim.
    """
    cur = {**store.get_settings()["tts"], **(cfg or {})}
    body = _tts_body(cur, text, emotion)
    try:
        r = httpx.post(cur["base_url"].rstrip("/") + "/v1/audio/speech", json=body, timeout=180)
    except httpx.HTTPError as e:
        raise MediaError(f"TTS 連線失敗：{e}") from e
    if r.status_code != 200 or not r.content.startswith(b"RIFF"):
        raise MediaError(f"audio.cpp HTTP {r.status_code}：{r.text[:400]}")
    return r.content


# ---------- BreezeTTS 2 Voice Design & project voice library ----------

DEFAULT_DESIGN_SAMPLE = "歡迎來到今天的節目，接下來我們用幾分鐘把重點一次講清楚。"
_SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]+$")


def voices_dir() -> Path:
    """Project-local directory for voices designed with BreezeTTS 2 (isolated under CF_DATA in tests)."""
    return store.DATA / "voices"


def _wav_info_bytes(data: bytes) -> tuple[float, int]:
    if not data.startswith(b"RIFF"):
        raise MediaError("音檔不是有效的 WAV 格式")
    try:
        with wave.open(io.BytesIO(data)) as w:
            rate = w.getframerate() or 24000
            dur = w.getnframes() / float(rate)
            return round(dur, 2), rate
    except wave.Error as e:
        raise MediaError(f"WAV 格式損毀：{e}") from e


def find_voice_design_model(base_url: str | None = None) -> str:
    """Pick the best available voice-design model on the audio.cpp server (prefers BreezeTTS 2)."""
    cfg = store.get_settings()["tts"]
    base = (base_url or cfg["base_url"]).rstrip("/")
    cur = (cfg.get("model") or "").strip()
    try:
        r = httpx.get(base + "/v1/models", timeout=5)
        r.raise_for_status()
        rows = r.json().get("data", [])
    except (httpx.HTTPError, ValueError):
        return cur if is_breeze_model(cur) and is_voice_design_model(cur) else "breeze-tts"
    # 1) BreezeTTS 2 with task=vdes (ideal: official voice design entry)
    for m in rows:
        if (m.get("family") or "") == "breeze_tts" and (m.get("task") or "") == "vdes":
            return m["id"]
    # 2) Any BreezeTTS 2 model (tts/clon also support instruction-conditioned voice design without ref audio)
    for m in rows:
        if (m.get("family") or "") == "breeze_tts":
            return m["id"]
    # 3) Any other voice-design model
    for m in rows:
        if (m.get("task") or "") == "vdes":
            return m["id"]
    return cur or "breeze-tts"


def design_voice(
    instruct: str,
    text: str = DEFAULT_DESIGN_SAMPLE,
    *,
    model: str = "",
    cfg: dict | None = None,
) -> tuple[bytes, dict]:
    """Generate a brand-new voice sample via BreezeTTS 2 (or another vdes model) from text description.

    Always runs in pure voice-design mode (`_design_only=True`: no `voice`, `voice_ref`, or
    `reference_text` sent). Returns `(wav_bytes, metadata)` where `metadata["reference_text"]` is
    the exact transcript needed to reuse this clip as a fixed reference voice in later TTS runs.
    """
    desc = (instruct or "").strip()
    if not desc:
        raise MediaError("請填寫聲音設計描述（instruct）")
    sample = (text or DEFAULT_DESIGN_SAMPLE).strip()[:300] or DEFAULT_DESIGN_SAMPLE
    cur = {**store.get_settings()["tts"], **(cfg or {})}
    mdl = (model or "").strip()
    if not mdl:
        cand = (cur.get("model") or "").strip()
        mdl = cand if (is_breeze_model(cand) and is_voice_design_model(cand)) else find_voice_design_model(cur.get("base_url"))
    run_cfg = {**cur, "model": mdl, "instruct": desc, "emotion": "", "voice": "", "voice_ref": "",
               "reference_text": "", "_design_only": True}
    body = _tts_body(run_cfg, sample)
    try:
        r = httpx.post(cur["base_url"].rstrip("/") + "/v1/audio/speech", json=body, timeout=240)
    except httpx.HTTPError as e:
        raise MediaError(f"聲音設計連線失敗：{e}") from e
    if r.status_code != 200 or not r.content.startswith(b"RIFF"):
        raise MediaError(f"audio.cpp HTTP {r.status_code}：{r.text[:400]}")
    dur, rate = _wav_info_bytes(r.content)
    meta = {
        "model": mdl,
        "instruct": desc,
        "text": sample,
        "reference_text": body["input"],
        "duration_s": dur,
        "sample_rate": rate,
        "params": _breeze_options(run_cfg) if is_breeze_model(mdl) else {},
    }
    return r.content, meta


def _slug_voice_id(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", (name or "").strip()).strip("_-")
    if not clean:
        clean = "voice"
    clean = clean[:40]
    stamp = hashlib.sha1(f"{name}|{time.time_ns()}".encode("utf-8")).hexdigest()[:6]
    return f"{clean}-{stamp}"


def _validate_voice_id(vid: str) -> str:
    v = (vid or "").strip()
    if not v or not _SAFE_VOICE_ID_RE.match(v) or "/" in v or "\\" in v or ".." in v:
        raise MediaError("無效的音色 ID")
    return v


def save_designed_voice(
    name: str,
    wav_bytes: bytes,
    *,
    instruct: str,
    reference_text: str,
    model: str = "breeze-tts",
    params: dict | None = None,
) -> dict:
    """Persist a designed voice WAV + metadata under `data/voices/` for reuse as `voice_ref` + `reference_text`."""
    label = (name or "").strip()[:60]
    if not label:
        raise MediaError("請填寫音色名稱")
    dur, rate = _wav_info_bytes(wav_bytes)
    d = voices_dir()
    d.mkdir(parents=True, exist_ok=True)
    vid = _slug_voice_id(label)
    wav_path = (d / f"{vid}.wav").resolve()
    meta_path = d / f"{vid}.json"
    wav_path.write_bytes(wav_bytes)
    rec = {
        "id": vid,
        "name": label,
        "model": (model or "breeze-tts").strip(),
        "instruct": (instruct or "").strip(),
        "reference_text": (reference_text or "").strip(),
        "wav_path": str(wav_path),
        "duration_s": dur,
        "sample_rate": rate,
        "params": dict(params or {}),
        "created_at": time.time(),
    }
    meta_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), "utf-8")
    return rec


def list_designed_voices() -> list[dict]:
    """All saved BreezeTTS 2 designed voices (newest first)."""
    d = voices_dir()
    if not d.exists():
        return []
    items: list[dict] = []
    for p in d.glob("*.json"):
        try:
            rec = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        vid = str(rec.get("id") or p.stem)
        wav = d / f"{vid}.wav"
        if not wav.exists():
            continue
        rec["id"] = vid
        rec["wav_path"] = str(wav.resolve())
        items.append(rec)
    items.sort(key=lambda x: float(x.get("created_at") or 0), reverse=True)
    return items


def get_designed_voice(vid: str) -> dict | None:
    try:
        clean = _validate_voice_id(vid)
    except MediaError:
        return None
    d = voices_dir()
    meta = d / f"{clean}.json"
    wav = d / f"{clean}.wav"
    if not (meta.exists() and wav.exists()):
        return None
    try:
        rec = json.loads(meta.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    rec["id"] = clean
    rec["wav_path"] = str(wav.resolve())
    return rec


def designed_voice_wav(vid: str) -> Path | None:
    rec = get_designed_voice(vid)
    if not rec:
        return None
    p = Path(rec["wav_path"])
    return p if p.exists() else None


def delete_designed_voice(vid: str) -> bool:
    clean = _validate_voice_id(vid)
    d = voices_dir()
    meta = d / f"{clean}.json"
    wav = d / f"{clean}.wav"
    removed = False
    for p in (meta, wav):
        if p.exists():
            p.unlink()
            removed = True
    return removed


def decode_audio_base64(payload: str) -> bytes:
    """Decode raw base64 or a `data:audio/wav;base64,...` URI."""
    raw = (payload or "").strip()
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        data = base64.b64decode(raw, validate=True)
    except Exception as e:  # noqa: BLE001
        raise MediaError(f"音檔 base64 解碼失敗：{e}") from e
    if not data:
        raise MediaError("音檔資料為空")
    return data


def split_for_tts(text: str, limit: int = 110) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;])", text)
    chunks, cur = [], ""
    for p in parts:
        if not p.strip():
            continue
        if len(cur) + len(p) > limit and cur:
            chunks.append(cur)
            cur = p
        else:
            cur += p
    if cur.strip():
        chunks.append(cur)
    out = []
    for c in chunks:  # hard split anything still too long at commas
        while len(c) > limit * 1.6:
            cut = max(c.rfind("，", 0, limit), c.rfind(",", 0, limit))
            cut = cut + 1 if cut > 0 else limit
            out.append(c[:cut])
            c = c[cut:]
        out.append(c)
    return [c.strip() for c in out if c.strip()]


def to_simplified(text: str) -> str:
    """audio.cpp 的 TTS 對繁體字常讀錯，送進去前先轉簡體字形。

    只換字形、不換用詞（OpenCC `tw2s`，例如 記憶體→记忆体、模擬器→模拟器），念出來才會跟
    繁體字幕逐字對得上；`tw2sp` 會把用詞換成大陸說法（記憶體→内存、模擬器→仿真器），不能用。
    """
    global _CC
    if not text:
        return text
    if _CC is None:
        try:
            from opencc import OpenCC
            _CC = OpenCC("tw2s")  # glyphs only; never tw2sp (it swaps Taiwan terms for mainland ones)
        except ImportError:
            _CC = False
    if _CC is False:
        return text
    return _CC.convert(text)


def tts(text: str, out: Path, emotion: str = "", *, cfg_override: dict | None = None) -> Path:
    """Narration from the audio.cpp server (qwen3 / breeze-tts / index-tts2.5 / zonos3 …)."""
    cfg = store.get_settings()["tts"]
    if cfg_override:
        cfg = {**cfg, **cfg_override}
    body = _tts_body(cfg, text, emotion)
    try:
        # Cap the 503 wait so a busy server falls through to the next voice source instead of
        # holding the episode for 15 minutes; the chain (sources.Narrator) handles what comes next.
        r = _post_busy_retry(cfg["base_url"].rstrip("/") + "/v1/audio/speech", json=body, timeout=300,
                             wait_total=float(cfg.get("busy_wait_s") or 120))
    except httpx.HTTPError as e:
        raise MediaError(f"TTS 連線失敗：{e}") from e
    if r.status_code != 200 or not r.content.startswith(b"RIFF"):
        raise MediaError(f"TTS 失敗 HTTP {r.status_code}：{r.text[:300]}")
    out.write_bytes(r.content)
    return out


# ---------- fallback voices (voice chain: see sources.py) ----------

EDGE_VOICE_DEFAULT = "zh-TW-HsiaoChenNeural"
GEMINI_TTS_API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_TTS_DEFAULT = "gemini-2.5-flash-preview-tts"
GEMINI_VOICE_DEFAULT = "Kore"


def _to_wav(src: Path, out: Path, rate: int = 24000, raw: bool = False) -> Path:
    """Any TTS output → 24 kHz mono 16-bit wav, so chunks from different sources can be joined.

    `raw` means headerless PCM (Gemini TTS returns audio/L16), which ffmpeg needs told up front.
    """
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if raw:
        cmd += ["-f", "s16le", "-ar", str(rate), "-ac", "1"]
    run(cmd + ["-i", str(src), "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", str(out)])
    return out


def edge_tts(text: str, out: Path, emotion: str = "") -> Path:
    """Free Microsoft Edge read-aloud endpoint (community `edge-tts` package, no key).

    Unofficial endpoint: give it a short timeout and let the caller fall through on any failure.
    It has no alignment data, so subtitles stay on the character-count estimate.
    """
    import asyncio
    cfg = store.get_settings()["tts"]
    voice = (cfg.get("edge_voice") or EDGE_VOICE_DEFAULT).strip()
    text = (text or "").strip()
    if not text:
        raise MediaError("Edge TTS 沒有文字")
    try:
        import edge_tts
    except ImportError as e:
        raise MediaError("沒有 edge-tts 套件（pip install edge-tts）") from e
    mp3 = out.with_suffix(".edge.mp3")
    tmo = float(cfg.get("edge_timeout_s") or 60)

    async def _run():
        await asyncio.wait_for(edge_tts.Communicate(text, voice).save(str(mp3)), timeout=tmo)

    try:
        asyncio.run(_run())
    except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001 - any failure means "try the next source"
        raise MediaError(f"Edge TTS 失敗（{voice}）：{type(e).__name__}: {e}") from e
    if not (mp3.exists() and mp3.stat().st_size > 1000):
        raise MediaError("Edge TTS 沒有回傳音檔")
    return _to_wav(mp3, out)


def gemini_tts(text: str, out: Path, emotion: str = "") -> Path:
    """Paid Google Gemini TTS. Callers must pass cost.decide first (sources.Narrator does)."""
    import base64
    cfg = store.get_settings()["tts"]
    name = (cfg.get("gemini_key_env") or "GEMINI_API_KEY").strip()
    key = os.environ.get(name, "")
    if not key:
        raise MediaError(f"沒有環境變數 {name}")
    model = (cfg.get("gemini_model") or GEMINI_TTS_DEFAULT).strip()
    voice = (cfg.get("gemini_voice") or GEMINI_VOICE_DEFAULT).strip()
    text = (text or "").strip()
    if not text:
        raise MediaError("Gemini TTS 沒有文字")
    body = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }
    try:
        r = httpx.post(GEMINI_TTS_API.format(model=model), json=body, timeout=float(cfg.get("gemini_timeout_s") or 180),
                       headers={"x-goog-api-key": key})
    except httpx.HTTPError as e:
        raise MediaError(f"Gemini TTS 連線失敗：{e}") from e
    if r.status_code == 429:
        detail = r.text[:300]
        if "spending" in detail.lower() or "billing" in detail.lower():
            raise MediaError(f"Gemini 專案本月花費上限（429 spending cap）：{detail}")
        raise MediaError(f"Gemini TTS 被限流（429）：{detail}")
    if r.status_code in (401, 403):
        raise MediaError(f"Gemini 金鑰無效或沒有權限（HTTP {r.status_code}）：{r.text[:200]}")
    if r.status_code != 200:
        raise MediaError(f"Gemini TTS 失敗 HTTP {r.status_code}：{r.text[:300]}")
    try:
        part = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
    except (KeyError, IndexError, ValueError):
        raise MediaError(f"Gemini TTS 沒有回傳音訊：{r.text[:300]}")
    raw = base64.b64decode(part.get("data") or "")
    if not raw:
        raise MediaError("Gemini TTS 回傳空音訊")
    if raw[:4] == b"RIFF":
        tmp = out.with_suffix(".gemini.wav")
        tmp.write_bytes(raw)
        return _to_wav(tmp, out)
    # raw PCM: sample rate comes in the mime type, e.g. audio/L16;codec=pcm;rate=24000
    m = re.search(r"rate=(\d+)", str(part.get("mimeType") or ""))
    pcm = out.with_suffix(".gemini.pcm")
    pcm.write_bytes(raw)
    return _to_wav(pcm, out, rate=int(m.group(1)) if m else 24000, raw=True)


TTS_SOURCES = {"audiocpp": tts, "edge": edge_tts, "gemini": gemini_tts}


def tts_with(source: str, text: str, out: Path, emotion: str = "", *, cfg_override: dict | None = None) -> Path:
    """Narration from one named source; unknown ids fail cleanly so the chain can move on."""
    src = (source or "").lower()
    fn = TTS_SOURCES.get(src)
    if not fn:
        raise MediaError(f"未知的配音來源：{source}")
    if cfg_override and src == "audiocpp":
        return fn(text, out, emotion=emotion, cfg_override=cfg_override)
    return fn(text, out, emotion=emotion)


def wav_duration(p: Path) -> float:
    with wave.open(str(p)) as w:
        return w.getnframes() / w.getframerate()


def audio_duration(p: Path) -> float:
    """Duration of any audio file (wav read directly, others through ffprobe)."""
    try:
        return wav_duration(p)
    except (wave.Error, EOFError):
        out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(p)])
        return float(out.strip().splitlines()[-1])


def has_audio(p: Path) -> bool:
    """True when the media file has at least one audio stream."""
    try:
        out = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                   "-of", "csv=p=0", str(p)], timeout=60)
    except Exception:
        return False
    return bool(out.strip())


def concat_wavs(parts: list[Path], out: Path, gap: float = 0.18) -> Path:
    with wave.open(str(parts[0])) as w0:
        params = w0.getparams()
    silence = b"\x00" * int(params.framerate * gap) * params.sampwidth * params.nchannels
    with wave.open(str(out), "wb") as o:
        o.setparams(params)
        for i, p in enumerate(parts):
            with wave.open(str(p)) as w:
                if (w.getframerate(), w.getsampwidth(), w.getnchannels()) != (params.framerate, params.sampwidth, params.nchannels):
                    raise MediaError("TTS 片段格式不一致")
                o.writeframes(w.readframes(w.getnframes()))
            if i < len(parts) - 1:
                o.writeframes(silence)
    return out


def align(wav: Path, text: str) -> list[dict] | None:
    cfg = store.get_settings()["tts"]
    if not cfg.get("align_model"):
        return None
    try:
        with wav.open("rb") as fh:
            r = _post_busy_retry(cfg["base_url"].rstrip("/") + "/v1/audio/alignments",
                           data={"model": cfg["align_model"], "text": text, "language": cfg["align_language"]},
                           files={"file": (wav.name, fh, "audio/wav")}, timeout=600)
        r.raise_for_status()
        return r.json().get("words") or None
    except (httpx.HTTPError, json.JSONDecodeError):
        return None


def _clean(s: str) -> str:
    return re.sub(r"[\W_]+", "", s)


def cues_for_scene(narration: str, words: list[dict] | None, duration: float, max_chars: int) -> list[dict]:
    """Phrase-level cues. Uses aligner word times when available, else proportional timing."""
    # split on CJK punctuation; split on ASCII punctuation only when it is not inside a word or
    # number (keeps "audio.cpp", "v0.9.5", "1,000" intact)
    splitter = r"[，。！？；：、…\n]+|(?<![A-Za-z0-9])[,.!?;:]+|[,.!?;:]+(?![A-Za-z0-9])"
    phrases = [p.strip() for p in re.split(splitter, narration) if p and p.strip()]
    pieces = []
    for p in phrases:  # split long phrases into even parts instead of a ragged tail
        k = -(-len(p) // max_chars)
        step = -(-len(p) // k)
        start = 0
        for _ in range(k - 1):
            cut = start + step
            near = [j for j in range(max(start + 2, cut - 4), min(len(p) - 1, cut + 4)) if p[j] == " "]
            if near:
                cut = min(near, key=lambda j: abs(j - (start + step)))
            else:  # never cut inside a latin word / number
                latin = re.compile(r"[A-Za-z0-9.]")
                inside = lambda j: 0 < j < len(p) and latin.match(p[j - 1]) and latin.match(p[j])
                if inside(cut):
                    left, right = cut, cut
                    while inside(left) and left > start + 1:
                        left -= 1
                    while inside(right) and right < len(p) - 1:
                        right += 1
                    cut = left if (cut - left) <= (right - cut) and left > start + 1 else right
            pieces.append(p[start:cut].strip())
            start = cut
        pieces.append(p[start:].strip())
    cues = []
    if words:
        wi = 0
        for p in pieces:
            need = len(_clean(p))
            got, start, end = 0, None, None
            while wi < len(words) and got < need:
                w = words[wi]
                start = w["start"] if start is None else start
                end = w["end"]
                got += len(_clean(w["word"])) or 1
                wi += 1
            if start is None:
                break
            cues.append({"start": start, "end": end, "text": p})
        if len(cues) == len(pieces):
            for a, b in zip(cues, cues[1:]):  # close tiny gaps so text does not flicker
                if b["start"] - a["end"] < 0.25:
                    a["end"] = b["start"]
            return cues
    total = sum(len(p) for p in pieces) or 1
    t, cues = 0.0, []
    for p in pieces:
        d = duration * len(p) / total
        cues.append({"start": t, "end": t + d, "text": p})
        t += d
    return cues


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def write_ass(cues: list[dict], size: tuple[int, int], out: Path) -> Path:
    W, H = size
    vertical = H > W
    fs = int(W * (0.066 if vertical else 0.042))
    margin_v = int(H * (0.12 if vertical else 0.06))
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans CJK TC,{fs},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,{max(3, fs // 12)},1,2,60,60,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [f"Dialogue: 0,{_ass_time(c['start'])},{_ass_time(c['end'])},Default,,0,0,0,,{c['text'].replace(chr(10), ' ')}" for c in cues]
    out.write_text(head + "\n".join(lines) + "\n", "utf-8")
    return out


def write_srt(cues: list[dict], out: Path) -> Path:
    def ts(t):
        ms = int(round(t * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    out.write_text("\n".join(f"{i}\n{ts(c['start'])} --> {ts(c['end'])}\n{c['text']}\n" for i, c in enumerate(cues, 1)), "utf-8")
    return out


def scene_clip(img: Path, wav: Path, out: Path, pad: float = 0.35, sfx: Path | None = None,
               sfx_gain: float = -16.0, sfx_lead: float = 0.12) -> float:
    dur = wav_duration(wav) + pad
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-framerate", "30", "-i", str(img), "-i", str(wav)]
    if sfx:
        sd = audio_duration(sfx)
        eff = min(sd, dur - min(sfx_lead, 0.1))
        fout = min(0.8, max(0.25, eff * 0.35))
        fade_st = max(0.0, eff - fout)
        delay = int(min(sfx_lead, max(0.0, dur - 0.1)) * 1000)
        graph = (f"[1:a]apad=pad_dur={pad},aresample=48000[nar];"
                 f"[2:a]aresample=48000,volume={sfx_gain:g}dB,"
                 f"afade=t=in:st=0:d=0.08,afade=t=out:st={fade_st:.2f}:d={fout:.2f},"
                 f"adelay={delay}|{delay}[fx];"
                 f"[nar][fx]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
        cmd += ["-i", str(sfx), "-filter_complex", graph]
    else:
        cmd += ["-filter_complex", f"[1:a]apad=pad_dur={pad},aresample=48000[a]"]
    cmd += ["-map", "0:v", "-map", "[a]", "-t", f"{dur:.3f}", "-c:v", "libx264", "-preset", "veryfast",
            "-tune", "stillimage", "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(out)]
    run(cmd)
    return dur


def scene_clip_video(bg: Path, wav: Path, out: Path, size: tuple[int, int], pad: float = 0.35,
                     sfx: Path | None = None, sfx_gain: float = -16.0, sfx_lead: float = 0.12,
                     bg_audio_gain: float | None = None) -> float:
    """Narration over looping footage, cropped to the target frame.

    bg_audio_gain (dB) keeps the footage's own soundtrack (e.g. H3 ambience) under the narration;
    None drops it. Footage without an audio stream is treated as silent.
    """
    dur = wav_duration(wav) + pad
    W, H = size
    parts = [f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30,setsar=1[v]",
             f"[1:a]apad=pad_dur={pad},aresample=48000[nar]"]
    mix = ["[nar]"]
    if sfx:
        sd = audio_duration(sfx)
        eff = min(sd, dur - min(sfx_lead, 0.1))
        fout = min(0.8, max(0.25, eff * 0.35))
        fade_st = max(0.0, eff - fout)
        delay = int(min(sfx_lead, max(0.0, dur - 0.1)) * 1000)
        parts.append(f"[2:a]aresample=48000,volume={sfx_gain:g}dB,"
                     f"afade=t=in:st=0:d=0.08,afade=t=out:st={fade_st:.2f}:d={fout:.2f},"
                     f"adelay={delay}|{delay}[fx]")
        mix.append("[fx]")
    if bg_audio_gain is not None and has_audio(bg):
        fo = max(0.0, dur - 0.3)
        # H3 ambience comes out very quiet (~-40 dB mean); level it to narration loudness first so the
        # gain really is "relative to narration"
        parts.append(f"[0:a]aresample=48000,aformat=channel_layouts=stereo,loudnorm=I=-16:TP=-1.5:LRA=11,"
                     f"aresample=48000,volume={bg_audio_gain:g}dB,"
                     f"afade=t=in:st=0:d=0.2,afade=t=out:st={fo:.2f}:d=0.3[amb]")
        mix.append("[amb]")
    if len(mix) > 1:
        parts.append(f"{''.join(mix)}amix=inputs={len(mix)}:duration=first:normalize=0,alimiter=limit=0.95[a]")
    else:
        parts[1] = parts[1].replace("[nar]", "[a]")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-stream_loop", "-1", "-i", str(bg), "-i", str(wav)]
    if sfx:
        cmd += ["-i", str(sfx)]
    cmd += ["-filter_complex", ";".join(parts), "-map", "[v]", "-map", "[a]", "-t", f"{dur:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(out)]
    run(cmd)
    return dur


def montage(shots: list[dict], dur: float, out: Path, size: tuple[int, int], seed: str = "") -> Path:
    """Video-only cut of several clips, `dur` seconds in total, cropped to the frame.

    `shots`: [{"path": Path, "duration": seconds or 0}]. Each shot gets an equal slice and starts
    at a seed-picked point inside its clip, so a clip seen before does not open on the same frame.
    """
    import hashlib
    W, H = size
    n = max(1, len(shots))
    seg = max(0.5, dur / n)
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    parts = []
    for k, sh in enumerate(shots):
        cd = float(sh.get("duration") or 0)
        room = cd - seg - 0.3
        start = 0.0
        if room > 0.5:
            frac = int(hashlib.sha1(f"{seed}|{k}|{sh['path']}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
            start = round(room * frac, 2)
        cmd += ["-ss", f"{start:.2f}", "-stream_loop", "-1", "-i", str(sh["path"])]
        parts.append(f"[{k}:v]trim=duration={seg:.3f},setpts=PTS-STARTPTS,"
                     f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30,setsar=1[v{k}]")
    parts.append("".join(f"[v{k}]" for k in range(n)) + f"concat=n={n}:v=1:a=0[v]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "[v]", "-t", f"{dur:.3f}", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-r", "30", str(out)]
    run(cmd)
    return out


def concat_and_burn(clips: list[Path], ass: Path, out: Path, workdir: Path, loudnorm: bool = True) -> Path:
    lst = workdir / "concat.txt"
    lst.write_text("".join(f"file '{c.resolve()}'\n" for c in clips), "utf-8")
    joined = workdir / "joined.mp4"
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])
    ass_arg = str(ass.resolve()).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(joined), "-vf", f"subtitles='{ass_arg}'"]
    # with a music bed still to come, loudness is normalised after the mix instead
    cmd += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"] if loudnorm else []
    run(cmd + ["-c:v", "libx264", "-preset", "medium", "-crf", "20",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", str(out)])
    return out


def join_clips(clips: list[Path], out: Path, workdir: Path) -> Path:
    lst = workdir / "concat.txt"
    lst.write_text("".join(f"file '{c.resolve()}'\n" for c in clips), "utf-8")
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)])
    return out


def loudnorm_copy(video_in: Path, out: Path) -> Path:
    """Normalise loudness without touching the picture (used before an external video render)."""
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video_in), "-c:v", "copy",
         "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", str(out)])
    return out


def extract_audio(video_in: Path, out: Path) -> Path:
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video_in), "-vn", "-c:a", "aac", "-b:a", "192k", str(out)])
    return out


def mux_audio(video_in: Path, audio_in: Path, out: Path, total: float) -> Path:
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video_in), "-i", str(audio_in),
         "-map", "0:v", "-map", "1:a", "-t", f"{total:.3f}", "-c:v", "copy", "-c:a", "copy",
         "-movflags", "+faststart", str(out)])
    return out


def to_mp3(wav_in: Path, out: Path, bitrate: str = "128k") -> Path:
    """Encode a wav to mp3 for the audiobook form; loudness-normalised like the video track."""
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_in),
         "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-c:a", "libmp3lame", "-b:a", bitrate,
         "-metadata", "artist=內容工廠", str(out)])
    return out


def probe(p: Path) -> dict:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height,codec_name",
               "-of", "json", str(p)])
    return json.loads(out)


def volume(p: Path) -> dict:
    out = run(["ffmpeg", "-hide_banner", "-i", str(p), "-af", "volumedetect", "-vn", "-f", "null", "-"])
    mean = re.search(r"mean_volume: (-?[\d.]+) dB", out)
    peak = re.search(r"max_volume: (-?[\d.]+) dB", out)
    return {"mean_db": float(mean.group(1)) if mean else None, "max_db": float(peak.group(1)) if peak else None}


def silences(p: Path, min_len: float = 2.0) -> list[float]:
    out = run(["ffmpeg", "-hide_banner", "-i", str(p), "-af", f"silencedetect=n=-45dB:d={min_len}", "-vn", "-f", "null", "-"])
    return [float(x) for x in re.findall(r"silence_duration: ([\d.]+)", out)]


def frame(p: Path, t: float, out: Path) -> Path:
    run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(p), "-frames:v", "1", "-q:v", "3", str(out)])
    return out


def frame_diffs(p: Path, workdir: Path, step: float = 2.0) -> dict:
    """How much the picture actually changes: share of frame pairs that look identical."""
    from PIL import Image, ImageChops, ImageStat
    frames = sorted(workdir.glob("risk_*.jpg"))
    for f in frames:
        f.unlink()
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(p), "-vf", f"fps=1/{step:g}",
         "-q:v", "4", str(workdir / "risk_%04d.jpg")])
    frames = sorted(workdir.glob("risk_*.jpg"))
    if len(frames) < 2:
        return {"pairs": 0, "avg_diff": 0.0, "static_ratio": 0.0}
    prev = Image.open(frames[0]).convert("L").resize((64, 64))
    diffs = []
    for f in frames[1:]:
        cur = Image.open(f).convert("L").resize((64, 64))
        diffs.append(ImageStat.Stat(ImageChops.difference(prev, cur)).mean[0])
        prev = cur
    static = sum(1 for d in diffs if d < 1.5)
    out = {"pairs": len(diffs), "avg_diff": round(sum(diffs) / len(diffs), 2),
           "static_ratio": round(static / len(diffs), 3)}
    for f in frames:
        f.unlink()
    return out


def verify_video(p: Path, expect_size: tuple[int, int], expect_dur: float, workdir: Path,
                 slideshow_risk_max: float = 0.7) -> dict:
    info = probe(p)
    dur = float(info["format"]["duration"])
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), {})
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    vol = volume(p)
    sil = silences(p)
    risk = frame_diffs(p, workdir)
    frames = []
    for i, frac in enumerate((0.1, 0.5, 0.9)):
        frames.append(str(frame(p, dur * frac, workdir / f"check_{i}.jpg").relative_to(store.DATA)))
    checks = {
        "播放長度": {"ok": abs(dur - expect_dur) < 1.5, "value": f"{dur:.1f} 秒（預期 {expect_dur:.1f}）"},
        "解析度": {"ok": (v.get("width"), v.get("height")) == expect_size, "value": f"{v.get('width')}x{v.get('height')}"},
        "有音軌": {"ok": a is not None, "value": a["codec_name"] if a else "無"},
        "音量": {"ok": vol["mean_db"] is not None and -30 < vol["mean_db"] < -10 and (vol["max_db"] or 0) <= -0.5,
               "value": f"平均 {vol['mean_db']} dB，峰值 {vol['max_db']} dB"},
        "長靜音段": {"ok": not sil, "value": "無" if not sil else "、".join(f"{s:.1f}s" for s in sil)},
        "畫面變化": {"ok": risk["static_ratio"] <= slideshow_risk_max,
                 "value": f"{risk['static_ratio'] * 100:.0f}% 幀幾乎無變化（上限 {slideshow_risk_max * 100:.0f}%），平均差 {risk['avg_diff']}"},
    }
    return {"checks": checks, "frames": frames, "duration": dur}
