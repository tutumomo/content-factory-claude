"""風格卡 tokens：同一張卡的文字給 LLM，數值給畫面端。"""
from __future__ import annotations

from app import render, store, style_tokens


def test_category_default_applies():
    t = style_tokens.tokens_for({"category": "科技數碼"})
    assert t["palette"]["accent"] == style_tokens.CATEGORY_TOKENS["科技數碼"]["palette"]["accent"]
    assert t["motion"]["max_hold_s"] == 9.0


def test_unknown_category_falls_back_to_module_default():
    t = style_tokens.tokens_for({"category": "不存在的分類"})
    assert t["palette"] == style_tokens.DEFAULT_TOKENS["palette"]


def test_card_tokens_override_category():
    card = {"category": "科技數碼", "tokens": {"palette": {"accent": "#123456"},
                                               "motion": {"max_hold_s": 20}}}
    t = style_tokens.tokens_for(card)
    assert t["palette"]["accent"] == "#123456"
    assert t["palette"]["bg"] == style_tokens.CATEGORY_TOKENS["科技數碼"]["palette"]["bg"]  # 沒覆寫的沿用分類
    assert t["motion"]["max_hold_s"] == 20


def test_normalise_clamps_and_rejects_bad_values():
    t = style_tokens.normalise({"palette": {"accent": "red"}, "type": {"head_weight": 5000},
                                "motion": {"min_hold_s": 30, "max_hold_s": 5, "transition_s": 99}})
    assert t["palette"]["accent"] == style_tokens.DEFAULT_TOKENS["palette"]["accent"]  # 不是 #rrggbb 就退回
    assert t["type"]["head_weight"] == 900
    assert t["motion"]["min_hold_s"] == 12.0            # 上限夾住
    assert t["motion"]["max_hold_s"] >= t["motion"]["min_hold_s"]  # 最長不得短於最短
    assert t["motion"]["transition_s"] == 2.0
    assert style_tokens.normalise(None) == style_tokens.DEFAULT_TOKENS


def test_theme_shape_for_remotion():
    th = style_tokens.theme_for({"category": "電影質感"})
    for key in ("bg", "ink", "accent", "accent2", "headWeight", "bodyWeight",
                "transitionSec", "minHoldSec", "maxHoldSec", "textCardHoldSec", "cornerRadius"):
        assert key in th
    assert th["bg"].startswith("#") and len(th["bg"]) == 7


def test_palette_for_is_rgb_tuples():
    bg, accent, ink = style_tokens.palette_for({"category": "商業廣告"})
    assert all(isinstance(c, tuple) and len(c) == 3 and all(0 <= v <= 255 for v in c) for c in (bg, accent, ink))
    assert accent != bg


def test_music_gain_only_when_card_says_so():
    assert style_tokens.music_gain({"category": "科技數碼"}) is None      # 卡片沒講 = 用全域設定
    assert style_tokens.music_gain({"tokens": {"audio": {"music_gain_db": -28}}}) == -28.0


def test_preset_cards_carry_tokens_field():
    card = store.get_style("preset-tech-decode")
    assert isinstance(card["tokens"], dict)          # 空 dict 也算（用分類預設）
    assert style_tokens.theme_for(card)["accent"].startswith("#")


def test_styles_api_exposes_theme(client):
    r = client.get("/api/styles")
    assert r.status_code == 200
    items = r.json()["items"]
    assert items and all("theme" in c for c in items)


def test_slide_accepts_card_palette(tmp_path):
    scene = {"headline": "標題", "bullets": ["一", "二"], "style": "clean"}
    out = render.slide(scene, (540, 960), tmp_path / "s.jpg",
                       palette=style_tokens.palette_for({"category": "商業廣告"}))
    assert out.exists() and out.stat().st_size > 1000


def test_thumbnail_accepts_card_accent(tmp_path):
    out = render.thumbnail("主標", "副標", "dark", 0, tmp_path / "t.jpg", accent_rgb=(255, 45, 85))
    assert out.exists() and out.stat().st_size > 1000
