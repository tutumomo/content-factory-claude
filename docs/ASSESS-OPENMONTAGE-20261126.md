# OpenMontage 可借鏡之處評估

日期：2026-11-26
對象：https://github.com/tutumomo/OpenMontage
狀態：**評估完成；第 2、3、4、8 項已實作**（見文末「實作對照」）
相關：`app/asset_cache.py`、`app/style_tokens.py`、`app/schema_check.py`、`remotion/src/components/`

## 結論

**它贏在「不讓系統默默降低品質」的制度設計，本專案贏在流程確定性與單人可維運。**

最划算的三件事是：內容定址資產快取、風格卡機器可讀 tokens＋Remotion 元件庫、artifact schema 驗證。
不該搬的是它的 agent-first 重寫與 222 工具的廣度。

## 前提：授權（先讀這段）

| 項目 | 內容 |
|---|---|
| OpenMontage 授權 | **AGPL-3.0**（`LICENSE` 第 1 行：GNU AFFERO GENERAL PUBLIC LICENSE Version 3） |
| 本專案授權 | 無 `LICENSE` 檔（私有） |
| 結論 | **不得複製其程式碼、YAML playbook、提示詞、Remotion 元件進本專案** |

AGPL 會感染整個專案，且「以網路服務提供使用」同樣觸發源碼提供義務。以下每一項都是**概念借鏡、自行重寫**。
`skills/*.md`、`styles/*.yaml`、`remotion-composer/` 全部算在內；引用其設計時請在 `THIRD_PARTY.md` 標註來源與「僅參考設計」。

## 兩邊的定位差異

| 面向 | OpenMontage | 本專案 |
|---|---|---|
| 編排 | agent 讀 YAML manifest ＋ skill 自己決策，Python 只提供工具 | `app/pipeline.py` 固定 9 階段狀態機＋背景 worker |
| 廣度 | 222 個工具、13 條 pipeline、7 類平台 | 單一頻道工廠：長片／短片／輪播／圖集／有聲書 |
| 人機介面 | Backlot 即時看板（storyboard contact sheet 是真正的核准閘門） | `static/` 網頁＋五個人工閘門（補來源／挑方向／看講稿／看分鏡／核准花費） |
| 成本 | `cost_tracker` 估算→保留→對帳，cap 模式超支即丟例外 | `app/cost.py` 月上限＋單筆核准，呼叫前才記帳 |
| 降級 | 交付承諾（delivery promise）鎖定，達不到就停下問人 | 來源鏈自動降級，事後以徽章標記 |
| 視覺 | 15 個 Remotion 元件＋4 個圖表＋5 套機器可讀設計 tokens | `Episode.tsx` 244 行：Ken Burns／標題進場／浮動字幕 |

---

## 值得納入（依價值／成本比排序）

| # | 概念 | 本專案現況 | 建議 | 本次 |
|---|---|---|---|---|
| 1 | 交付承諾鎖定（delivery promise） | 有「畫面變化 ≤ 70%」與降級徽章，但降級**默默發生、事後標記** | 每集在方向簡報鎖定 `promise: motion_led/source_led/slides`，assemble 後驗 motion_ratio，不達標就停下問 | 未做 |
| 2 | 內容定址資產快取 | 音樂、素材有快取；生成圖／影片按集存放，`assemble` 開頭還會 `rmtree(assets)` | 用 `(prompt, model, seed, 尺寸, 工具版本)` 做 cache key，命中直接複製檔案 | **已做** |
| 3 | 風格卡升級為機器可讀 tokens | 37 張卡是純文字（tone/structure/visual 字串）餵 LLM | 每張卡加 `tokens`：調色盤、字體級數、動態（轉場、單畫面最短/最長停留）、音樂音量 | **已做** |
| 4 | Remotion 元件庫 | `Episode.tsx` 只有標題＋條列 | 自行實作 StatCard／ComparisonCard／CalloutBox／KPIGrid／BarChart，配 #3 的 tokens | **已做** |
| 5 | 審稿協定（CHAI） | 已有四角色評分＋自動修 3 輪 | 每個 critical 必須附 `proposed_fix`；抓到一個錯要掃同類；schema 驗證失敗即 critical | 未做 |
| 6 | 成本先估後做 | 只有呼叫前記帳與單筆門檻 | 方向簡報閘門就附「逐項估價＋總額」 | 未做 |
| 7 | 樣片閘門 | 分鏡站核准後直接全片 | 可選 10–15 秒樣片再放行（貴路線才啟用） | 未做 |
| 8 | artifact JSON schema 驗證 | `storyboard.json`／`verify.json` 無 schema | 挑核心 artifact 加驗證，防上游欄位漂移 | **已做** |

### 2. 內容定址資產快取

OpenMontage 的做法：每個付費生成工具宣告 `idempotency_key_fields` 與 `determinism`；只有
deterministic 或有釘住 seed 的才快取；key 由「工具身分＋版本＋idempotency 欄位」算出，檔案輸入以
SHA-256 內容指紋（避免同路徑換內容仍命中）；manifest 是 JSONL＋`os.replace` 原子改寫；blob 一律複製
不硬連結（避免就地改寫污染快取）；LRU 上限預設 20 GB；預設關閉，要顯式開啟。

本專案為什麼需要：`st_assemble` 開頭 `shutil.rmtree(assets)`，所以**同一集重跑一次就要全部重生成**；
H3 冷啟動單段實測可到數百秒，ComfyUI 一張圖 6–25 步。seed 已經是決定性的
（`characters.scene_seed`：ep_seed ＋ 畫面序號 ＋ 角色 seed 偏移），所以 key 天生成立。

落地方式（`app/asset_cache.py`）：

- key = `sha256(namespace|模型檔|steps|cfg|sampler|尺寸|prompt|seed|版本)`，與輸出路徑無關。
- 命中：把 blob 複製到呼叫端要的路徑，回傳 hit；未命中：跑完後把結果存進快取。
- manifest `index.jsonl` 原子改寫；超過 `cache.max_gb` 依最後使用時間 LRU 淘汰。
- 預設**開啟**（與 OpenMontage 相反）：本專案的快取目錄在 `data/cache/`，屬使用者資料，關掉只要
  `settings.cache.enabled=false`。

### 3. 風格卡 tokens

OpenMontage 的 `styles/*.yaml` 是機器可讀設計 tokens：`visual_language.color_palette`、
`typography.weight_matrix`、`motion.transitions/min_scene_hold/max_scene_hold/text_card_hold`、
`audio.music_volume`、`overlays.stat_card`。

本專案的 37 張風格卡是**只給 LLM 看的文字**，畫面端拿不到任何設計參數，所以每支片子的配色都是
`PALETTES[index % 3]` 這種與風格無關的輪替。落地方式（`app/style_tokens.py`）：

```json
"tokens": {
  "palette": {"bg": "#0f1218", "ink": "#f5f5f0", "accent": "#ffd166", "accent2": "#4ecdc4"},
  "type": {"head_weight": 900, "body_weight": 600, "scale": "major_third"},
  "motion": {"transition_s": 0.4, "min_hold_s": 2.5, "max_hold_s": 12, "text_card_hold_s": 3.5},
  "audio": {"music_gain_db": -20}
}
```

優先序：模組預設 ← 分類預設（12 類）← 卡片自己的 `tokens`。同一組 tokens 同時餵給 Pillow 字卡、
縮圖、分鏡縮圖與 Remotion。

### 4. Remotion 元件庫

自行實作（不抄它的元件）：`StatCard`（單一大數字）、`KPIGrid`（2–4 格指標）、`ComparisonCard`
（左右對照）、`CalloutBox`（重點框）、`BarChart`（純 div 長條，無外部圖表依賴）。畫面資料來自
`script.json` 每個 scene 的 `layout` ＋ `data` 欄位，沒給就退回原本的標題／條列版型。

### 8. artifact schema 驗證

只挑 5 個核心 artifact（`brief.json`、`script.json`、`output/storyboard.json`、`assets/manifest.json`、
`output/verify.json`），用 `app/schema_check.py` 的 JSON-Schema 子集驗證器（type／required／properties／
items／enum／minimum／maximum／minItems／maxItems／pattern），**不引入 `jsonschema` 依賴**。
預設只警告不擋（`pipeline.schema_strict=false`），記錄在 `verify.json` 的「結構」檢查項。

---

## 已有對等，不必搬

- **供應商選擇器＋降級＋健康探測＋熔斷**：`app/sources.py` 的四類來源鏈（`PROBE_TIMEOUT_S=4.0`、
  `PROBE_TTL_S=30.0`、`BREAK_AFTER=2`）已等價於它的 capability-first registry，只是形式不同。
- **成本控制**：`app/cost.py` 月上限＋單筆核准，對等於 `cost_tracker` 的 cap 模式；缺的只是「先估」（第 6 項）。
- **閘門**：9 階段＋人工等待，比它的 checkpoint 流程更貼合單人使用。
- **畫面變化檢查**：`app/media.py` 的 `slideshow_risk_max=0.7`（static_ratio／avg_diff）已經有了。

## 不建議搬

- **agent-first 重寫**（把 Python 編排交給 agent）：`app/pipeline.py` 的確定性流程是優點不是包袱。
- **222 工具／13 pipeline 的廣度**：單一頻道工廠不需要。
- **完整 Backlot**：即時看板工程量大；只借「工具呼叫寫 `events.jsonl`」這一個機制就夠。
- **ToolContract 全套餐**（`ToolTier`／`ResumeSupport` 等列舉）：對 12 個模組是過度設計；
  只借 `runtime / cost / health / retryable` 四個欄位。

## 實作對照

| 項目 | 檔案 | 設定 |
|---|---|---|
| 2 資產快取 | `app/asset_cache.py`、`app/comfy.py`、`app/h3video.py`、`app/pipeline.py`；`GET /api/cache`、`POST /api/cache/clear` | `settings.cache.enabled`、`cache.max_gb`（20）、`cache.dir`（空＝`data/cache`） |
| 3 風格 tokens | `app/style_tokens.py`、`app/store.py`、`app/style_presets.py`、`app/render.py`、`app/video.py`、`static/` | 卡片 `tokens` 欄位 |
| 4 Remotion 元件 | `remotion/src/components/*.tsx`、`remotion/src/Episode.tsx`、`app/video.py` | scene 的 `layout`／`data` |
| 8 schema 驗證 | `app/schema_check.py`、`app/schemas/*.json`（brief／script／storyboard／manifest／verify）、`app/pipeline.py` | `pipeline.schema_check`（預設開）、`pipeline.schema_strict`（預設關） |

測試：`tests/test_asset_cache.py`、`tests/test_style_tokens.py`、`tests/test_schema.py`。
（開發機沒有 `pytest`，以上測試以直接呼叫的方式逐項驗過；有 `pytest` 的環境請跑 `python -m pytest tests -q`。）

## 之後還可以做的（這次沒動）

- 交付承諾鎖定（第 1 項）：最省成本、修的是「降級沒人知道」，建議下一步做。
- 審稿協定（第 5 項）：每個 critical 必須附 `proposed_fix`，只是提示詞層的改動。
- 成本先估後做（第 6 項）：方向簡報閘門附逐項估價。
