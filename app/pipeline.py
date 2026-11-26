"""SOP stages and a single background worker. Agents do the work; users decide at the gates."""
from __future__ import annotations

import hashlib
import html
import json
import queue
import re
import shutil
import threading
import time
import traceback
from pathlib import Path

import httpx

from . import (asset_cache, characters, comfy, cost, editorial, h3video, llm, media, music, prompts, render,
               schema_check, sfx, sources, stock, stock_audio, store, style_tokens, video, websearch, yt_page)

STAGES = ["sources", "brief", "script", "critique", "storyboard", "assemble", "package", "review", "approved"]
STAGE_LABEL = {
    "sources": "蒐集資料", "brief": "方向簡報", "script": "寫講稿", "critique": "多模型互審",
    "storyboard": "分鏡確認", "assemble": "配音／畫面／字幕", "package": "標題／縮圖／貼文",
    "review": "成片審核", "approved": "已核准",
}
WAIT_LABEL = {"sources": "補來源", "direction": "挑方向", "script": "看講稿", "storyboard": "看分鏡", "cost": "核准花費",
              "package": "挑標題與縮圖", "approval": "看成片並核准"}

_q: "queue.Queue[tuple]" = queue.Queue()
_current: dict = {}
_pending: set[tuple] = set()          # (kind, args) of per-episode jobs waiting in _q
_pending_lock = threading.Lock()
_DEDUPE = ("episode", "youtube_upload", "watch")


def enqueue(kind: str, *args) -> bool:
    """Queue a job. The same episode is never queued twice; returns False when it already is."""
    if kind in _DEDUPE:
        with _pending_lock:
            if (kind, args) in _pending:
                return False
            _pending.add((kind, args))
    _q.put((kind, args))
    return True


def busy() -> dict:
    return {"current": dict(_current), "queued": _q.qsize()}


def _worker() -> None:
    while True:
        kind, args = _q.get()
        with _pending_lock:  # released when the job starts, so a gate reached during this run can queue the next one
            _pending.discard((kind, args))
        _current.clear()
        _current.update({"kind": kind, "args": list(args)})
        try:
            if kind == "episode":
                run_episode(*args)
            elif kind == "radar":
                run_radar(*args)
            elif kind == "watch":
                from . import watch
                watch.run(*args)
            elif kind == "insights_analyze":
                run_insights_analyze()
            elif kind == "youtube_upload":
                from . import youtube
                youtube.upload_episode(*args)
        except Exception as e:  # never kill the worker
            if kind == "episode":
                store.update_episode(args[0], status="error", error=f"{type(e).__name__}: {e}")
                store.log(args[0], "錯誤：" + traceback.format_exc()[-800:])
            elif kind == "radar":
                msg = f"{type(e).__name__}: {e}"
                tb = traceback.format_exc()[-800:]
                _save_radar_state("error", f"雷達掃描失敗：{msg}", error=f"{msg}\n{tb}")
            elif kind == "watch":
                from . import watch
                watch.mark(args[0], "error", f"掃描失敗：{type(e).__name__}: {e}")
            elif kind == "insights_analyze":
                cur = store.get_insights_summary()
                store.save_insights_summary({**cur, "analyzing": False, "error": f"{type(e).__name__}: {e}"})
            elif kind == "youtube_upload":
                store.log(args[0], f"YouTube 上傳任務失敗：{type(e).__name__}: {e}\n"
                                    + traceback.format_exc()[-500:])
        finally:
            _current.clear()
            _q.task_done()


def start_worker() -> None:
    threading.Thread(target=_worker, daemon=True, name="cf-worker").start()


# ---------- helpers ----------

FETCH_MIN_CHARS = 200
FETCH_UAS = (
    "content-factory/1.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
)
CHALLENGE_MARKERS = (
    "eo_bot_ssid", "edgeone", "captcha", "cf-chl", "challenge-platform",
    "just a moment", "人機驗證", "安全驗證", "請完成驗證",
)


def _clean_html(raw: str, limit: int) -> tuple[str, str]:
    """Return (title, readable text) from an HTML document."""
    t = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header)[^>]*>.*?</\1>", " ", raw)
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = html.unescape(re.sub(r"\s+", " ", t)).strip()
    return (html.unescape(title.group(1).strip()) if title else ""), t[:limit]


def _content_problem(raw: str, text: str) -> str:
    n = len(text.strip())
    if n < FETCH_MIN_CHARS:
        low = raw.lower()
        if any(marker in low for marker in CHALLENGE_MARKERS):
            return "網頁回傳反爬／驗證挑戰（EdgeOne 或 Cloudflare），沒有正文"
        if len(raw) > 5000:
            return (f"這個網址的內容主要由 JS 產生，清洗後只剩 {n} 字；"
                    "請貼具體文章網址，或把重點貼進線索欄")
        return f"抓到的正文太少（清洗後 {n} 字）"
    return ""


def fetch_page(url: str, limit: int = 6000, attempts: int = 2) -> dict:
    """Fetch a page and say clearly whether usable text came back.

    Tries the plain client UA first, then a browser UA after a short pause. A tiny
    or challenge page is a failure, not "success with no content", so callers can
    stop instead of sending an empty prompt to the model.
    """
    if yt_page.is_youtube_url(url):  # YouTube answers plain HTTP with a consent/bot page
        return yt_page.fetch(url, limit)
    last = {"ok": False, "url": url, "text": "", "reason": "未抓取", "attempts": 0, "bytes": 0}
    for i, ua in enumerate(FETCH_UAS[:max(1, attempts)]):
        if i:
            time.sleep(0.8)
        try:
            r = httpx.get(url, timeout=20, follow_redirects=True, headers={"User-Agent": ua})
            r.raise_for_status()
        except httpx.HTTPError as e:
            last = {"ok": False, "url": url, "text": "", "attempts": i + 1, "bytes": 0,
                    "reason": f"HTTP 失敗（{type(e).__name__}: {e}）"}
            continue
        title, text = _clean_html(r.text, limit)
        problem = _content_problem(r.text, text)
        if problem:
            last = {"ok": False, "url": url, "text": "", "attempts": i + 1,
                    "bytes": len(r.content), "reason": problem}
            continue
        body = (f"標題：{title}\n" if title else "") + text
        return {"ok": True, "url": url, "text": body, "reason": "", "attempts": i + 1,
                "bytes": len(r.content)}
    return last


def fetch_text(url: str, limit: int = 6000) -> str:
    res = fetch_page(url, limit)
    return res["text"] if res["ok"] else f"（抓取失敗：{res['reason']}）"


def sources_text(eid: str) -> str:
    p = store.ep_dir(eid) / "sources.md"
    return p.read_text("utf-8")[:20000] if p.exists() else ""


def size_for(ep: dict) -> tuple[int, int]:
    return (1080, 1920) if ep["format"] == "short" else (1920, 1080)


def set_stage(eid: str, stage: str) -> None:
    store.update_episode(eid, stage=stage, status="running", waiting_for=None, error=None)
    store.log(eid, f"開始：{STAGE_LABEL[stage]}")


def wait(eid: str, what: str) -> None:
    store.update_episode(eid, status="waiting", waiting_for=what)
    store.log(eid, f"等待使用者：{WAIT_LABEL[what]}")


# ---------- stages ----------

def st_sources(ep: dict) -> bool:
    """Fetch the links, then check whether there is enough first-hand material.

    With `source_gate` on, an episode without a readable source (and without substantial
    notes) stops here instead of silently writing from nothing.

    Creative modes (narrative / fiction) skip verification entirely: making things up is the
    point, and there is nothing to cite for a story the model invents. Links the owner did
    provide are still fetched and kept as reference — nothing is required, nothing is gated.
    """
    eid = ep["id"]
    cfg = store.get_settings()["pipeline"]
    mode = (ep.get("mode") or "news").strip().lower()
    creative = mode in store.UNVERIFIED_MODES
    parts = [
        prompts.SAFETY_BOUNDARY,
        f"# 題目\n{ep['topic']}\n",
        f"# 使用者筆記\n{ep.get('notes') or '（無）'}\n",
    ]
    fetched = []
    for u in ep.get("source_urls", []):
        store.log(eid, f"抓取 {u}")
        txt = fetch_text(u)
        failed = "抓取失敗" in txt
        fetched.append({"url": u, "text": "" if failed else txt, "failed": failed})
        parts.append(f"## 來源：{u}\n{txt}\n")
    # pages an earlier auto search found readable are fetched again without a new search
    for u in ep.get("auto_source_urls") or []:
        if u in (ep.get("source_urls") or []):
            continue
        txt = fetch_text(u)
        if "抓取失敗" not in txt:
            fetched.append({"url": u, "text": txt, "failed": False, "auto": True})
            parts.append(f"## 來源（智能體自動搜尋）：{u}\n{txt}\n")
    if creative:
        verdict = {
            "ok": True,
            "value": f"{store.MODE_LABEL.get(mode, mode)}模式：不查證"
                     + (f"，參考資料 {len(fetched)} 份已收進 sources.md" if fetched else "，直接從零創作"),
            "gaps": [], "note": "", "search": None, "creative": True,
        }
        store.write_text(eid, "sources.md", "\n".join(parts) or "（創作模式：沒有參考資料）")
        store.update_episode(eid, checks={**ep.get("checks", {}), "sources": verdict})
        store.log(eid, f"來源：{verdict['value']}")
        return True
    verdict = editorial.source_verdict(ep, fetched, cfg)
    search = None
    if not verdict["ok"] and cfg.get("source_auto_search", True) and not ep.get("sources_accepted"):
        search = _auto_search(ep, fetched, verdict, cfg, parts)
        if search["kept"]:
            verdict = editorial.source_verdict(ep, fetched, cfg)
    if not fetched:
        parts.append("（沒有提供連結，自動搜尋也沒有找到可讀的網頁）\n" if search else "（沒有提供連結）\n")
    store.write_text(eid, "sources.md", "\n".join(parts))
    if search:
        verdict["search"] = search
    store.update_episode(eid, checks={**ep.get("checks", {}), "sources": verdict})
    if verdict["ok"]:
        store.log(eid, f"來源足夠：{verdict['value']}")
    else:
        store.log(eid, f"來源不足：{verdict['value']}；需求證：{'；'.join(verdict.get('gaps') or [])[:200]}")
        if cfg.get("source_gate", True) and not ep.get("sources_accepted"):
            wait(eid, "sources")
            return False
    return True


def _auto_search(ep: dict, fetched: list[dict], verdict: dict, cfg: dict, parts: list[str]) -> dict:
    """Search the web for the topic before asking the owner for links.

    Readable hits are appended to `fetched` and `parts` (labelled as auto-found) and remembered
    in `auto_source_urls`; every URL tried is remembered in `auto_tried` so a rerun after the
    owner adds material does not fetch the same dead pages again.
    """
    eid = ep["id"]
    limit = max(1, min(8, int(cfg.get("source_search_max") or 3)))
    tried = list(dict.fromkeys(list(ep.get("source_urls") or []) + [f["url"] for f in fetched]
                               + list(ep.get("auto_tried") or [])))
    store.log(eid, "來源不足，智能體先自己上網搜尋")
    try:
        res = websearch.search(ep, verdict.get("gaps") or [], tried, limit,
                               cfg.get("source_search_engine") or "auto")
    except Exception as e:  # a broken search must not break the stage: fall back to the gate
        res = {"engine": "", "results": [], "errors": [f"搜尋失敗：{e}"]}
    kept: list[str] = []
    new_tried: list[str] = []
    for r in res.get("results") or []:
        if len(kept) >= limit:
            break
        u = r["url"]
        new_tried.append(u)
        store.log(eid, f"抓取（自動搜尋）{u}")
        txt = fetch_text(u)
        if "抓取失敗" in txt or len(txt.strip()) < 200:
            continue
        kept.append(u)
        fetched.append({"url": u, "text": txt, "failed": False, "auto": True})
        why = f"（{r['why']}）" if r.get("why") else ""
        parts.append(f"## 來源（智能體自動搜尋）：{u}{why}\n{txt}\n")
    store.update_episode(eid, auto_source_urls=list(dict.fromkeys(list(ep.get("auto_source_urls") or []) + kept)),
                         auto_tried=list(dict.fromkeys(list(ep.get("auto_tried") or []) + new_tried))[-60:])
    engine = res.get("engine") or ""
    if kept:
        store.log(eid, f"自動搜尋（{engine}）找到 {len(kept)} 個可讀網頁")
    else:
        store.log(eid, "自動搜尋沒有找到可讀網頁：" + "；".join(res.get("errors") or ["沒有結果"])[:200])
    return {"engine": engine, "tried": len(new_tried), "kept": kept, "errors": (res.get("errors") or [])[:4]}


def _source_state(ep: dict) -> dict | None:
    state = (ep.get("checks") or {}).get("sources")
    return state if isinstance(state, dict) else None


def st_brief(ep: dict) -> bool:
    eid = ep["id"]
    if ep.get("direction"):
        return True
    sys, pr = prompts.brief(ep, sources_text(eid), _source_state(ep))
    data = llm.complete_json("brief", sys, pr)
    _schema_gate(eid, "brief", data, "方向簡報")
    store.write_json(eid, "brief.json", data)
    wait(eid, "direction")
    return False


def st_script(ep: dict) -> bool:
    eid = ep["id"]
    sys, pr = prompts.script(ep, ep["direction"], sources_text(eid), _source_state(ep))
    scr = llm.complete_json("script", sys, pr)
    _validate_script(scr, eid)
    store.write_json(eid, "script.json", scr)
    store.log(eid, f"講稿 {len(scr['scenes'])} 個畫面，{sum(len(s['narration']) for s in scr['scenes'])} 字")
    return True


def _schema_gate(eid: str, name: str, obj, label: str) -> dict | None:
    """核心 artifact 的結構檢查。預設只記警告；pipeline.schema_strict=True 時讓這一站直接失敗。"""
    cfg = store.get_settings()["pipeline"]
    if not cfg.get("schema_check", True):
        return None
    res = schema_check.check(name, obj)
    if not res["ok"]:
        head = "；".join(res["errors"][:3])
        if cfg.get("schema_strict"):
            raise llm.LLMError(f"{label}結構不合格：{head}")
        store.log(eid, f"⚠ {label}結構有 {res.get('count', 0)} 處問題：{head}")
    return res


def _validate_script(scr: dict, eid: str = "") -> None:
    if not isinstance(scr, dict) or not scr.get("scenes"):
        raise llm.LLMError("講稿缺少 scenes")
    for s in scr["scenes"]:
        s["narration"] = (s.get("narration") or "").strip()
        s.setdefault("headline", "")
        s["bullets"] = [b for b in (s.get("bullets") or []) if isinstance(b, str)][:3]
        if s.get("style") not in prompts.STYLES:
            s["style"] = "clean"
        s["visual"] = str(s.get("visual") or "").strip()
        s["stock_query"] = str(s.get("stock_query") or "").strip()[:80]
        s["emotion"] = str(s.get("emotion") or "").strip()[:8]
        # 畫面版型：只收已知的幾種；default 不帶 data，元件才不會拿到半套資料
        lay = str(s.get("layout") or "").strip().lower()
        s["layout"] = lay if lay in prompts.LAYOUTS else "default"
        s["data"] = s.get("data") if s["layout"] != "default" and isinstance(s.get("data"), dict) else {}
        s["sfx"] = sfx.normalize(str(s.get("sfx") or ""))
    m = scr.get("music")
    if isinstance(m, dict):
        scr["music"] = str(m.get("style") or "").strip()
    elif m is not None:
        scr["music"] = str(m).strip()
    scr["scenes"] = [s for s in scr["scenes"] if s["narration"]]
    if not scr["scenes"]:
        raise llm.LLMError("講稿沒有可念的內容")
    if eid:
        _schema_gate(eid, "script", scr, "講稿")


def st_critique(ep: dict) -> bool:
    eid = ep["id"]
    cfg = store.get_settings()["pipeline"]
    rounds = []
    scr = store.read_json(eid, "script.json")
    src = sources_text(eid)
    roles = prompts.critic_roles(ep.get("mode"), ep.get("form"))
    if ep.get("revise_feedback"):
        store.log(eid, "依使用者意見修稿")
        sys, pr = prompts.revise(ep, scr, {}, ep["revise_feedback"])
        scr = llm.complete_json("revise", sys, pr)
        _validate_script(scr, eid)
        store.write_json(eid, "script.json", scr)
        store.update_episode(eid, revise_feedback=None)
    for rnd in range(1, cfg["critique_max_rounds"] + 1):
        reviews = {}
        for role in roles:
            sys, pr = prompts.critique(role, ep, scr, src)
            r = llm.complete_json(f"critique_{role}", sys, pr)
            r["score"] = int(r.get("score") or 0)
            reviews[role] = r
            store.log(eid, f"第 {rnd} 輪 {roles[role][0]}：{r['score']} 分")
            # the boundary role is a hard gate: a zero is a stop, not a "please revise"
            if role == "boundary" and r["score"] <= 0:
                why = (r.get("summary") or "內容越過界線")
                store.update_episode(eid, status="error", error=f"界線與分級檢查未通過：{why}")
                store.log(eid, f"界線與分級檢查未通過，已中止：{why}")
                store.write_json(eid, "critique.json", {"rounds": rounds + [{"round": rnd, "reviews": reviews}]})
                return False
        rounds.append({"round": rnd, "reviews": reviews})
        store.write_json(eid, "critique.json", {"rounds": rounds})
        if all(r["score"] >= cfg["critique_threshold"] for r in reviews.values()):
            break
        if rnd == cfg["critique_max_rounds"]:
            store.log(eid, "已達修稿上限，交給使用者決定")
            break
        sys, pr = prompts.revise(ep, scr, reviews)
        scr = llm.complete_json("revise", sys, pr)
        _validate_script(scr, eid)
        store.write_json(eid, "script.json", scr)
    last = rounds[-1]["reviews"]
    passed = all(r["score"] >= cfg["critique_threshold"] for r in last.values())
    ep = store.update_check(eid, "critique", {"ok": passed, "value": "、".join(f"{roles[k][0]} {v['score']}" for k, v in last.items())})
    if cfg["review_script"] or not passed:
        if not ep.get("script_approved"):
            wait(eid, "script")
            return False
    return True


def _render_ffmpeg(clips: list[Path], ass: Path, out: Path, assets: Path, bgm: Path | None,
                   t0: float, mc: dict) -> Path:
    """Static clips + burned subtitles; the music bed is mixed in after normalising, if any."""
    if bgm:
        plain = media.concat_and_burn(clips, ass, assets / "nosub.mp4", assets, loudnorm=False)
        return music.mix(plain, bgm, out, t0, gain_db=float(mc.get("gain_db", -20)),
                         duck=bool(mc.get("duck", True)))
    return media.concat_and_burn(clips, ass, out, assets)


def _render_remotion(eid: str, clips: list[Path], scenes: list[dict], durs: list[float],
                     cues: list[dict], size: tuple[int, int], assets: Path, out: Path,
                     bgm: Path | None, t0: float, mc: dict, channel: str,
                     imgs: list[str] | None = None, videos: list[str] | None = None,
                     theme: dict | None = None) -> Path:
    """Animated composition: soundtrack is prepared first, the React render supplies the picture."""
    chk = video.available()
    if not chk["ok"]:
        raise video.VideoError(chk["detail"])
    store.log(eid, "Remotion：準備音軌")
    joined = media.join_clips(clips, assets / "joined_nosub.mp4", assets)
    if bgm:
        mixed = music.mix(joined, bgm, assets / "mixed.mp4", t0, gain_db=float(mc.get("gain_db", -20)),
                          duck=bool(mc.get("duck", True)))
    else:
        mixed = media.loudnorm_copy(joined, assets / "mixed.mp4")
    track = media.extract_audio(mixed, assets / "track.m4a")
    store.log(eid, f"Remotion：渲染 {len(scenes)} 個畫面的動畫")
    props = video.build_props(scenes, cues, size, durs, channel=channel, imgs=imgs, videos=videos, theme=theme)
    vid = video.render(assets, props, assets / "remotion.mp4")
    return media.mux_audio(vid, track, out, t0)


def st_storyboard(ep: dict) -> bool:
    """Cheap preview of every scene before paying for TTS and renders."""
    eid = ep["id"]
    cfg = store.get_settings()["pipeline"]
    if not cfg.get("review_storyboard", True) or ep.get("storyboard_approved"):
        return True
    scr = store.read_json(eid, "script.json")
    d = store.ep_dir(eid)
    sb = d / "output/storyboard"
    sb.mkdir(parents=True, exist_ok=True)
    size = size_for(ep)
    thumb = (540, 960) if ep["format"] == "short" else (960, 540)
    channel = store.get_channel()["name"]
    total = len(scr["scenes"])
    palette = style_tokens.palette_for(store.get_style(ep.get("style_id")) or store.get_style() or {})
    items, est_total = [], 0.0
    for i, sc in enumerate(scr["scenes"]):
        img = sb / f"sb{i:02d}.jpg"
        try:
            render.slide(sc, thumb, img, channel, i, total, palette=palette)
        except Exception as e:  # a missing thumbnail must not block the gate
            store.log(eid, f"分鏡縮圖 {i + 1} 失敗：{e}")
        chars = len(re.sub(r"\s", "", sc["narration"]))
        secs = round(chars / 4.6 + 0.7, 1)
        est_total += secs
        items.append({"index": i, "headline": sc.get("headline", ""), "narration": sc["narration"],
                      "est_seconds": secs, "sfx": sc.get("sfx", ""), "visual": sc.get("visual", ""),
                      "thumb": f"storyboard/sb{i:02d}.jpg" if img.exists() else ""})
    _schema_gate(eid, "storyboard", {"scenes": items, "est_total": round(est_total, 1)}, "分鏡")
    store.write_json(eid, "output/storyboard.json",
                     {"scenes": items, "est_total": round(est_total, 1), "size": list(size),
                      "format": ep["format"], "created": time.time()})
    store.update_check(eid, "storyboard", {"ok": True, "value": f"{total} 個畫面，預估 {est_total:.0f} 秒"})
    store.log(eid, f"分鏡就緒：{total} 個畫面，預估 {est_total:.0f} 秒")
    wait(eid, "storyboard")
    return False


def _shot_seconds(ep: dict, vis: dict) -> float:
    """Target length of one stock shot: the episode's style card (from a reference video) wins,
    then settings visuals.stock_shot_seconds (5)."""
    card = store.get_style(ep.get("style_id")) or store.get_style() or {}
    v = (card.get("visual_notes") or {}).get("avg_shot_seconds") if isinstance(card, dict) else None
    try:
        v = float(v) if v else float(vis.get("stock_shot_seconds", 5) or 5)
    except (TypeError, ValueError):
        v = 5.0
    return min(8.0, max(2.5, v))


# every form whose deliverable is text only
TEXT_FORMS = ("novel", "serial", "poem", "chat", "script", "comic", "guide", "talk")


def _scene_text(scr: dict) -> list[dict]:
    """The scenes as plain prose blocks: narration is the body, headline becomes a heading."""
    return [{"headline": (sc.get("headline") or "").strip(),
             "body": (sc.get("narration") or "").strip()} for sc in scr.get("scenes") or []]


def _render_verse(blocks: list[dict]) -> str:
    """Poetry: keep the line breaks the model wrote, no reflow."""
    out = []
    for b in blocks:
        if b["headline"]:
            out += [b["headline"], ""]
        out += [b["body"], ""]
    return "\n".join(out)


def _render_dialogue(blocks: list[dict]) -> str:
    """Message-style: `發話者：內容` per line; an unlabelled line becomes a narration beat."""
    out = []
    for b in blocks:
        if b["headline"]:
            out += [f"── {b['headline']} ──", ""]
        for line in b["body"].split("\n"):
            line = line.strip()
            if line:
                out.append(line)
        out.append("")
    return "\n".join(out)


def _render_screenplay(blocks: list[dict]) -> str:
    """Screenplay: scene heading, action paragraph, then dialogue on its own lines."""
    out = []
    for i, b in enumerate(blocks, 1):
        out += [f"{i}. 內景／外景　{b['headline'] or '未命名場景'}", ""]
        for line in b["body"].split("\n"):
            line = line.strip()
            if not line:
                continue
            out.append(f"　　{line}" if "：" in line[:12] else line)
        out.append("")
    return "\n".join(out)


def _render_panels(blocks: list[dict]) -> str:
    """Comic script: one block per page, each line a panel."""
    out = []
    for i, b in enumerate(blocks, 1):
        out += [f"## 第 {i} 頁　{b['headline']}", ""]
        for j, line in enumerate([x.strip() for x in b["body"].split("\n") if x.strip()], 1):
            out.append(f"第 {j} 格：{line}")
        out.append("")
    return "\n".join(out)


def _render_guide(blocks: list[dict]) -> str:
    """Guide: numbered sections with the bullet list turned into a checklist."""
    out = []
    for i, b in enumerate(blocks, 1):
        out += [f"## {i}. {b['headline'] or ''}".rstrip(), "", b["body"], ""]
    return "\n".join(out)


def _render_prose(blocks: list[dict]) -> str:
    out = []
    for b in blocks:
        if b["headline"]:
            out += [f"## {b['headline']}", ""]
        out += [b["body"], ""]
    return "\n".join(out)


_RENDERERS = {
    "verse": _render_verse, "dialogue": _render_dialogue, "screenplay": _render_screenplay,
    "panels": _render_panels, "guide": _render_guide, "chapters": _render_prose,
    "talk": _render_prose, "prose": _render_prose,
}

# filename each text form ships as
def _form_outputs(form: str) -> tuple[str, ...]:
    """The named deliverable files a form writes (before the shared manuscript/chapters)."""
    text = TEXT_TARGET.get(form, "script.txt")
    if store.is_audio_form(form):
        audio = {"audiobook": "audiobook.mp3", "radio_drama": "radio_drama.mp3",
                 "asmr": "asmr.mp3"}.get(form, "audio.mp3")
        return (text, audio)
    return (text,)


TEXT_TARGET = {
    "novel": "novel.txt", "serial": "serial.txt", "poem": "poem.txt", "chat": "chat.txt",
    "script": "screenplay.txt", "comic": "comic_script.txt", "guide": "guide.txt",
    "talk": "script.txt", "audiobook": "novel.txt", "radio_drama": "radio_drama.txt",
    "asmr": "asmr_script.txt",
}


def _write_manuscript(eid: str, scr: dict, out: Path, form: str) -> Path:
    """Write this form's text deliverable: a rendered .md plus a plain .txt."""
    blocks = _scene_text(scr)
    title = (scr.get("working_title") or "").strip() or "未命名"
    body = _RENDERERS.get(store.form_layout(form), _render_prose)(blocks)
    (out / "manuscript.md").write_text(f"# {title}\n\n{body}", "utf-8")
    target = out / TEXT_TARGET.get(form, "script.txt")
    target.write_text(f"{title}\n\n{body}", "utf-8")
    store.write_json(eid, "assets/scenes.json", scr)
    return target


def _assemble_text(ep: dict, form: str) -> bool:
    """Text-only deliverables (novel, talk): no voice, no pictures, no video render."""
    eid = ep["id"]
    d = store.ep_dir(eid)
    assets, out = d / "assets", d / "output"
    shutil.rmtree(assets, ignore_errors=True)
    assets.mkdir(parents=True)
    out.mkdir(exist_ok=True)
    scr = store.read_json(eid, "script.json")
    target = _write_manuscript(eid, scr, out, form)
    chars = sum(len((sc.get("narration") or "")) for sc in scr.get("scenes") or [])
    v = {"size": [0, 0], "duration": 0, "checks": {
        "字數": {"ok": chars > 0, "value": f"{chars} 字"},
        "分級": {"ok": True, "value": store.RATING_LABEL.get(ep.get("rating") or "general", "")},
        "成品形態": {"ok": True, "value": store.FORM_LABEL.get(form, form) + "：不配音、不出畫面"},
    }, "plan": {}, "sources": {}}
    store.write_json(eid, "output/verify.json", v)
    _write_manifest(eid, ep, (ep.get("rating") or "general"), [], [])
    store.log(eid, f"{store.FORM_LABEL.get(form, form)}完成：{target.name}（{chars} 字）")
    return True


def _assemble_audiobook(ep: dict) -> bool:
    """Novel text plus narration: one mp3, chapter markers, and the manuscript."""
    eid = ep["id"]
    d = store.ep_dir(eid)
    assets, out = d / "assets", d / "output"
    shutil.rmtree(assets, ignore_errors=True)
    assets.mkdir(parents=True)
    out.mkdir(exist_ok=True)
    form = store.form_of(ep)
    scr = store.read_json(eid, "script.json")
    target = _write_manuscript(eid, scr, out, form)
    plan, br = sources.start(["voice"], rating=(ep.get("rating") or "general"))
    narrator = sources.Narrator(plan, br, store.log, eid,
                                total_chars=sum(len(s.get("narration") or "") for s in scr.get("scenes") or []))
    pieces, chapters, t0 = [], [], 0.0
    for i, sc in enumerate(scr.get("scenes") or []):
        store.log(eid, f"第 {i + 1} 段：配音中")
        parts = []
        for j, chunk in enumerate(media.split_for_tts(sc.get("narration") or "")):
            _src, p = narrator.say(chunk, assets / f"s{i:02d}_{j:02d}.wav", emotion="")
            parts.append(p)
        wav = media.concat_wavs(parts, assets / f"s{i:02d}.wav") if len(parts) > 1 else parts[0]
        dur = media.wav_duration(wav)
        chapters.append({"index": i, "title": (sc.get("headline") or "").strip(), "start": round(t0, 2),
                         "seconds": round(dur, 2)})
        pieces.append(wav)
        t0 += dur
    track = media.concat_wavs(pieces, assets / "narration.wav")
    mp3_name = {"audiobook": "audiobook.mp3", "radio_drama": "radio_drama.mp3",
                "asmr": "asmr.mp3"}.get(form, "audio.mp3")
    mp3 = out / mp3_name
    media.to_mp3(track, mp3)
    store.write_json(eid, "output/chapters.json", chapters)
    label = store.FORM_LABEL.get(form, form)
    v = {"size": [0, 0], "duration": round(t0, 2), "checks": {
        "配音": {"ok": bool(pieces), "value": f"{len(pieces)} 段，{t0:.1f} 秒"},
        "章節": {"ok": True, "value": f"{len(chapters)} 段"},
        "分級": {"ok": True, "value": store.RATING_LABEL.get(ep.get("rating") or "general", "")},
        "成品形態": {"ok": True, "value": f"{label}：音檔＋文字稿（{target.name}）"},
    }, "plan": plan.to_dict(), "sources": {"plan": [plan.line("voice")]}}
    store.write_json(eid, "output/verify.json", v)
    _write_manifest(eid, ep, (ep.get("rating") or "general"), [], [])
    store.log(eid, f"{label}完成：{mp3.name}（{t0:.1f} 秒，{len(chapters)} 段）")
    return True


def _assemble_gallery(ep: dict) -> bool:
    """Picture set: one image per scene, a caption file, no video render."""
    eid = ep["id"]
    d = store.ep_dir(eid)
    assets, out = d / "assets", d / "output"
    shutil.rmtree(assets, ignore_errors=True)
    assets.mkdir(parents=True)
    out.mkdir(exist_ok=True)
    scr = store.read_json(eid, "script.json")
    shots = (scr.get("scenes") or [])[:12]
    rating = (ep.get("rating") or "general").strip().lower()
    plan, br = sources.start(["visuals"], rating=rating)
    vis = store.get_settings()["visuals"]
    items: list[dict] = []
    asset_cache.take_stats()
    ep_cards, _card_errs = characters.usable_cards(list(ep.get("characters") or []), rating)
    for i, sc in enumerate(shots):
        desc = (sc.get("visual") or sc.get("headline") or "").strip()
        cards = characters.scene_cards(sc, ep_cards)
        frag = characters.prompt_fragments(cards)
        if frag:
            desc = f"{frag}, {desc}" if desc else frag
        prompt = f"{desc}, {vis.get('style_hint')}, absolutely no text, no letters, no watermark"
        seed = characters.scene_seed(1000, 0, i, cards)
        p = comfy.generate(prompt, (1080, 1080), assets / f"img{i:02d}.jpg", seed=seed)
        img_out = out / f"image_{i:02d}.jpg"
        shutil.copy(p, img_out)
        items.append({"index": i, "headline": (sc.get("headline") or "").strip(),
                      "caption": (sc.get("narration") or "").strip(),
                      "image": img_out.name, "visual": desc})
    store.write_json(eid, "output/captions.json", items)
    gallery = ["# 圖集", ""]
    for c in items:
        gallery += [f"## {c['headline'] or f'第 {c['index'] + 1} 張'}", "", c["caption"], "", f"![{c['headline']}]({c['image']})", ""]
    (out / "gallery.md").write_text("\n".join(gallery), "utf-8")
    v = {"size": [1080, 1080], "duration": 0, "checks": {
        "圖片": {"ok": bool(items), "value": f"{len(items)} 張"},
        "分級": {"ok": True, "value": store.RATING_LABEL.get(rating, rating)},
        "成品形態": {"ok": True, "value": "圖片集：圖＋圖說"},
    }, "plan": plan.to_dict(), "sources": {"plan": [plan.line("visuals")]}, "cache": asset_cache.take_stats()}
    store.write_json(eid, "output/verify.json", v)
    gen = [{"index": c["index"], "kind": "comfy", "seed": characters.scene_seed(1000, 0, c["index"],
                                                                             characters.scene_cards(shots[c["index"]], ep_cards)),
            "prompt_sha256": _prompt_hash(c["visual"]),
            "characters": [x["id"] for x in characters.scene_cards(shots[c["index"]], ep_cards)]} for c in items]
    _write_manifest(eid, ep, rating, gen, ep_cards)
    store.log(eid, f"圖片集完成：{len(items)} 張")
    return True


def st_assemble(ep: dict) -> bool:
    eid = ep["id"]
    form = store.form_of(ep)
    if form in TEXT_FORMS:
        return _assemble_text(ep, form)
    if store.is_audio_form(form):
        return _assemble_audiobook(ep)
    if form == "gallery":
        return _assemble_gallery(ep)
    d = store.ep_dir(eid)
    assets, out = d / "assets", d / "output"
    shutil.rmtree(assets, ignore_errors=True)
    assets.mkdir(parents=True)
    out.mkdir(exist_ok=True)
    scr = store.read_json(eid, "script.json")
    settings = store.get_settings()
    size = size_for(ep)
    vertical = size[1] > size[0]
    channel = store.get_channel()["name"]
    rc = settings["render"]
    engine = (rc.get("engine") or "ffmpeg").lower()
    mc = settings["music"]
    # 風格卡的設計 tokens：字卡、縮圖與 Remotion 共用同一組配色與節奏
    card = store.get_style(ep.get("style_id")) or store.get_style() or {}
    palette = style_tokens.palette_for(card)
    theme = style_tokens.theme_for(card)
    if style_tokens.music_gain(card) is not None:  # 卡片明講才覆寫，否則用全域設定
        mc = {**mc, "gain_db": style_tokens.music_gain(card)}
    sfxc = settings["sfx"]
    sfx_on = bool(sfxc.get("enabled", True))
    sfx_gain = float(sfxc.get("gain_db", -16))
    music_on = bool(mc.get("enabled", True))

    # 0) one probe of every source chain; the plan goes to the log and verify.json before any work
    # the episode's rating removes the sources it may not use (free stock footage above general)
    rating = (ep.get("rating") or "general").strip().lower()
    plan, br = sources.start(rating=rating)
    rep = sources.Report()
    asset_cache.take_stats()  # 從零開始算這一集的快取命中
    for kind in sources.KINDS:
        # the head of the chain is what the owner asked for; anything else used is a fallback
        rep.set_first(kind, (plan.chains.get(kind) or [""])[0])
        if (kind == "music" and not music_on) or (kind == "sfx" and not sfx_on):
            continue
        store.log(eid, f"來源：{plan.line(kind)}")
    store.write_json(eid, "output/verify.json",
                     {"plan": plan.to_dict(), "sources": {"plan": [plan.line(k) for k in sources.KINDS],
                                                          "fallbacks": [], "badges": [], "notes": []},
                      "checks": {}, "duration": 0, "running": True})
    if not plan.usable("voice"):
        raise media.MediaError("沒有可用的配音來源：" + plan.line("voice"))

    # 0b) paid cloud music: only when Lyria is the first usable source does the episode stop for approval
    lyria_ok = ""
    if music_on and (plan.chains.get("music") or [""])[0] == "lyria" and (plan.probes["music"].get("lyria") or {}).get("ok"):
        usd = cost.price((mc.get("lyria_model") or "lyria-3-clip-preview").strip())
        dec = cost.decide(usd)
        if dec == "deny":
            store.log(eid, f"本月雲端花費已達上限（已用 ${cost.month_sum():.2f}），Lyria 改由免費來源")
        elif dec == "need_approval" and not cost.episode_approved(eid):
            gate = float((settings.get("cost") or {}).get("per_call_approval_usd") or 0.5)
            store.log(eid, f"Lyria 每首 ${usd:.2f} 超過核准門檻 ${gate:.2f}，等你核准")
            wait(eid, "cost")
            return False
        else:
            cost.consume(eid)
            lyria_ok = "lyria"

    # 1) scene backgrounds: h3video → comfy → stock → slides, one source for every scene it can take
    scenes = scr["scenes"]
    n = len(scenes)
    vis = settings["visuals"]
    # per-episode seed offset: the same scene index in two episodes must not share a seed
    ep_seed = int(hashlib.sha1(eid.encode()).hexdigest()[:6], 16) % 100000
    shot_s = _shot_seconds(ep, vis)
    max_shots = max(1, int(vis.get("stock_max_shots", 3) or 1))
    used_clips: set[str] = set()
    recent_clips = stock.recent_keys(skip_episode=eid)
    stock_shots: dict[int, list[dict]] = {}
    # characters: the episode's cast, each with a fixed appearance and a stable seed offset
    ep_cards, card_errors = characters.usable_cards(list(ep.get("characters") or []), rating)
    if card_errors and rating != "general":
        # a restricted episode may not go on with a character that fails the attestations
        raise media.MediaError("角色卡有問題，這一集不能繼續：" + "；".join(card_errors))
    for why in card_errors:
        store.log(eid, f"角色：{why}")
    used_cards: dict[int, list[dict]] = {}
    # what was actually generated per scene, for the manifest (models, seeds, prompt hashes)
    gen_log: list[dict] = []

    def _scene_cards(sc: dict, i: int) -> list[dict]:
        """The characters this scene shows (by name or id), plus the fixed description text."""
        used = characters.scene_cards(sc, ep_cards)
        used_cards[i] = used
        return used

    def _h3(sc: dict, i: int) -> dict | None:
        cards = _scene_cards(sc, i)
        desc = (sc.get("visual") or sc.get("headline") or "").strip()
        frag = characters.prompt_fragments(cards)
        if frag:
            desc = f"{frag}, {desc}" if desc else frag
        secs = len(re.sub(r"\s", "", sc["narration"])) / 4.6 + 0.7
        seed = characters.scene_seed(2000, ep_seed, i, cards)
        try:
            p = h3video.generate(desc, size, secs, assets / f"v{i:02d}.mp4", i=i, seed=seed)
        except comfy.ComfyError as e:
            if getattr(e, "kind", "") == "connection":
                br.trip("h3video")
                br.trip("comfy")  # same server: do not queue stills behind a dead ComfyUI
            raise
        gen_log.append({"index": i, "kind": "h3video", "seed": seed, "prompt_sha256": _prompt_hash(desc),
                        "characters": [c["id"] for c in cards]})
        store.log(eid, f"畫面 {i + 1}/{n} 影片就緒")
        return {"kind": "h3video", "path": p}

    def _comfy(sc: dict, i: int) -> dict | None:
        cards = _scene_cards(sc, i)
        desc = (sc.get("visual") or sc.get("headline") or "").strip()
        frag = characters.prompt_fragments(cards)
        if frag:
            desc = f"{frag}, {desc}" if desc else frag
        prompt = f"{desc}, {vis.get('style_hint')}, absolutely no text, no letters, no watermark"
        seed = characters.scene_seed(1000, ep_seed, i, cards)
        try:
            p = comfy.generate(prompt, size, assets / f"bg{i:02d}.jpg", seed=seed)
        except comfy.ComfyError as e:
            if getattr(e, "kind", "") == "connection":
                br.trip("comfy")
            raise
        gen_log.append({"index": i, "kind": "comfy", "seed": seed, "prompt_sha256": _prompt_hash(prompt),
                        "characters": [c["id"] for c in cards]})
        return {"kind": "comfy", "path": p}

    def _stock(sc: dict, i: int) -> dict | None:
        q = stock.scene_query(sc)
        est = len(re.sub(r"\s", "", sc.get("narration") or "")) / 4.6 + 0.7
        want = min(max_shots, max(1, round(est / shot_s)))
        got = stock.fetch(q, vertical, n=want, exclude=used_clips, recent=recent_clips, seed=f"{eid}-{i}")
        if not got:
            store.log(eid, f"畫面 {i + 1} 找不到素材（{q or '無關鍵詞'}）")
            return None
        shots = got.get("shots") or [got]
        used_clips.update(s.get("key") or "" for s in shots)
        stock_shots[i] = shots
        return {"kind": "stock", "path": got["path"], "meta": got}

    backgrounds = sources.visual_batches(plan, br, scenes, vertical,
                                         {"h3video": _h3, "comfy": _comfy, "stock": _stock}, store.log, eid, rep)
    vids = {i: b["path"] for i, b in backgrounds.items() if b["kind"] == "h3video"}
    bgs = {i: b["path"] for i, b in backgrounds.items() if b["kind"] == "comfy"}
    clip_bgs = {i: b["path"] for i, b in backgrounds.items() if b["kind"] == "stock"}
    # credits go to assets/sources.json as plain JSON: one row per clip, without the local cache Path
    stock_sources = [{k: (str(v) if isinstance(v, Path) else v) for k, v in sh.items()}
                     for i in sorted(stock_shots) for sh in stock_shots[i]]
    if stock_sources:
        stock.save_sources(assets, stock_sources)
        stock.mark_used([r.get("key") for r in stock_sources], eid)
        multi = sum(1 for v in stock_shots.values() if len(v) > 1)
        store.log(eid, f"實拍素材：{len(stock_sources)} 支不重複的片段，{multi} 個畫面切成多鏡頭（每鏡約 {shot_s:g} 秒）")
    if (vids or bgs) and vis.get("free_after", True):
        comfy.free()
        store.log(eid, "已請 ComfyUI 釋放模型記憶體")

    # 2) narration, subtitles, per-scene clips
    per_emo = bool(settings["tts"].get("per_scene_emotion"))
    narrator = sources.Narrator(plan, br, store.log, eid,
                                total_chars=sum(len(sc["narration"]) for sc in scenes))
    if narrator.cur == "audiocpp":
        try:  # say it up front instead of letting every chunk fail with a 500 first
            h = media.tts_health()
            if h.get("needs_voice_ref"):
                store.log(eid, f"配音：{h['detail']}")
        except Exception:  # noqa: BLE001 - a health probe must never block assembly
            pass
    clips, all_cues, t0 = [], [], 0.0
    durs: list[float] = []
    rm_imgs: list[str] = []
    used_sfx, missing_sfx = 0, set()
    sfx_tried: set[str] = set()
    sfx_miss: dict[str, int] = {}
    for i, sc in enumerate(scenes):
        # Qwen3 的語氣指令會把聲音帶走（同一段文字換語氣聽起來像換人）；逐段情緒要使用者主動打開才套用
        emo = sc.get("emotion", "") if per_emo else ""
        store.log(eid, f"畫面 {i + 1}/{n}：配音中" + (f"（{emo}）" if emo else ""))
        parts = []
        for j, chunk in enumerate(media.split_for_tts(sc["narration"])):
            src, p = narrator.say(chunk, assets / f"s{i:02d}_{j:02d}.wav", emotion=emo)
            rep.use("voice", src)
            parts.append(p)
        wav = media.concat_wavs(parts, assets / f"s{i:02d}.wav") if len(parts) > 1 else parts[0]
        dur = media.wav_duration(wav)
        # alignment needs audio.cpp; other voices fall back to the character-count estimate
        words = media.align(wav, sc["narration"]) if br.ok("audiocpp") and narrator.cur == "audiocpp" else None
        cues = media.cues_for_scene(sc["narration"], words, dur, 12 if vertical else 22)
        sc["_aligned"] = bool(words)
        sc["_voice"] = narrator.cur
        all_cues += [{**c, "start": c["start"] + t0, "end": c["end"] + t0} for c in cues]
        img = assets / f"s{i:02d}.jpg"
        if i in vids:
            sc["_visual"] = "h3video"
        elif i in clip_bgs:
            sc["_visual"] = "stock"
        elif i in bgs:
            render.scene_with_bg(sc, size, bgs[i], img, channel, i, n, palette=palette)
            sc["_visual"] = "comfy"
        else:
            render.slide(sc, size, img, channel, i, n, palette=palette)
            sc["_visual"] = "slide"
            rep.use("visuals", "slides")
            if rep.wanted("visuals", plan) != "slides":
                rep.note(f"畫面 {i + 1} 最後用字卡（前面的來源都沒成功）")
        if engine == "remotion":
            # the React composition draws the text itself, so it needs a text-free plate
            rm = assets / f"p{i:02d}.jpg"
            if i in vids:
                media.frame(vids[i], 1.0, rm)  # Remotion gets a still from the clip
            elif i in clip_bgs:
                media.frame(clip_bgs[i], 1.0, rm)  # Remotion gets a still from the footage
            elif i in bgs:
                shutil.copy2(bgs[i], rm)
            else:
                render.plate(sc, size, rm, i, palette=palette)
            rm_imgs.append(rm.name)
        tag = (sc.get("sfx") or "").strip().lower()
        fx = sfx.pick(tag, f"{eid}-{i}") if (sfx_on and tag) else None
        if not fx and sfx_on and tag and "freesound" in plan.chains.get("sfx", []):
            # library miss: top that one tag up from Freesound now, then pick again
            if plan.probes.get("sfx", {}).get("freesound", {}).get("ok") and \
                    sources.fill_sfx_tag(tag, br, sfx_tried, store.log, eid, sfx_miss):
                fx = sfx.pick(tag, f"{eid}-{i}")
                if fx:
                    rep.use("sfx", "freesound")
        if fx:
            used_sfx += 1
            sc["_sfx"] = fx.name
        elif tag:
            missing_sfx.add(tag)
            sc.pop("_sfx", None)
        if i in vids:
            amb = h3video.cfg().get("ambient_gain_db", -14)
            clip_dur = media.scene_clip_video(vids[i], wav, assets / f"s{i:02d}.mp4", size,
                                              sfx=fx, sfx_gain=sfx_gain,
                                              bg_audio_gain=None if amb is None or float(amb) <= -60 else float(amb))
        elif i in clip_bgs:
            bg = clip_bgs[i]
            shots = stock_shots.get(i) or []
            if len(shots) > 1:
                total = media.wav_duration(wav) + 0.35
                use = shots[:min(len(shots), max(1, round(total / shot_s)))]
                if len(use) > 1:
                    bg = media.montage(use, total, assets / f"m{i:02d}.mp4", size, seed=f"{eid}-{i}")
            clip_dur = media.scene_clip_video(bg, wav, assets / f"s{i:02d}.mp4", size,
                                              sfx=fx, sfx_gain=sfx_gain)
        else:
            clip_dur = media.scene_clip(img, wav, assets / f"s{i:02d}.mp4", sfx=fx, sfx_gain=sfx_gain)
        clips.append(assets / f"s{i:02d}.mp4")
        durs.append(clip_dur)
        t0 += clip_dur
        # per-step check: narration length vs. text length (catches truncated or runaway TTS)
        rate = len(re.sub(r"\s", "", sc["narration"])) / max(dur, 0.1)
        if not 2.0 <= rate <= 9.0:
            store.log(eid, f"⚠ 畫面 {i + 1} 語速異常：{rate:.1f} 字/秒（可能漏念或拖長）")
            sc["_rate_warning"] = round(rate, 1)
    store.write_json(eid, "assets/scenes.json", scr)
    if missing_sfx:
        store.log(eid, "音效庫沒有這些標籤，那些畫面只留旁白：" + "、".join(sorted(missing_sfx)))
    ass = media.write_ass(all_cues, size, assets / "subs.ass")
    media.write_srt(all_cues, out / "subtitles.srt")

    # 3) background music: audiocpp → openverse → lyria, cached per provider/style/length
    bgm, bgm_note = None, "已關閉"
    music_src = ""
    if music_on:
        style = music.style_of(scr)
        try:
            bgm, music_src = sources.pick_music(plan, br, t0, style, eid, store.log, preapproved=lyria_ok,
                                                report=rep)
            rep.use("music", music_src)
            bgm_note = f"{sources.LABEL.get(music_src, music_src)}：{music.duration(bgm):.0f} 秒，" \
                       f"{mc.get('gain_db', -20)} dB" + ("，自動閃避旁白" if mc.get("duck", True) else "")
            store.log(eid, f"背景音樂就緒（{sources.LABEL.get(music_src, music_src)}）：{bgm.name}")
        except music.MusicError as e:
            bgm_note = f"所有音樂來源都失敗，成片不加音樂：{e}"
            store.log(eid, bgm_note)

    # 4) keep license/attribution for downloaded audio (Freesound / Jamendo / Openverse are often CC BY)
    audio_rows: list[dict] = []
    for sc in scr.get("scenes") or []:
        name = sc.get("_sfx")
        if not name:
            continue
        side = sfx.lib_dir() / f"{name}.json"
        if side.exists():
            try:
                audio_rows.append(json.loads(side.read_text("utf-8")))
            except (ValueError, OSError):
                pass
    if bgm:
        meta = music.attribution(bgm)
        if meta:
            audio_rows.append(meta)
    if audio_rows:
        store.write_json(eid, "assets/audio_credits.json", audio_rows)

    store.log(eid, "合成成片、燒字幕、音量正規化")
    final_note = "ffmpeg"
    if engine == "remotion":
        try:
            final = _render_remotion(eid, clips, scr["scenes"], durs, all_cues, size, assets, out / "final.mp4",
                                     bgm, t0, mc, channel, rm_imgs,
                                     videos=[f"s{i:02d}.mp4" if (i in vids or i in clip_bgs) and rc.get("remotion_video", True)
                                             else "" for i in range(n)],
                                     theme=theme)
            final_note = "Remotion"
            store.log(eid, "Remotion 渲染完成")
        except Exception as e:
            if not rc.get("fallback_ffmpeg", True):
                raise
            store.log(eid, f"Remotion 失敗，退回 ffmpeg：{e}")
            final = _render_ffmpeg(clips, ass, out / "final.mp4", assets, bgm, t0, mc)
    else:
        final = _render_ffmpeg(clips, ass, out / "final.mp4", assets, bgm, t0, mc)
    v = media.verify_video(final, size, t0, assets,
                           slideshow_risk_max=float(store.get_settings()["pipeline"].get("slideshow_risk_max", 0.7)))
    aligned = sum(1 for s in scr["scenes"] if s.get("_aligned"))
    rate_warn = [i + 1 for i, s in enumerate(scr["scenes"]) if s.get("_rate_warning")]
    v["checks"]["字幕對齊"] = {"ok": aligned == n, "value": f"{aligned}/{n} 個畫面用強制對齊，其餘按字數估算"}
    v["checks"]["語速"] = {"ok": not rate_warn, "value": "正常" if not rate_warn else f"畫面 {rate_warn} 異常"}
    parts = []
    if vids:
        parts.append(f"MiniMax-H3 影片 {len(vids)} 段")
    if clip_bgs:
        parts.append(f"實拍素材 {len(clip_bgs)} 段")
    if bgs:
        parts.append(f"ComfyUI 生圖 {len(bgs)} 張")
    slides = n - len(vids) - len(clip_bgs) - len(bgs)
    if slides:
        parts.append(f"字卡 {slides} 張")
    v["checks"]["畫面來源"] = {"ok": True, "value": ("、".join(parts) or "字卡")}
    # rating gate: a restricted source must never have been used, and the plan must show the exclusion
    used_visuals = set(rep.used.get("visuals") or {})
    blocked_used = sorted(used_visuals & set(sources.RATING_BLOCKED.get(rating, set())))
    excluded = plan.excluded.get("visuals") or []
    rating_bits = [store.RATING_LABEL.get(rating, rating)]
    if excluded:
        rating_bits.append("已排除 " + "、".join(sources.LABEL.get(s, s) for s in excluded))
    if blocked_used:
        rating_bits.append("但用了 " + "、".join(sources.LABEL.get(s, s) for s in blocked_used))
    v["checks"]["分級"] = {"ok": not blocked_used,
                            "value": "；".join(rating_bits)}

    v["checks"]["音效"] = {"ok": True, "value": (f"{used_sfx}/{n} 個畫面有音效" if sfx_on else "已關閉")}
    v["checks"]["背景音樂"] = {"ok": bool(bgm) or not music_on, "value": bgm_note}
    v["checks"]["成片引擎"] = {"ok": True, "value": "Remotion 動畫" if final_note == "Remotion" else "ffmpeg 字幕"}
    # narration source: a different voice is not a broken film, but the owner must see it
    voices: dict[str, int] = {}
    for sc in scr["scenes"]:
        if sc.get("_voice"):
            voices[sc["_voice"]] = voices.get(sc["_voice"], 0) + 1
    first_voice = rep.wanted("voice", plan)
    voice_parts = [f"{sources.LABEL.get(s, s)} {c}/{n}" for s, c in voices.items()]
    fallback_voice = any(s != first_voice for s in voices)
    v["checks"]["配音來源"] = {
        "ok": not fallback_voice,
        "value": "、".join(voice_parts) + ("（音色與原設定不同，字幕改用字數估時）" if fallback_voice else ""),
    }
    badges = rep.badges(plan, n)
    for b in badges:
        store.log(eid, f"降級：{b['label']}：{b['text']}")
    for nt in rep.notes:
        store.log(eid, nt)
    v["sources"] = {"plan": [plan.line(k) for k in sources.KINDS if plan.chains.get(k)],
                    "badges": badges,
                    "fallbacks": {k: rep.fallbacks(k, plan) for k in sources.KINDS if rep.used.get(k)},
                    "voice": {"used": voices, "first": first_voice, "fallback": fallback_voice,
                              "reason": narrator.reason},
                    "music": music_src, "notes": rep.notes,
                    "breaker_open": br.open_sources()}
    v["plan"] = plan.to_dict()
    cache = asset_cache.take_stats()
    v["cache"] = cache
    if cache["hit"]:
        v["checks"]["生成快取"] = {"ok": True,
                               "value": f"命中 {cache['hit']} 份、新生成 {cache['miss']} 份，省下 {cache['saved_mb']} MB 重算"}
    schema_res = _schema_gate(eid, "verify", v, "成片報告")
    if schema_res is not None:
        v["schema"] = {"ok": schema_res["ok"], "errors": schema_res["errors"]}
    store.write_json(eid, "output/verify.json", v)
    _write_manifest(eid, ep, rating, gen_log, ep_cards)
    ep = store.get_episode(eid)
    ep["checks"]["assemble"] = {"ok": all(c["ok"] for c in v["checks"].values()), "value": f"{v['duration']:.1f} 秒"}
    store.save_episode(ep)
    store.log(eid, "成片完成：" + "；".join(f"{k} {'✓' if c['ok'] else '✗'} {c['value']}" for k, c in v["checks"].items()))
    return True


def _prompt_hash(text: str) -> str:
    """A hash of a generation prompt, so a film can be reproduced (or retracted) later."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _write_manifest(eid: str, ep: dict, rating: str, gen_log: list[dict], ep_cards: list[dict]) -> None:
    """Record what generated this film: models, characters, seeds and prompt hashes."""
    vis = store.get_settings()["visuals"]
    h3 = store.get_settings()["h3video"]
    used_kinds = {g["kind"] for g in gen_log}
    models = []
    if "comfy" in used_kinds:
        models.append({"kind": "comfy", "unet": vis.get("unet"), "clip": vis.get("clip"),
                       "clip_type": vis.get("clip_type"), "vae": vis.get("vae"),
                       "lora": vis.get("lora"), "lora_strength": vis.get("lora_strength"),
                       "negative": vis.get("negative")})
    if "h3video" in used_kinds:
        models.append({"kind": "h3video", "unet": h3.get("unet"), "clip": h3.get("clip"),
                       "vae": h3.get("vae"), "audio_vae": h3.get("audio_vae"),
                       "lora": h3.get("lora"), "recipe": h3.get("recipe")})
    llm_cfg = store.get_settings()["llm"]
    manifest = {
        "episode_id": eid,
        "mode": ep.get("mode") or "news",
        "rating": rating,
        "created": time.time(),
        "models": models,
        "llm": {"provider": llm.provider_for("script", llm_cfg), "model": llm_cfg.get("claude_model") or llm_cfg.get("openai_model")},
        "characters": [{"id": c["id"], "name": c["name"], "description_sha256": _prompt_hash(c.get("description") or ""),
                        "seed_base": characters.seed_offset(c)} for c in ep_cards],
        "scenes": gen_log,
    }
    _schema_gate(eid, "manifest", manifest, "生成履歷")
    store.write_json(eid, "assets/manifest.json", manifest)


def _source_urls(ep: dict) -> list[str]:
    """Owner links first, then links the agent found itself; http(s) only, no repeats."""
    seen, out = set(), []
    for u in list(ep.get("source_urls") or []) + list(ep.get("auto_source_urls") or []):
        u = str(u).strip()
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _with_links(text, urls: list[str], tags: list[str]) -> str:
    """Make sure the body text carries the source links and hashtags the model may have left out."""
    body = str(text or "").rstrip()
    missing = [u for u in urls if u not in body]
    if missing:
        head = "\n" if any(u in body for u in urls) else "\n\n來源連結：\n"
        body += head + "\n".join(missing)
    if tags and not all(t in body for t in tags):
        body += "\n\n" + " ".join(tags)
    return body.strip()


def _finish_package(pk: dict, urls: list[str]) -> None:
    """Links and hashtags go into the description and the FB post body (not only metadata).
    FB gets at most 3 links to keep the post short."""
    tags = [str(t).strip() for t in (pk.get("hashtags") or []) if str(t).strip()]
    pk["description"] = _with_links(pk.get("description"), urls, tags)
    pk["fb_post"] = _with_links(pk.get("fb_post"), urls[:3], tags)


def st_package(ep: dict) -> bool:
    eid = ep["id"]
    if ep.get("package_choice"):
        return True
    cfg = store.get_settings()["pipeline"]
    scr = store.read_json(eid, "script.json")
    urls = _source_urls(ep)
    rating = (ep.get("rating") or "general").strip().lower()
    restricted = rating != "general"
    sys, pr = prompts.package(ep, scr, cfg["title_count"], cfg["thumbnail_count"], urls)
    pk = llm.complete_json("package", sys, pr)
    _finish_package(pk, urls)
    for t in pk.get("titles") or []:
        if isinstance(t, dict):
            t["warnings"] = editorial.title_lint(t.get("text", ""))
    d = store.ep_dir(eid)
    shutil.rmtree(d / "thumbs", ignore_errors=True)
    shutil.rmtree(d / "carousel", ignore_errors=True)
    thumbs = []
    card_palette = style_tokens.palette_for(store.get_style(ep.get("style_id")) or store.get_style() or {})
    for i, t in enumerate(pk.get("thumbnails", [])[: cfg["thumbnail_count"]]):
        p = render.thumbnail(t.get("main", ""), t.get("sub", ""), t.get("theme", "dark"), i, d / "thumbs" / f"thumb_{i}.jpg",
                             vertical=ep["format"] == "short", accent_rgb=card_palette[1])
        thumbs.append({**t, "file": str(p.relative_to(store.DATA))})
    pk["thumbnails"] = thumbs
    cards, car = [], [] if restricted else (pk.get("carousel") or [])
    for i, c in enumerate(car):
        p = render.carousel_card(c.get("heading", ""), c.get("body", ""), i, len(car), d / "carousel" / f"card_{i}.jpg",
                                 store.get_channel()["name"])
        cards.append({**c, "file": str(p.relative_to(store.DATA))})
    pk["carousel"] = cards
    if restricted:
        # a restricted episode has no carousel and no Facebook post: those have nowhere to go
        pk.pop("fb_post", None)
        pk["restricted"] = True
        store.log(eid, f"分級 {store.RATING_LABEL.get(rating, rating)}：不產生 IG 輪播與 Facebook 貼文")
    srcs_p = d / "assets" / "sources.json"
    if srcs_p.exists():
        try:
            rows = json.loads(srcs_p.read_text("utf-8"))
            if rows:
                pk["description"] = (pk.get("description") or "").rstrip() + "\n\n實拍素材來源：\n" + stock.credits(rows)
        except (ValueError, OSError):
            pass
    creds_p = d / "assets" / "audio_credits.json"
    if creds_p.exists():
        try:
            txt = stock_audio.credits(json.loads(creds_p.read_text("utf-8")))
            if txt:
                pk["description"] = (pk.get("description") or "").rstrip() + "\n\n音樂與音效來源：\n" + txt
        except (ValueError, OSError):
            pass
    store.write_json(eid, "package.json", pk)
    wait(eid, "package")
    return False


def st_review(ep: dict) -> bool:
    if ep.get("approved"):
        return True
    wait(ep["id"], "approval")
    return False


def st_approved(ep: dict) -> bool:
    eid = ep["id"]
    d = store.ep_dir(eid)
    pub = d / "publish"
    shutil.rmtree(pub, ignore_errors=True)
    pub.mkdir()
    pk = store.read_json(eid, "package.json")
    ch = ep["package_choice"]
    rating = (ep.get("rating") or "general").strip().lower()
    restricted = rating != "general"
    form = store.form_of(ep)
    # only a video form has a film and subtitles to ship; the others ship their own deliverables
    if form == "video":
        shutil.copy(d / "output" / "final.mp4", pub / "video.mp4")
        shutil.copy(d / "output" / "subtitles.srt", pub / "subtitles.srt")
    elif form == "gallery":
        for img in sorted((d / "output").glob("image_*.jpg")):
            shutil.copy(img, pub / img.name)
        for extra in ("captions.json", "gallery.md"):
            if (d / "output" / extra).exists():
                shutil.copy(d / "output" / extra, pub / extra)
    else:
        # text forms ship their rendered text; audio forms add the track and its chapters
        for extra in (*_form_outputs(form), "manuscript.md", "chapters.json"):
            src = d / "output" / extra
            if src.exists():
                shutil.copy(src, pub / extra)
    if pk.get("thumbnails"):
        shutil.copy(store.DATA / pk["thumbnails"][ch["thumb"]]["file"], pub / "thumbnail.jpg")
    meta = {"title": ch["title"], "description": pk.get("description", ""), "hashtags": pk.get("hashtags", []),
            "fb_post": pk.get("fb_post", ""), "schedule": ep.get("schedule"),
            "platforms": store.get_channel()["platforms"]}
    tags = [str(t).strip() for t in (pk.get("hashtags") or []) if str(t).strip()]
    tag_line = " ".join(tags[:6])
    caption = f"{ch['title']}\n\n{tag_line}".rstrip()
    if restricted:
        # restricted episode: film, subtitles, thumbnail, metadata and a compliance checklist only.
        # No carousel cards, no Facebook post, no shorts platform captions.
        meta.pop("fb_post", None)
        meta["contentRating"] = rating
        meta["rating_label"] = store.RATING_LABEL.get(rating, rating)
        meta["ai_generated"] = True
        meta["ai_disclosure"] = "本片由 AI 生成（內容工廠），含 AI 生成的畫面與配音。"
        meta["platforms"] = []
        meta["distribution"] = "local-only"
        (pub / "CHECKLIST.md").write_text(_restricted_checklist(ep, rating), "utf-8")
        store.log(eid, f"分級 {store.RATING_LABEL.get(rating, rating)}：發布包不含輪播、貼文與 shorts 文案")
    elif form == "video":
        for c in pk.get("carousel", []):
            shutil.copy(store.DATA / c["file"], pub / Path(c["file"]).name)
        # short-form package: a 9:16 copy plus platform captions (upload is still manual)
        shorts = pub / "shorts"
        shorts.mkdir(exist_ok=True)
        if ep["format"] == "short":
            shutil.copy(d / "output" / "final.mp4", shorts / "vertical_9x16.mp4")
        (shorts / "caption_tiktok.txt").write_text(caption[:2100], "utf-8")
        (shorts / "caption_instagram.txt").write_text(caption[:2100], "utf-8")
        meta["shorts"] = {"vertical": ep["format"] == "short", "caption_tiktok": caption[:2100],
                          "caption_instagram": caption[:2100]}
    (pub / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")
    desc = pk.get("description", "")
    # old packages kept hashtags only in the metadata: append them then, but never twice
    tail = "" if not tags or all(t in desc for t in tags) else " ".join(tags)
    (pub / "description.txt").write_text(f"{ch['title']}\n\n{desc}" + (f"\n\n{tail}" if tail else ""), "utf-8")
    store.update_episode(eid, status="done", waiting_for=None)
    store.log(eid, f"已核准，發布包輸出到 {pub}")
    return True


def _restricted_checklist(ep: dict, rating: str) -> str:
    """The compliance checklist that ships with a restricted episode's publish package."""
    label = store.RATING_LABEL.get(rating, rating)
    return f"""# 發布前檢查清單（分級：{label}）

這個發布包只留在本機，**不支援自動上傳**到任何平台。YouTube、Instagram、Facebook 與 TikTok 的社群規範都禁止這類內容，
而且 YouTube Data API 沒有可寫的 18+ 欄位（設年齡限制不等於允許上架），所以程式不會自動上傳。

- [ ] 內容沒有未成年角色、沒有未成年相關描寫
- [ ] 內容沒有寫入未經同意的真人（長相、聲音、真實事件）
- [ ] 角色卡都有成年宣告；用到真人照片的都有附同意文件（model_release）
- [ ] 沒有用免費實拍素材（Pexels／Pixabay）的授權涵蓋這類用途
- [ ] 這支片子只在你能控制的地方發布（自己的硬碟、私人頻道、需要另外申請的成人平台）
- [ ] 知道下架流程：刪掉 `publish/` 與 `data/episodes/{ep['id']}/` 即可

稽核紀錄：`assets/manifest.json` 記了模型、角色、種子與提示詞雜湊，需要重現或下架時看這份。
AI 生成揭露：本片由 AI 生成（內容工廠），含 AI 生成的畫面與配音。
"""


RUNNERS = {"sources": st_sources, "brief": st_brief, "script": st_script, "critique": st_critique,
           "storyboard": st_storyboard,
           "assemble": st_assemble, "package": st_package, "review": st_review, "approved": st_approved}


# statuses that mean "waiting on the NSFW switch", not on a person
PAUSED = "paused"


def _paused_by_nsfw(ep: dict) -> bool:
    """A restricted episode does not run while the switch is off."""
    return store.is_restricted(ep) and not store.nsfw_enabled()


def run_episode(eid: str) -> None:
    ep = store.get_episode(eid)
    stage = ep["stage"]
    if _paused_by_nsfw(ep):
        _pause_for_nsfw(eid)
        return
    while True:
        ep = store.get_episode(eid)
        if _paused_by_nsfw(ep):
            # the switch was flipped mid-run: stop before the next stage does any work
            _pause_for_nsfw(eid)
            return
        # a text-only form has nothing to storyboard, voice or assemble as a video
        if stage == "storyboard" and not _form_needs(ep, "visual"):
            store.log(eid, f"{store.FORM_LABEL.get(store.form_of(ep), '')}形態：跳過分鏡")
            stage = STAGES[STAGES.index(stage) + 1]
            continue
        set_stage(eid, stage)
        ok = RUNNERS[stage](store.get_episode(eid))
        if not ok:
            return
        i = STAGES.index(stage)
        if i + 1 >= len(STAGES):
            return
        stage = STAGES[i + 1]


def _pause_for_nsfw(eid: str) -> None:
    """Stop a restricted episode without losing where it was, so turning the switch back on resumes it."""
    ep = store.get_episode(eid)
    if ep.get("status") == PAUSED:
        return
    store.update_episode(eid, status=PAUSED, waiting_for=None, nsfw_paused=True)
    store.log(eid, f"限制級內容已關閉，暫停在「{STAGE_LABEL.get(ep.get('stage'), ep.get('stage'))}」；"
                   f"打開 NSFW 開關後會從這裡繼續")


def resume_paused() -> int:
    """Re-queue every episode the switch paused. Returns how many were resumed."""
    n = 0
    for ep in store.list_episodes(include_hidden=True):
        if ep.get("status") == PAUSED and ep.get("nsfw_paused"):
            store.update_episode(ep["id"], status="queued", nsfw_paused=False)
            store.log(ep["id"], "NSFW 開關已打開，繼續執行")
            enqueue("episode", ep["id"])
            n += 1
    return n


def _form_needs(ep: dict, what: str) -> bool:
    """Whether this episode's content form needs voice / visual work."""
    return bool(store.FORM_NEEDS.get(store.form_of(ep), {}).get(what, True))


def _save_radar_state(status: str, message: str, *, started: float | None = None,
                      added: int = 0, failed: list[dict] | None = None,
                      error: str | None = None) -> None:
    store.save_radar_state({
        "status": status,
        "message": message,
        "started": started,
        "finished": time.time() if status != "running" else None,
        "added": added,
        "failed_urls": failed or [],
        "error": error,
    })


def radar_rows(text: str) -> list[dict]:
    """Scored radar topics from prepared seed text (raises llm.LLMError)."""
    rng = store.get_settings()["pipeline"]
    lo, hi = rng["radar_min"], rng["radar_max"]
    rows = None
    if rng.get("radar_scoring", True):
        rows = editorial.radar_scored(text, lo, hi, rng)
    if rows is None:  # scoring off: keep the old single-pass radar
        sys, pr = prompts.radar(text, lo, hi)
        data = llm.complete_json("radar", sys, pr)
        rows = [t for t in data.get("topics", []) if isinstance(t, dict)][:hi]
    return rows


def add_radar_cards(rows: list[dict], kind: str = "radar", source: str = "") -> None:
    with store._lock:
        items = store.all_ideas()
        now = time.time()
        for t in reversed(rows):  # keep the ranking with the best on top
            t["found"] = now
            t["kind"] = kind
            if source and not str(t.get("source") or "").strip():
                t["source"] = source
            # a scanned topic needs its rating too, or the switch would not hide it
            if not str(t.get("rating") or "").strip():
                from . import suggest as _suggest
                t["rating"] = _suggest.judge_rating(str(t.get("title") or ""), str(t.get("why") or ""))[0]
            items.insert(0, t)
        store.save_radar(items)


def run_radar(seeds: str) -> None:
    started = time.time()
    _save_radar_state("running", "正在抓取線索與整理候選…", started=started)
    urls = re.findall(r"https?://\S+", seeds)
    seed_text = re.sub(r"https?://\S+", " ", seeds).strip()
    fetched = []
    for u in urls[:8]:
        res = fetch_page(u, 3000)
        res["url"] = u
        fetched.append(res)
    failed = [{"url": f["url"], "reason": f["reason"] + (f"；{f['note']}" if f.get("note") else "")}
              for f in fetched if not f["ok"]]
    # YouTube results carry their own advice; "paste an article URL" only fits web pages
    web_failed = [f for f in failed if not yt_page.is_youtube_url(f["url"])]
    notes = [f"{f['url']}：{f['note']}" for f in fetched if f["ok"] and f.get("note")]
    if urls and not any(f["ok"] for f in fetched) and len(seed_text) < 10:
        detail = "；".join(f"{f['url']}（{f['reason']}）" for f in failed[:3])
        msg = f"抓不到任何連結內容：{detail}。"
        if web_failed and "具體文章網址" not in detail:
            msg += "請改貼具體文章網址，或把重點貼進線索欄。"
        _save_radar_state("error", msg, started=started, failed=failed, error=msg)
        return
    blocks = [seeds]
    for f in fetched:
        blocks.append(f"## {f['url']}\n" + (f["text"] if f["ok"] else f"（抓取失敗：{f['reason']}）"))
    text = "\n\n".join(blocks)
    try:
        rows = radar_rows(text)
    except llm.LLMError as e:
        msg = f"模型呼叫失敗（{type(e).__name__}）：{e}"
        _save_radar_state("error", msg, started=started, failed=failed, error=msg)
        return
    if not rows:
        msg = "掃描完成，但模型沒有抽出候選。"
        if failed:
            msg += f"另有 {len(failed)} 個連結抓不到。"
            if web_failed and "具體文章網址" not in " ".join(f["reason"] for f in web_failed):
                msg += "請改貼具體文章網址，或把重點貼進線索欄。"
        if notes:
            msg += "注意：" + "；".join(notes) + "。"
        _save_radar_state("empty", msg, started=started, failed=failed)
        return
    add_radar_cards(rows)
    msg = f"新增 {len(rows)} 張候選卡。"
    if failed:
        msg += f"另有 {len(failed)} 個連結抓不到，已用其他線索完成掃描。"
    if notes:
        msg += "注意：" + "；".join(notes) + "。"
    _save_radar_state("ok", msg, started=started, added=len(rows), failed=failed)


def run_insights_analyze() -> None:
    eps = store.list_episodes()
    ep_payload = []
    for ep in eps:
        ms = store.read_json(ep["id"], "metrics.json", [])
        if not ms:
            continue
        style_card = store.get_style(ep.get("style_id"))
        ep_payload.append({
            "title": (ep.get("package_choice") or {}).get("title") or ep["topic"],
            "format": ep.get("format"),
            "direction": (ep.get("direction") or {}).get("angle", ""),
            "style": style_card["name"] if style_card else "",
            "metrics": ms,
        })
    if not ep_payload:
        cur = store.get_insights_summary()
        store.save_insights_summary({**cur, "analyzing": False, "error": "請先錄入至少一筆成效數據"})
        return
    active_rules = [p for p in store.get_prefs() if p.get("status", "active") == "active"]
    payload = {"episodes": ep_payload, "active_rules": [{"category": r["category"], "rule": r["rule"]} for r in active_rules]}
    sys, pr = prompts.analyze_insights(payload)
    res = llm.complete_json("analyze_insights", sys, pr)
    headline = str(res.get("headline") or "").strip()
    store.save_insights_summary({
        "headline": headline,
        "updated": time.time(),
        "analyzing": False,
        "error": None,
    })
    for sug in (res.get("suggestions") or [])[:4]:
        if not isinstance(sug, dict):
            continue
        rule = str(sug.get("rule") or "").strip()
        if not rule:
            continue
        cat = str(sug.get("category") or "").strip()
        if cat not in store.PREF_CATS:
            cat = "選題"
        evidence = str(sug.get("evidence") or "").strip()
        store.add_pref(cat, rule, status="proposed", source="insights", evidence=evidence)


# ---------- user decisions ----------

def choose_direction(eid: str, direction_id: str, notes: str) -> None:
    brief = store.read_json(eid, "brief.json") or {}
    d = next((x for x in brief.get("directions") or [] if x.get("id") == direction_id), None)
    if d is None:
        raise ValueError(f"沒有方向 {direction_id or '（空）'}")
    store.update_episode(eid, direction=d, direction_notes=notes, stage="script")
    store.log(eid, f"使用者選方向 {direction_id}")
    enqueue("episode", eid)


def sources_decision(eid: str, notes: str, new_urls: list[str], proceed: bool) -> None:
    """Owner answers the source gate: add material (refetch) or proceed with a warning."""
    ep = store.get_episode(eid)
    notes = (notes or "").strip()
    urls = [u.strip() for u in new_urls if str(u).strip().startswith("http")]
    merged = list(dict.fromkeys(list(ep.get("source_urls") or []) + urls))
    patch = {"source_urls": merged, "stage": "sources"}
    if notes:
        old = (ep.get("notes") or "").strip()
        patch["notes"] = (old + "\n" + notes).strip() if old else notes
    # New links must be fetched again; "proceed" only skips the gate it was shown for.
    patch["sources_accepted"] = bool(proceed) and not urls
    store.update_episode(eid, **patch)
    store.log(eid, "使用者補了來源，重新求證" if urls else
              ("使用者選擇在來源不足下繼續" if proceed else "使用者補了備註，重新求證"))
    enqueue("episode", eid)


def script_decision(eid: str, approve: bool, feedback: str, edited: dict | None) -> None:
    if edited:
        _validate_script(edited, eid)
        store.write_json(eid, "script.json", edited)
        store.log(eid, "使用者直接修改講稿")
    if approve:
        cfg = store.get_settings()["pipeline"]
        nxt = "storyboard" if cfg.get("review_storyboard", True) else "assemble"
        store.update_episode(eid, script_approved=True, stage=nxt, storyboard_approved=False)
        store.log(eid, "使用者核准講稿")
    else:
        _remember(eid, "講稿", feedback)
        store.update_episode(eid, script_approved=False, stage="critique", revise_feedback=feedback)
    enqueue("episode", eid)


def storyboard_decision(eid: str, approve: bool, notes: str = "") -> None:
    if approve:
        store.update_episode(eid, storyboard_approved=True, stage="assemble")
        store.log(eid, "使用者核准分鏡")
    else:
        _remember(eid, "畫面風格", notes or "分鏡需要調整")
        store.update_episode(eid, storyboard_approved=False, stage="critique", revise_feedback=notes or "")
        store.log(eid, "分鏡退回，重新修稿")
    enqueue("episode", eid)


def package_choice(eid: str, title_idx: int, custom_title: str, thumb_idx: int, schedule: str) -> None:
    pk = store.read_json(eid, "package.json") or {}
    titles, thumbs = pk.get("titles") or [], pk.get("thumbnails") or []
    if not 0 <= thumb_idx < len(thumbs):
        raise ValueError(f"沒有第 {thumb_idx + 1} 張縮圖")
    if not custom_title.strip() and not 0 <= title_idx < len(titles):
        raise ValueError(f"沒有第 {title_idx + 1} 個標題")
    title = custom_title.strip() or titles[title_idx]["text"]
    store.update_episode(eid, package_choice={"title": title, "thumb": thumb_idx}, schedule=schedule or None, stage="review")
    store.log(eid, f"使用者選標題「{title}」、縮圖 {thumb_idx + 1}")
    enqueue("episode", eid)


def approve(eid: str, confirm_rating: str = "") -> None:
    """Approve the film. A non-general episode needs a rating confirmation that matches its own.

    The confirmation is not a security control (anyone can type it); it is a deliberate second
    look at what is about to be published, and it is recorded with the approval.
    """
    ep = store.get_episode(eid)
    rating = (ep.get("rating") or "general").strip().lower()
    approvals = list(ep.get("approvals") or [])
    if rating != "general":
        want = (confirm_rating or "").strip().lower()
        if want != rating:
            raise ValueError(
                f"這一集的分級是「{store.RATING_LABEL.get(rating, rating)}」，"
                f"核准時要送出相符的分級確認（confirm_rating={rating}）。")
        approvals.append({"gate": "approval", "at": time.time(), "rating": rating,
                          "confirm_rating": want})
        store.log(eid, f"使用者確認分級「{store.RATING_LABEL.get(rating, rating)}」後核准")
    store.update_episode(eid, approved=True, stage="approved", approvals=approvals)
    enqueue("episode", eid)


REJECT_TO = {"brief": "brief", "script": "script", "assemble": "assemble", "package": "package"}


def reject(eid: str, back_to: str, reason: str) -> None:
    _remember(eid, {"brief": "方向", "script": "講稿", "assemble": "畫面與配音", "package": "標題與縮圖"}[back_to], reason)
    reset = {"approved": False, "stage": REJECT_TO[back_to]}
    # a new script needs a new storyboard check, or the storyboard gate is skipped on the way back
    if back_to == "brief":
        reset.update(direction=None, script_approved=False, storyboard_approved=False, package_choice=None)
    elif back_to == "script":
        reset.update(script_approved=False, storyboard_approved=False, package_choice=None, direction_notes=(store.get_episode(eid).get("direction_notes") or "") + f"\n退件意見：{reason}")
    elif back_to == "package":
        reset.update(package_choice=None)
    store.update_episode(eid, **reset)
    store.log(eid, f"退件回「{STAGE_LABEL[back_to]}」：{reason}")
    enqueue("episode", eid)


def _remember(eid: str, stage: str, reason: str) -> None:
    """Principle 3: turn every complaint into a reusable rule."""
    if not reason.strip():
        return
    try:
        sys, pr = prompts.pref_rule(stage, reason)
        r = llm.complete_json("pref_rule", sys, pr)
        store.add_pref(r.get("category") or stage, r.get("rule") or reason, status="active", source="reject")
        store.log(eid, f"寫回品味紀錄：{r.get('rule') or reason}")
    except llm.LLMError:
        store.add_pref(stage, reason, status="active", source="reject")
