/**
 * 風格卡的設計 tokens（由 app/style_tokens.py 的 theme_for 產生，隨 props.theme 送進來）。
 * 沒有 theme 時（舊的 props.json）退回這裡的預設值，行為與改版前一致。
 */
export type Theme = {
  bg: string;
  ink: string;
  accent: string;
  accent2: string;
  headWeight: number;
  bodyWeight: number;
  transitionSec: number;
  minHoldSec: number;
  maxHoldSec: number;
  textCardHoldSec: number;
  cornerRadius: number;
};

export const DEFAULT_THEME: Theme = {
  bg: "#0b0d12",
  ink: "#ffffff",
  accent: "#ffd166",
  accent2: "#4ecdc4",
  headWeight: 900,
  bodyWeight: 600,
  transitionSec: 0.4,
  minHoldSec: 2.5,
  maxHoldSec: 12,
  textCardHoldSec: 3.5,
  cornerRadius: 24,
};

export const resolveTheme = (t?: Partial<Theme> | null): Theme => ({...DEFAULT_THEME, ...(t || {})});

/** 影片裡所有尺寸都跟著畫面寬度縮放，同一支組件在 16:9 與 9:16 都成立。 */
export const scale = (width: number, ratio: number) => Math.round(width * ratio);
