import { $, api, esc, when } from "../lib.js?v=20261126c";

let timer = null;

const STATE = {
  ok: { label: "就緒", cls: "ok" },
  warn: { label: "降級", cls: "warn" },
  off: { label: "停用", cls: "off" },
};

// Order inside "needs attention": hard failures first, then degraded.
const RANK = { off: 0, warn: 1, ok: 2 };

function issueCard(s) {
  const st = STATE[s.state] || STATE.warn;
  return `<article class="svc-card svc-${st.cls}">
    <header class="svc-head">
      <span class="svc-dot"></span>
      <b class="grow">${esc(s.name)}</b>
      <span class="svc-pill">${st.label}</span>
    </header>
    <div class="svc-role">${esc(s.role)}</div>
    <div class="svc-detail">${esc(s.detail || "—")}</div>
    ${s.hint ? `<div class="svc-fix"><svg class="svc-fix-icon" viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path fill="currentColor" d="M9 21h6v-1.5H9V21zm3-19a7 7 0 0 0-4 12.74V17a1 1 0 0 0 1 1h6a1 1 0 0 0 1-1v-2.26A7 7 0 0 0 12 2zm2.85 11.1-.85.6V16h-4v-2.3l-.85-.6a5 5 0 1 1 5.7 0z"/></svg><span>${esc(s.hint)}</span></div>` : ""}
  </article>`;
}

function okCard(s) {
  return `<article class="svc-card svc-ok svc-compact">
    <header class="svc-head">
      <span class="svc-dot"></span>
      <b class="grow">${esc(s.name)}</b>
      <span class="svc-pill">就緒</span>
    </header>
    <div class="svc-role">${esc(s.role)}</div>
    <div class="svc-detail" title="${esc(s.detail || "")}">${esc(s.detail || "—")}</div>
  </article>`;
}

function summaryPanel(s) {
  const verdict = s.off ? "還不能出片" : "可以出片";
  const tone = s.off ? "off" : s.warn ? "warn" : "ok";
  const explain = s.off
    ? `有 ${s.off} 項停用，出片前要先修好（下方紅色卡片）。`
    : s.warn
      ? `${s.warn} 項會自動降級到備援來源，不影響出片。`
      : "所有服務都正常，可以放心出片。";
  const seg = (n, cls) => (n ? `<span class="seg seg-${cls}" style="flex:${n}" title="${n}"></span>` : "");
  return `<section class="card svc-summary svc-summary-${tone}">
    <div class="svc-verdict">
      <div class="svc-verdict-main">${verdict}</div>
      <div class="svc-verdict-count"><b>${s.ok}</b> / ${s.total} 項就緒</div>
    </div>
    <div class="svc-summary-body">
      <div class="seg-bar" role="img" aria-label="就緒 ${s.ok}、降級 ${s.warn}、停用 ${s.off}">
        ${seg(s.ok, "ok")}${seg(s.warn, "warn")}${seg(s.off, "off")}
      </div>
      <div class="row svc-chips">
        <span class="svc-chip svc-ok"><span class="svc-dot"></span>就緒 ${s.ok}</span>
        <span class="svc-chip svc-warn"><span class="svc-dot"></span>降級 ${s.warn}</span>
        <span class="svc-chip svc-off"><span class="svc-dot"></span>停用 ${s.off}</span>
      </div>
      <p class="svc-explain">${explain}</p>
    </div>
  </section>`;
}

export async function viewStatus(main) {
  clearInterval(timer);
  let first = true;
  const load = async (quiet = false) => {
    const btn = $("#st-refresh", main);
    if (btn) { btn.disabled = true; btn.textContent = "檢查中…"; }
    let d;
    try {
      d = await api("/api/status");
    } catch (e) {
      if (!quiet || first) main.innerHTML = `<div class="card">讀取失敗：${esc(e.message)}</div>`;
      return;
    }
    first = false;
    const s = d.summary;
    const issues = d.services.filter((x) => x.state !== "ok")
      .sort((a, b) => (RANK[a.state] ?? 1) - (RANK[b.state] ?? 1));
    const healthy = d.services.filter((x) => x.state === "ok");
    main.innerHTML = `
      <div class="page-head">
        <div><h1>系統狀態</h1><p class="sub">本機服務與命令列工具的即時檢查。只讀取、不會幫你啟動任何服務。</p></div>
        <div class="row">
          <span class="muted">上次檢查 ${when(d.checked)}・每 30 秒自動更新</span>
          <button type="button" class="btn primary" id="st-refresh">↻ 重新檢查</button>
        </div>
      </div>
      ${summaryPanel(s)}
      ${issues.length ? `
        <h2 class="svc-section svc-section-${s.off ? "off" : "warn"}">需要處理 <span class="svc-count">${issues.length}</span></h2>
        <div class="svc-grid">${issues.map(issueCard).join("")}</div>` : ""}
      ${healthy.length ? `
        <h2 class="svc-section svc-section-ok">運作正常 <span class="svc-count">${healthy.length}</span></h2>
        <div class="svc-grid svc-grid-compact">${healthy.map(okCard).join("")}</div>` : ""}`;
    $("#st-refresh", main).onclick = () => load();
  };
  await load();
  timer = setInterval(() => {
    if (!location.hash.startsWith("#/status")) return clearInterval(timer);
    load(true);
  }, 30000);
}
