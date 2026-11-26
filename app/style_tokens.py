"""風格卡的機器可讀設計 tokens。

風格卡原本只有文字（語氣、結構、畫面方向），那是給 LLM 看的；畫面端（Pillow 字卡、縮圖、Remotion）
拿不到任何設計參數，所以每支片子的配色都是 `PALETTES[index % 3]` 這種與風格無關的輪替。

這裡把「風格」變成參數：調色盤、字重、動態節奏、音樂音量。優先序是
模組預設 ← 分類預設（12 類）← 卡片自己的 `tokens`（`settings` 與卡片都可覆寫）。

借鏡 OpenMontage 的 `styles/*.yaml` 設計（AGPL，僅參考概念，本檔自行重寫）。
"""
from __future__ import annotations

import re
from typing import Any

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")

DEFAULT_TOKENS: dict[str, Any] = {
    "palette": {"bg": "#0f1218", "ink": "#f5f5f0", "accent": "#ffd166", "accent2": "#4ecdc4"},
    "type": {"head_weight": 900, "body_weight": 600},
    "motion": {"transition_s": 0.4, "min_hold_s": 2.5, "max_hold_s": 12.0, "text_card_hold_s": 3.5},
    "audio": {"music_gain_db": -20},
    "corner_radius": 24,
}

# 一個分類一組，重點是可辨識：同一類的片子看起來是同一家人，不同類不會撞色。
CATEGORY_TOKENS: dict[str, dict[str, Any]] = {
    "科技數碼": {
        "palette": {"bg": "#0b1220", "ink": "#eaf2ff", "accent": "#38bdf8", "accent2": "#a78bfa"},
        "type": {"head_weight": 900, "body_weight": 600},
        "motion": {"transition_s": 0.35, "min_hold_s": 2.2, "max_hold_s": 9.0, "text_card_hold_s": 3.0},
    },
    "新聞快評": {
        "palette": {"bg": "#12100e", "ink": "#fff8ee", "accent": "#ff6b35", "accent2": "#ffd166"},
        "type": {"head_weight": 900, "body_weight": 700},
        "motion": {"transition_s": 0.25, "min_hold_s": 2.0, "max_hold_s": 8.0, "text_card_hold_s": 2.8},
    },
    "知識科普": {
        "palette": {"bg": "#f7f6f2", "ink": "#1f2937", "accent": "#2563eb", "accent2": "#10b981"},
        "type": {"head_weight": 800, "body_weight": 500},
        "motion": {"transition_s": 0.5, "min_hold_s": 3.0, "max_hold_s": 14.0, "text_card_hold_s": 4.0},
    },
    "觀點深度": {
        "palette": {"bg": "#141210", "ink": "#f3efe7", "accent": "#c9a227", "accent2": "#8b5e3c"},
        "type": {"head_weight": 800, "body_weight": 500},
        "motion": {"transition_s": 0.6, "min_hold_s": 3.5, "max_hold_s": 16.0, "text_card_hold_s": 4.5},
    },
    "生活工具": {
        "palette": {"bg": "#fdf8f3", "ink": "#26201c", "accent": "#f97316", "accent2": "#0ea5e9"},
        "type": {"head_weight": 800, "body_weight": 600},
        "motion": {"transition_s": 0.45, "min_hold_s": 2.8, "max_hold_s": 12.0, "text_card_hold_s": 3.5},
    },
    "敘事紀實": {
        "palette": {"bg": "#101010", "ink": "#f2f2f2", "accent": "#e8b04b", "accent2": "#7f8c8d"},
        "type": {"head_weight": 700, "body_weight": 400},
        "motion": {"transition_s": 0.7, "min_hold_s": 4.0, "max_hold_s": 18.0, "text_card_hold_s": 5.0},
    },
    "動畫手繪": {
        "palette": {"bg": "#fdf6e3", "ink": "#2b2b2b", "accent": "#ef476f", "accent2": "#06d6a0"},
        "type": {"head_weight": 800, "body_weight": 600},
        "motion": {"transition_s": 0.4, "min_hold_s": 2.5, "max_hold_s": 10.0, "text_card_hold_s": 3.2},
    },
    "極簡圖表": {
        "palette": {"bg": "#ffffff", "ink": "#111827", "accent": "#111827", "accent2": "#6b7280"},
        "type": {"head_weight": 700, "body_weight": 400},
        "motion": {"transition_s": 0.3, "min_hold_s": 3.0, "max_hold_s": 15.0, "text_card_hold_s": 4.0},
    },
    "商業廣告": {
        "palette": {"bg": "#0a0a0a", "ink": "#ffffff", "accent": "#ff2d55", "accent2": "#ffd60a"},
        "type": {"head_weight": 900, "body_weight": 700},
        "motion": {"transition_s": 0.2, "min_hold_s": 1.6, "max_hold_s": 6.0, "text_card_hold_s": 2.2},
    },
    "復古懷舊": {
        "palette": {"bg": "#f4ead8", "ink": "#3a2e23", "accent": "#b5651d", "accent2": "#5f7161"},
        "type": {"head_weight": 800, "body_weight": 500},
        "motion": {"transition_s": 0.8, "min_hold_s": 3.5, "max_hold_s": 16.0, "text_card_hold_s": 4.5},
    },
    "電影質感": {
        "palette": {"bg": "#08090c", "ink": "#f5f5f5", "accent": "#d4af37", "accent2": "#2f4858"},
        "type": {"head_weight": 700, "body_weight": 400},
        "motion": {"transition_s": 0.9, "min_hold_s": 4.5, "max_hold_s": 20.0, "text_card_hold_s": 5.0},
    },
    "社群短影音": {
        "palette": {"bg": "#12001f", "ink": "#ffffff", "accent": "#f72585", "accent2": "#4cc9f0"},
        "type": {"head_weight": 900, "body_weight": 700},
        "motion": {"transition_s": 0.18, "min_hold_s": 1.4, "max_hold_s": 5.0, "text_card_hold_s": 2.0},
    },
}


def _clamp(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        return min(hi, max(lo, float(val)))
    except (TypeError, ValueError):
        return default


def _hex(val: Any, default: str) -> str:
    s = str(val or "").strip()
    return s.lower() if _HEX.match(s) else default


def normalise(tokens: dict | None) -> dict:
    """Fill every missing field from the module default and clamp the numbers into sane ranges."""
    t = tokens if isinstance(tokens, dict) else {}
    pal = t.get("palette") if isinstance(t.get("palette"), dict) else {}
    typ = t.get("type") if isinstance(t.get("type"), dict) else {}
    mot = t.get("motion") if isinstance(t.get("motion"), dict) else {}
    aud = t.get("audio") if isinstance(t.get("audio"), dict) else {}
    d = DEFAULT_TOKENS
    min_hold = _clamp(mot.get("min_hold_s"), 0.6, 12.0, d["motion"]["min_hold_s"])
    max_hold = _clamp(mot.get("max_hold_s"), min_hold, 40.0, d["motion"]["max_hold_s"])
    return {
        "palette": {k: _hex(pal.get(k), d["palette"][k]) for k in ("bg", "ink", "accent", "accent2")},
        "type": {"head_weight": int(_clamp(typ.get("head_weight"), 300, 900, d["type"]["head_weight"])),
                 "body_weight": int(_clamp(typ.get("body_weight"), 300, 900, d["type"]["body_weight"]))},
        "motion": {"transition_s": _clamp(mot.get("transition_s"), 0.1, 2.0, d["motion"]["transition_s"]),
                   "min_hold_s": min_hold,
                   "max_hold_s": max_hold,
                   "text_card_hold_s": _clamp(mot.get("text_card_hold_s"), 0.8, 20.0, d["motion"]["text_card_hold_s"])},
        "audio": {"music_gain_db": _clamp(aud.get("music_gain_db"), -40.0, 0.0, d["audio"]["music_gain_db"])},
        "corner_radius": int(_clamp(t.get("corner_radius"), 0, 64, d["corner_radius"])),
    }


def tokens_for(card: dict | None) -> dict:
    """The effective tokens for a style card: module default ← category default ← the card's own."""
    card = card or {}
    cat = str(card.get("category") or "").strip()
    merged = {**DEFAULT_TOKENS}
    base = CATEGORY_TOKENS.get(cat)
    if base:
        merged = {**merged, **base,
                  "palette": {**DEFAULT_TOKENS["palette"], **base.get("palette", {})},
                  "type": {**DEFAULT_TOKENS["type"], **base.get("type", {})},
                  "motion": {**DEFAULT_TOKENS["motion"], **base.get("motion", {})},
                  "audio": {**DEFAULT_TOKENS["audio"], **base.get("audio", {})}}
    own = card.get("tokens") if isinstance(card.get("tokens"), dict) else {}
    if own:
        merged = {**merged, **own,
                  "palette": {**merged["palette"], **(own.get("palette") or {})},
                  "type": {**merged["type"], **(own.get("type") or {})},
                  "motion": {**merged["motion"], **(own.get("motion") or {})},
                  "audio": {**merged["audio"], **(own.get("audio") or {})}}
    return normalise(merged)


def theme_for(card: dict | None) -> dict:
    """Flat shape the Remotion composition consumes as `props.theme`."""
    t = tokens_for(card)
    return {
        "bg": t["palette"]["bg"], "ink": t["palette"]["ink"],
        "accent": t["palette"]["accent"], "accent2": t["palette"]["accent2"],
        "headWeight": t["type"]["head_weight"], "bodyWeight": t["type"]["body_weight"],
        "transitionSec": t["motion"]["transition_s"],
        "minHoldSec": t["motion"]["min_hold_s"], "maxHoldSec": t["motion"]["max_hold_s"],
        "textCardHoldSec": t["motion"]["text_card_hold_s"],
        "cornerRadius": t["corner_radius"],
    }


def palette_for(card: dict | None) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    """(bg, accent, ink) as Pillow RGB tuples, so slides and thumbnails share the card's colours."""
    t = tokens_for(card)["palette"]

    def rgb(h: str) -> tuple[int, int, int]:
        return int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)

    return rgb(t["bg"]), rgb(t["accent"]), rgb(t["ink"])


def music_gain(card: dict | None) -> float | None:
    """The card's preferred music level, or None when the card says nothing (owner's setting wins)."""
    own = (card or {}).get("tokens") if isinstance((card or {}).get("tokens"), dict) else {}
    aud = own.get("audio") if isinstance(own.get("audio"), dict) else {}
    if "music_gain_db" not in aud:
        return None
    base = CATEGORY_TOKENS.get(str((card or {}).get("category") or ""), {})
    return _clamp(aud.get("music_gain_db"), -40.0, 0.0, float(base.get("audio", {}).get("music_gain_db", -20)))
