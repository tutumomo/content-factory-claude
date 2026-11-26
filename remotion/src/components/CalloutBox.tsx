import React from "react";
import {spring, useCurrentFrame, useVideoConfig} from "remotion";
import type {Theme} from "./theme";
import {scale} from "./theme";

export type CalloutData = {title?: string; text?: string};

/** 重點框：一個結論、一句話、一個提醒。適合「這點最重要」的畫面。 */
export const CalloutBox: React.FC<{data: CalloutData; theme: Theme; delay?: number}> = ({data, theme, delay = 0}) => {
  const frame = useCurrentFrame();
  const {fps, width, height} = useVideoConfig();
  const vertical = height > width;
  const t = spring({frame: frame - delay, fps, config: {damping: 200}});
  return (
    <div
      style={{
        display: "flex",
        gap: scale(width, 0.018),
        padding: `${scale(width, 0.022)}px ${scale(width, 0.026)}px`,
        borderRadius: theme.cornerRadius,
        background: "rgba(8,10,14,0.74)",
        border: `${scale(width, 0.002)}px solid rgba(255,255,255,0.14)`,
        opacity: t,
        transform: `translateX(${(1 - t) * -30}px)`,
      }}
    >
      <div style={{flex: "0 0 auto", width: scale(width, 0.008), borderRadius: 999, background: theme.accent}} />
      <div style={{display: "flex", flexDirection: "column", gap: scale(width, 0.008)}}>
        {data.title ? (
          <div style={{color: theme.accent, fontSize: scale(width, vertical ? 0.04 : 0.028), fontWeight: 800}}>{data.title}</div>
        ) : null}
        {data.text ? (
          <div style={{color: theme.ink, fontSize: scale(width, vertical ? 0.046 : 0.032), fontWeight: theme.bodyWeight, lineHeight: 1.4}}>
            {data.text}
          </div>
        ) : null}
      </div>
    </div>
  );
};
