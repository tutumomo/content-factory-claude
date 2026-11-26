import React from "react";
import {AbsoluteFill, Img, OffthreadVideo, Sequence, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig} from "remotion";
import {BarChart, CalloutBox, ComparisonCard, KPIGrid, StatCard, resolveTheme} from "./components";
import type {Theme} from "./components";

export type Scene = {
  img: string;
  video?: string;
  headline: string;
  bullets: string[];
  frames: number;
  kenBurns?: "in" | "out";
  /** default = 標題＋條列；其餘由 components/ 的元件畫（來源：script.json 的 layout／data） */
  layout?: string;
  data?: Record<string, any>;
};

export type Caption = {from: number; to: number; text: string};

export type EpisodeProps = {
  width: number;
  height: number;
  fps: number;
  accent?: string;
  channel?: string;
  scenes: Scene[];
  captions: Caption[];
  /** 風格卡的設計 tokens（app/style_tokens.theme_for）；沒有就退回預設值 */
  theme?: Partial<Theme>;
};

const ease = (t: number) => 1 - Math.pow(1 - Math.min(1, Math.max(0, t)), 3);

/** 依 layout 挑一個資料視覺元件；未知的 layout 當成 default。 */
const CardSwitch: React.FC<{layout: string; data: Record<string, any>; theme: Theme; delay: number}> = ({
  layout,
  data,
  theme,
  delay,
}) => {
  const d = data as any;
  if (layout === "stat") return <StatCard data={d} theme={theme} delay={delay} />;
  if (layout === "kpi") return <KPIGrid data={d} theme={theme} delay={delay} />;
  if (layout === "compare") return <ComparisonCard data={d} theme={theme} delay={delay} />;
  if (layout === "callout") return <CalloutBox data={d} theme={theme} delay={delay} />;
  if (layout === "bar") return <BarChart data={d} theme={theme} delay={delay} />;
  return null;
};

const hasCard = (scene: Scene) =>
  !!scene.layout && scene.layout !== "default" && !!scene.data && Object.keys(scene.data || {}).length > 0;

const SceneLayer: React.FC<{scene: Scene; index: number; accent: string; vertical: boolean; theme: Theme}> = ({
  scene,
  index,
  accent,
  vertical,
  theme,
}) => {
  const frame = useCurrentFrame();
  const {fps, width} = useVideoConfig();
  const n = Math.max(1, scene.frames);
  const out = scene.kenBurns === "out";
  // footage already moves: a lighter push-in than on a still
  const z = scene.video ? [1.0, 1.05] : [1.02, 1.12];
  const zoom = interpolate(frame, [0, n], out ? [z[1], z[0]] : z, {extrapolateRight: "clamp"});
  const dx = scene.video ? 0.6 : 1.5;
  const drift = interpolate(frame, [0, n], out ? [dx, -dx] : [-dx, dx], {extrapolateRight: "clamp"});
  const enter = ease(frame / Math.max(6, fps * 0.35));
  const leave = interpolate(frame, [n - Math.round(fps * 0.3), n], [1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const opacity = Math.min(enter, leave);
  const head = spring({frame: frame - Math.round(fps * 0.15), fps, config: {damping: 200}});
  const pad = Math.round(width * (vertical ? 0.075 : 0.06));

  return (
    <AbsoluteFill style={{opacity, backgroundColor: theme.bg}}>
      <AbsoluteFill style={{transform: `scale(${zoom}) translateX(${drift}%)`}}>
        {scene.video ? (
          <OffthreadVideo muted src={staticFile(scene.video)} style={{width: "100%", height: "100%", objectFit: "cover"}} />
        ) : (
          <Img src={staticFile(scene.img)} style={{width: "100%", height: "100%", objectFit: "cover"}} />
        )}
      </AbsoluteFill>
      <AbsoluteFill
        style={{
          background: vertical
            ? "linear-gradient(180deg, rgba(6,8,12,0.82) 0%, rgba(6,8,12,0.25) 38%, rgba(6,8,12,0.15) 55%, rgba(6,8,12,0.88) 100%)"
            : "linear-gradient(90deg, rgba(6,8,12,0.88) 0%, rgba(6,8,12,0.55) 42%, rgba(6,8,12,0.05) 72%)",
        }}
      />
      <div
        style={{
          position: "absolute",
          left: pad,
          right: pad,
          top: vertical ? "11%" : "14%",
          maxWidth: vertical ? "100%" : "62%",
          transform: `translateY(${(1 - head) * 36}px)`,
          opacity: head,
        }}
      >
        <div
          style={{
            display: "inline-block",
            padding: "6px 14px",
            marginBottom: 18,
            borderRadius: 999,
            background: accent,
            color: "#0b0d12",
            fontSize: Math.round(width * 0.024),
            fontWeight: 800,
            letterSpacing: 1,
          }}
        >
          {String(index + 1).padStart(2, "0")}
        </div>
        <div
          style={{
            color: "#ffffff",
            fontSize: Math.round(width * (vertical ? 0.082 : 0.058)),
            fontWeight: 900,
            lineHeight: 1.16,
            letterSpacing: -0.5,
            textShadow: "0 4px 24px rgba(0,0,0,0.55)",
            whiteSpace: "pre-wrap",
          }}
        >
          {scene.headline}
        </div>
        <div style={{marginTop: Math.round(width * 0.03)}}>
          {hasCard(scene) ? (
            <CardSwitch
              layout={scene.layout || "default"}
              data={scene.data || {}}
              theme={theme}
              delay={Math.round(fps * 0.4)}
            />
          ) : (
            scene.bullets.map((b, i) => {
            const t = spring({
              frame: frame - Math.round(fps * (0.45 + i * 0.18)),
              fps,
              config: {damping: 200},
            });
            return (
              <div
                key={i}
                style={{
                  display: "flex",
                  alignItems: "flex-start",
                  gap: Math.round(width * 0.014),
                  marginBottom: Math.round(width * 0.012),
                  opacity: t,
                  transform: `translateX(${(1 - t) * -28}px)`,
                }}
              >
                <div
                  style={{
                    width: Math.round(width * 0.012),
                    height: Math.round(width * 0.012),
                    marginTop: Math.round(width * 0.013),
                    borderRadius: 3,
                    background: accent,
                    flex: "0 0 auto",
                  }}
                />
                <div
                  style={{
                    color: "rgba(255,255,255,0.93)",
                    fontSize: Math.round(width * (vertical ? 0.042 : 0.03)),
                    fontWeight: 600,
                    lineHeight: 1.35,
                    textShadow: "0 2px 12px rgba(0,0,0,0.6)",
                  }}
                >
                  {b}
                </div>
              </div>
            );
            })
          )}
        </div>
      </div>
    </AbsoluteFill>
  );
};

const Captions: React.FC<{captions: Caption[]}> = ({captions}) => {
  const frame = useCurrentFrame();
  const {width, height, fps} = useVideoConfig();
  const vertical = height > width;
  const active = captions.find((c) => frame >= c.from && frame < c.to);
  if (!active) return null;
  const local = frame - active.from;
  const dur = Math.max(1, active.to - active.from);
  // Fade length must keep [0, f, dur - f, dur] strictly increasing: a 2–7 frame cue
  // (aligner gives very short words) used to crash the render with [0,4,-2,2].
  const f = Math.min(4, Math.floor((dur - 1) / 2));
  const a = f >= 1
    ? interpolate(local, [0, f, dur - f, dur], [0, 1, 1, 0], {extrapolateLeft: "clamp", extrapolateRight: "clamp"})
    : 1;
  const rise = interpolate(local, [0, 6], [10, 0], {extrapolateRight: "clamp"});
  return (
    <div
      style={{
        position: "absolute",
        left: "8%",
        right: "8%",
        bottom: vertical ? "15%" : "9%",
        display: "flex",
        justifyContent: "center",
        opacity: a,
        transform: `translateY(${rise}px)`,
      }}
    >
      <div
        style={{
          padding: `${Math.round(width * 0.012)}px ${Math.round(width * 0.028)}px`,
          borderRadius: Math.round(width * 0.012),
          background: "rgba(8,10,14,0.72)",
          color: "#fff",
          fontSize: Math.round(width * (vertical ? 0.052 : 0.036)),
          fontWeight: 700,
          lineHeight: 1.35,
          textAlign: "center",
          maxWidth: vertical ? "100%" : "78%",
          textShadow: "0 2px 10px rgba(0,0,0,0.6)",
          WebkitTextStroke: `${Math.max(1, Math.round(width * 0.0012))}px rgba(0,0,0,0.35)`,
        }}
      >
        {active.text}
      </div>
    </div>
  );
};

export const Episode: React.FC<EpisodeProps> = ({scenes, captions, accent = "#ffd166", channel = "", width, theme}) => {
  const {height, fps} = useVideoConfig();
  const vertical = height > width;
  // 風格卡 tokens 優先：有 theme 就用它的主色與底色，沒有才用舊的 accent 參數
  const th = resolveTheme(theme);
  const acc = (theme && theme.accent) || accent;
  let from = 0;
  const placed = scenes.map((s) => {
    const at = from;
    from += Math.max(1, s.frames);
    return {...s, at};
  });
  const last = Math.max(1, from);
  const bar = interpolate(useCurrentFrame(), [0, last], [0, 1], {extrapolateRight: "clamp"});
  return (
    <AbsoluteFill style={{backgroundColor: th.bg}}>
      {placed.map((s, i) => (
        <Sequence key={i} from={s.at} durationInFrames={Math.max(1, s.frames)}>
          <SceneLayer scene={s} index={i} accent={acc} vertical={vertical} theme={th} />
        </Sequence>
      ))}
      <Captions captions={captions} />
      <div style={{position: "absolute", left: 0, right: 0, bottom: 0, height: 6, background: "rgba(255,255,255,0.12)"}}>
        <div style={{width: `${bar * 100}%`, height: "100%", background: acc}} />
      </div>
      {channel ? (
        <div
          style={{
            position: "absolute",
            top: Math.round(width * 0.035),
            right: Math.round(width * 0.045),
            color: "rgba(255,255,255,0.75)",
            fontSize: Math.round(width * 0.022),
            fontWeight: 700,
            letterSpacing: 1,
            textShadow: "0 2px 8px rgba(0,0,0,0.6)",
          }}
        >
          {channel}
        </div>
      ) : null}
    </AbsoluteFill>
  );
};
