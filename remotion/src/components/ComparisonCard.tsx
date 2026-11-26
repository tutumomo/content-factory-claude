import React from "react";
import {spring, useCurrentFrame, useVideoConfig} from "remotion";
import type {Theme} from "./theme";
import {scale} from "./theme";

export type CompareSide = {title?: string; items?: string[]};
export type CompareData = {left?: CompareSide; right?: CompareSide};

const Side: React.FC<{side: CompareSide; theme: Theme; tone: string; delay: number; vertical: boolean; width: number}> = ({
  side,
  theme,
  tone,
  delay,
  vertical,
  width,
}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const t = spring({frame: frame - delay, fps, config: {damping: 200}});
  return (
    <div
      style={{
        flex: "1 1 0",
        padding: `${scale(width, 0.02)}px ${scale(width, 0.022)}px`,
        borderRadius: theme.cornerRadius,
        background: "rgba(8,10,14,0.66)",
        borderTop: `${scale(width, 0.006)}px solid ${tone}`,
        opacity: t,
        transform: `translateY(${(1 - t) * 28}px)`,
      }}
    >
      <div style={{color: tone, fontSize: scale(width, vertical ? 0.036 : 0.025), fontWeight: 800, marginBottom: scale(width, 0.012)}}>
        {side.title || ""}
      </div>
      {(side.items || []).slice(0, 4).map((it, i) => (
        <div
          key={i}
          style={{
            display: "flex",
            gap: scale(width, 0.01),
            marginBottom: scale(width, 0.008),
            color: theme.ink,
            fontSize: scale(width, vertical ? 0.032 : 0.022),
            fontWeight: theme.bodyWeight,
            lineHeight: 1.35,
          }}
        >
          <span style={{color: tone, flex: "0 0 auto"}}>·</span>
          <span>{it}</span>
        </div>
      ))}
    </div>
  );
};

/** 左右對照：舊做法 vs 新做法、A 方案 vs B 方案。 */
export const ComparisonCard: React.FC<{data: CompareData; theme: Theme; delay?: number}> = ({data, theme, delay = 0}) => {
  const {width, height, fps} = useVideoConfig();
  const vertical = height > width;
  return (
    <div style={{display: "flex", gap: scale(width, 0.018), alignItems: "stretch"}}>
      <Side side={data.left || {}} theme={theme} tone={theme.accent2} delay={delay} vertical={vertical} width={width} />
      <Side side={data.right || {}} theme={theme} tone={theme.accent} delay={delay + Math.round(fps * 0.18)} vertical={vertical} width={width} />
    </div>
  );
};
