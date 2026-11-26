import React from "react";
import {spring, useCurrentFrame, useVideoConfig} from "remotion";
import type {Theme} from "./theme";
import {scale} from "./theme";

export type BarItem = {label?: string; value?: number};
export type BarData = {bars?: BarItem[]; unit?: string; max?: number};

/** 長條圖：純 div，不引入圖表套件；適合「誰多誰少」的比較。 */
export const BarChart: React.FC<{data: BarData; theme: Theme; delay?: number}> = ({data, theme, delay = 0}) => {
  const frame = useCurrentFrame();
  const {fps, width, height} = useVideoConfig();
  const vertical = height > width;
  const bars = (data.bars || [])
    .filter((b) => b && b.value !== undefined && b.value !== null)
    .slice(0, 6)
    .map((b) => ({label: b.label || "", value: Number(b.value) || 0}));
  const top = data.max && Number(data.max) > 0 ? Number(data.max) : Math.max(1, ...bars.map((b) => b.value));
  const unit = data.unit || "";
  return (
    <div style={{display: "flex", flexDirection: "column", gap: scale(width, 0.012), width: "100%"}}>
      {bars.map((b, i) => {
        const at = delay + Math.round(fps * 0.1 * i);
        const grow = spring({frame: frame - at, fps, config: {damping: 200}});
        const pct = Math.max(2, Math.round((b.value / top) * 100));
        return (
          <div key={i} style={{display: "flex", alignItems: "center", gap: scale(width, 0.012)}}>
            <div
              style={{
                flex: "0 0 auto",
                width: scale(width, vertical ? 0.24 : 0.18),
                color: theme.ink,
                fontSize: scale(width, vertical ? 0.032 : 0.022),
                fontWeight: theme.bodyWeight,
                opacity: 0.9,
                textAlign: "right",
              }}
            >
              {b.label}
            </div>
            <div style={{flex: "1 1 auto", height: scale(width, 0.028), background: "rgba(255,255,255,0.1)", borderRadius: 999}}>
              <div
                style={{
                  width: `${pct * grow}%`,
                  height: "100%",
                  borderRadius: 999,
                  background: i % 2 === 0 ? theme.accent : theme.accent2,
                }}
              />
            </div>
            <div style={{flex: "0 0 auto", color: theme.accent, fontSize: scale(width, vertical ? 0.03 : 0.021), fontWeight: 800, opacity: grow}}>
              {`${b.value}${unit}`}
            </div>
          </div>
        );
      })}
    </div>
  );
};
