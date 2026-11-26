import React from "react";
import {spring, useCurrentFrame, useVideoConfig} from "remotion";
import type {Theme} from "./theme";
import {scale} from "./theme";

export type KPIItem = {label?: string; value?: string};
export type KPIData = {items?: KPIItem[]};

/** 2–4 格指標牆：一次給幾個可比較的數字，逐格進場。 */
export const KPIGrid: React.FC<{data: KPIData; theme: Theme; delay?: number}> = ({data, theme, delay = 0}) => {
  const frame = useCurrentFrame();
  const {fps, width, height} = useVideoConfig();
  const vertical = height > width;
  const items = (data.items || []).filter((i) => i && (i.value || i.label)).slice(0, 4);
  return (
    <div style={{display: "flex", flexWrap: "wrap", gap: scale(width, 0.016), maxWidth: vertical ? "100%" : "92%"}}>
      {items.map((it, i) => {
        const t = spring({frame: frame - delay - Math.round(fps * 0.12 * i), fps, config: {damping: 200}});
        return (
          <div
            key={i}
            style={{
              flex: items.length <= 2 ? "1 1 42%" : "1 1 28%",
              minWidth: scale(width, 0.2),
              padding: `${scale(width, 0.018)}px ${scale(width, 0.02)}px`,
              borderRadius: theme.cornerRadius,
              background: "rgba(8,10,14,0.66)",
              borderLeft: `${scale(width, 0.006)}px solid ${i % 2 === 0 ? theme.accent : theme.accent2}`,
              opacity: t,
              transform: `translateY(${(1 - t) * 24}px)`,
            }}
          >
            <div style={{color: theme.accent, fontSize: scale(width, vertical ? 0.062 : 0.042), fontWeight: 900, lineHeight: 1.1}}>
              {it.value || ""}
            </div>
            <div style={{color: theme.ink, fontSize: scale(width, vertical ? 0.03 : 0.021), fontWeight: theme.bodyWeight, opacity: 0.88, marginTop: scale(width, 0.006)}}>
              {it.label || ""}
            </div>
          </div>
        );
      })}
    </div>
  );
};
