import React from "react";
import {interpolate, spring, useCurrentFrame, useVideoConfig} from "remotion";
import type {Theme} from "./theme";
import {scale} from "./theme";

export type StatData = {value?: string; label?: string; note?: string};

/** 單一大數字：一個畫面只講一個數字時用它，比條列更有力。 */
export const StatCard: React.FC<{data: StatData; theme: Theme; delay?: number}> = ({data, theme, delay = 0}) => {
  const frame = useCurrentFrame();
  const {fps, width, height} = useVideoConfig();
  const vertical = height > width;
  const t = spring({frame: frame - delay, fps, config: {damping: 200}});
  const pop = interpolate(frame - delay, [0, Math.round(fps * 0.7)], [0.86, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  return (
    <div style={{display: "flex", flexDirection: "column", gap: scale(width, 0.012), opacity: t}}>
      <div
        style={{
          color: theme.accent,
          fontSize: scale(width, vertical ? 0.17 : 0.11),
          fontWeight: 900,
          lineHeight: 1.02,
          letterSpacing: -1,
          transform: `scale(${pop})`,
          transformOrigin: "left bottom",
          textShadow: "0 6px 30px rgba(0,0,0,0.55)",
        }}
      >
        {data.value || ""}
      </div>
      {data.label ? (
        <div style={{color: theme.ink, fontSize: scale(width, vertical ? 0.048 : 0.032), fontWeight: theme.bodyWeight, lineHeight: 1.3}}>
          {data.label}
        </div>
      ) : null}
      {data.note ? (
        <div style={{color: "rgba(255,255,255,0.62)", fontSize: scale(width, vertical ? 0.03 : 0.02), fontWeight: 500}}>
          {data.note}
        </div>
      ) : null}
    </div>
  );
};
