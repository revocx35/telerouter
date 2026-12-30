"use strict";
// Usage: token history and subscription limits of Claude Code, Codex and Antigravity. Layout, chart and wording follow
// T3 Code's Usage page (MIT, (c) 2026 T3 Tools Inc., see THIRD_PARTY.md) in telerouter's colors.
// Uses el(), api(), act(), modal() and poll() from app.js. The page's CSP allows no inline style attribute,
// so sizes and colors that depend on data are set through element.style (css()).

const U_PROVIDERS = {
  codex: { label: "Codex", box: "100 100 411 411", icon: "M252.794 108.802C289.191 99.0484 326.265 110.305 351.148 135.135C385.113 126.072 422.85 134.862 449.492 161.505C476.136 188.149 484.925 225.888 475.862 259.85V259.854C500.696 284.735 511.95 321.81 502.198 358.207C492.447 394.602 464.161 421.084 430.215 430.217C421.083 464.162 394.603 492.448 358.206 502.199C321.812 511.951 284.734 500.693 259.852 475.864C225.887 484.927 188.15 476.137 161.507 449.495C134.864 422.851 126.073 385.111 135.136 351.149C110.304 326.266 99.0496 289.192 108.801 252.795C118.552 216.4 146.84 189.918 180.784 180.785C189.917 146.841 216.396 118.553 252.794 108.802ZM374.292 407.145C374.292 411.271 372.092 415.086 368.517 417.148L283.723 466.102C302.487 480.585 327.555 486.459 352.217 479.852C386.997 470.532 410.068 439.312 410.555 405.006V317.717C410.555 315.08 409.125 312.621 406.843 311.303L374.292 292.509V407.145ZM251.868 415.897C248.296 417.959 243.893 417.959 240.317 415.897L155.526 366.942C152.366 390.436 159.811 415.08 177.866 433.136H177.863C203.325 458.594 241.896 462.962 271.85 446.232L347.449 402.586C349.735 401.268 351.148 398.8 351.148 396.163V358.579L251.868 415.897ZM368.602 220.628C366.319 219.309 363.474 219.318 361.191 220.637L328.641 239.431L427.921 296.749C431.496 298.811 433.697 302.627 433.697 306.752V404.661C455.622 395.654 473.244 376.881 479.851 352.218C489.169 317.442 473.668 281.85 444.201 264.274L368.602 220.628ZM177.303 206.34C155.377 215.348 137.756 234.122 131.148 258.783C121.832 293.561 137.331 329.153 166.799 346.727L242.398 390.373C244.68 391.692 247.525 391.684 249.807 390.366L282.357 371.572L183.078 314.253C179.504 312.189 177.303 308.375 177.303 304.251V206.34ZM259.849 279.145V331.858L305.5 358.213L351.15 331.858V279.145L305.5 252.789L259.849 279.145ZM327.276 144.9C308.512 130.418 283.445 124.543 258.782 131.15C224.002 140.471 200.931 171.691 200.445 205.995V293.286C200.445 295.923 201.875 298.381 204.158 299.7L236.707 318.493V203.856C236.707 199.731 238.909 195.916 242.483 193.853L327.276 144.9ZM433.137 177.867C407.675 152.407 369.103 148.038 339.149 164.769L263.55 208.415C261.265 209.734 259.852 212.202 259.852 214.838V252.423L359.132 195.105C362.703 193.041 367.108 193.041 370.682 195.105L455.473 244.06C458.635 220.567 451.189 195.922 433.135 177.867H433.137Z" },
  claude: { label: "Claude Code", box: "0 0 256 257", icon: "m50.228 170.321 50.357-28.257.843-2.463-.843-1.361h-2.462l-8.426-.518-28.775-.778-24.952-1.037-24.175-1.296-6.092-1.297L0 125.796l.583-3.759 5.12-3.434 7.324.648 16.202 1.101 24.304 1.685 17.629 1.037 26.118 2.722h4.148l.583-1.685-1.426-1.037-1.101-1.037-25.147-17.045-27.22-18.017-14.258-10.37-7.713-5.25-3.888-4.925-1.685-10.758 7-7.713 9.397.649 2.398.648 9.527 7.323 20.35 15.75L94.817 91.9l3.889 3.24 1.555-1.102.195-.777-1.75-2.917-14.453-26.118-15.425-26.572-6.87-11.018-1.814-6.61c-.648-2.723-1.102-4.991-1.102-7.778l7.972-10.823L71.42 0 82.05 1.426l4.472 3.888 6.61 15.101 10.694 23.786 16.591 32.34 4.861 9.592 2.592 8.879.973 2.722h1.685v-1.556l1.36-18.211 2.528-22.36 2.463-28.776.843-8.1 4.018-9.722 7.971-5.25 6.222 2.981 5.12 7.324-.713 4.73-3.046 19.768-5.962 30.98-3.889 20.739h2.268l2.593-2.593 10.499-13.934 17.628-22.036 7.778-8.749 9.073-9.657 5.833-4.601h11.018l8.1 12.055-3.628 12.443-11.342 14.388-9.398 12.184-13.48 18.147-8.426 14.518.778 1.166 2.01-.194 30.46-6.481 16.462-2.982 19.637-3.37 8.88 4.148.971 4.213-3.5 8.62-20.998 5.184-24.628 4.926-36.682 8.685-.454.324.519.648 16.526 1.555 7.065.389h17.304l32.21 2.398 8.426 5.574 5.055 6.805-.843 5.184-12.962 6.611-17.498-4.148-40.83-9.721-14-3.5h-1.944v1.167l11.666 11.406 21.387 19.314 26.767 24.887 1.36 6.157-3.434 4.86-3.63-.518-23.526-17.693-9.073-7.972-20.545-17.304h-1.36v1.814l4.73 6.935 25.017 37.59 1.296 11.536-1.814 3.76-6.481 2.268-7.13-1.297-14.647-20.544-15.1-23.138-12.185-20.739-1.49.843-7.194 77.448-3.37 3.953-7.778 2.981-6.48-4.925-3.436-7.972 3.435-15.749 4.148-20.544 3.37-16.333 3.046-20.285 1.815-6.74-.13-.454-1.49.194-15.295 20.999-23.267 31.433-18.406 19.702-4.407 1.75-7.648-3.954.713-7.064 4.277-6.286 25.47-32.405 15.36-20.092 9.917-11.6-.065-1.686h-.583L44.07 198.125l-12.055 1.555-5.185-4.86.648-7.972 2.463-2.593 20.35-13.999-.064.065Z" },
  antigravity: { label: "Antigravity", box: "0 0 24 24", icon: "M12 2C12.8 7.6 16.4 11.2 22 12C16.4 12.8 12.8 16.4 12 22C11.2 16.4 7.6 12.8 2 12C7.6 11.2 11.2 7.6 12 2Z" },
};
const U_ORDER = Object.keys(U_PROVIDERS);
const U_WASTE_ORDER = ["claude", "codex", "antigravity", "antigravity_3p"];
const U_WINDOWS = [[1, "Past 24h"], [7, "7 days"], [30, "30 days"], [90, "90 days"]];
const U_METRICS = [["cost", "Cost", "c"], ["tokens", "Tokens", "t"], ["limits", "Limits", "l"], ["waste", "No waste", "n"]];
const U_ICONS = {
  down: "m6 9 6 6 6-6", refresh: "M3 12a9 9 0 0 1 15-6.7L21 8M21 3v5h-5M21 12a9 9 0 0 1-15 6.7L3 16M3 21v-5h5",
  info: "M12 3a9 9 0 1 0 .01 0M12 11v5m0-8v.01", check: "m5 12 5 5L20 7", alert: "M12 3a9 9 0 1 0 .01 0M12 8v4m0 4v.01",
  restore: "M20 12a8 8 0 1 1-2.6-5.9L20 8.5M20 3.5v5h-5",
  sliders: "M4 6h10m4 0h2M14 4v4M4 12h2m4 0h10M10 10v4M4 18h8m4 0h4M12 16v4", plus: "M12 5v14M5 12h14", x: "M6 6l12 12M18 6 6 18",
  ahead: "m3 17 6-6 4 4 8-8m-6 0h6v6", under: "m3 7 6 6 4-4 8 8m-6 0h6v-6", on: "m12 14 4-4M3.3 19a10 10 0 1 1 17.4 0",
  ticket: "M3 8a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2 2 2 0 0 0 0 4v0a2 2 0 0 0 0 4 2 2 0 0 1-2 2H5a2 2 0 0 1-2-2 2 2 0 0 0 0-4 2 2 0 0 0 0-4M13 6v2m0 3v2m0 3v2",
};

// ---------------------------------------------------------------------------------------------- small pieces
function uSvg(tag, attrs, ...kids) {
  const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) e.setAttribute(k, v);
  e.append(...kids.flat());
  return e;
}
function uIcon(name, cls) {
  return uSvg("svg", { viewBox: "0 0 24 24", class: "u-ic " + (cls || ""), "aria-hidden": "true" }, uSvg("path", { d: U_ICONS[name] }));
}
function uMark(p) {
  return uSvg("svg", { viewBox: U_PROVIDERS[p].box, class: "u-mark " + p, role: "img", "aria-label": U_PROVIDERS[p].label },
    uSvg("path", { d: U_PROVIDERS[p].icon, "fill-rule": "evenodd" }));
}
function css(node, styles) {
  for (const [k, v] of Object.entries(styles)) k.startsWith("--") ? node.style.setProperty(k, v) : node.style[k] = v;
  return node;
}
const uColor = p => `var(--u-${p})`;
const uInk = pct => `color-mix(in oklab, var(--accent) ${pct}%, var(--panel))`;

function uToggle(label, options, value, onChange) {
  return el("div", { class: "u-toggle", role: "group", "aria-label": label }, options.map(([v, text, title]) =>
    el("button", { type: "button", "aria-pressed": String(v === value), title: title || null, onclick: () => { if (v !== value) onChange(v); } }, text)));
}

// One popup for the page: menus open on click, details on hover, focus or tap.
const uPop = { node: null, anchor: null, timer: 0, off: null };
function uPopClose() {
  clearTimeout(uPop.timer);
  if (uPop.off) uPop.off();
  uPop.node?.remove();
  uPop.anchor?.removeAttribute("data-open");
  if (uPop.anchor?.hasAttribute("aria-expanded")) uPop.anchor.setAttribute("aria-expanded", "false");
  uPop.node = uPop.anchor = uPop.off = null;
}
function uPopOpen(anchor, body, { cls = "", side = "top" } = {}) {
  uPopClose();
  const node = el("div", { class: "u-pop " + cls }, body);
  document.body.append(node);
  Object.assign(uPop, { node, anchor });
  anchor.setAttribute("data-open", "");
  if (anchor.hasAttribute("aria-expanded")) anchor.setAttribute("aria-expanded", "true");
  const place = () => {
    if (!anchor.isConnected) return uPopClose();
    const a = anchor.getBoundingClientRect(), w = node.offsetWidth, h = node.offsetHeight;
    const above = a.top - h - 6, below = a.bottom + 6;
    const top = side === "top" ? (above >= 8 ? above : below) : (below + h <= innerHeight - 8 || above < 8 ? below : above);
    const left = side === "top" ? a.left + a.width / 2 - w / 2 : a.left;
    css(node, { left: Math.max(8, Math.min(left, innerWidth - w - 8)) + "px", top: Math.max(8, Math.min(top, innerHeight - h - 8)) + "px" });
  };
  place();
  const outside = e => { if (!node.contains(e.target) && !anchor.contains(e.target)) uPopClose(); };
  const key = e => { if (e.key === "Escape") { const back = anchor; uPopClose(); back.focus?.(); } };
  document.addEventListener("pointerdown", outside);
  document.addEventListener("keydown", key);
  window.addEventListener("scroll", place, true);
  window.addEventListener("resize", place);
  window.addEventListener("hashchange", uPopClose);
  uPop.off = () => {
    document.removeEventListener("pointerdown", outside);
    document.removeEventListener("keydown", key);
    window.removeEventListener("scroll", place, true);
    window.removeEventListener("resize", place);
    window.removeEventListener("hashchange", uPopClose);
  };
  return node;
}
function uHover(anchor, body, opt) {
  const later = () => { clearTimeout(uPop.timer); uPop.timer = setTimeout(uPopClose, 140); };
  const open = () => {
    clearTimeout(uPop.timer);
    if (uPop.anchor === anchor || !anchor.isConnected) return;
    const n = uPopOpen(anchor, body(), opt);
    n.addEventListener("pointerenter", () => clearTimeout(uPop.timer));
    n.addEventListener("pointerleave", later);
  };
  anchor.addEventListener("pointerenter", e => { if (e.pointerType === "mouse") open(); });
  anchor.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") later(); });
  anchor.addEventListener("focus", () => { if (anchor.matches(":focus-visible")) open(); });
  anchor.addEventListener("blur", () => { if (uPop.node && !uPop.node.matches(":hover")) later(); });
  anchor.addEventListener("click", open);
  return anchor;
}

// ---------------------------------------------------------------------------------------------- numbers and dates
const uUsd = v => new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(v);
const uCount = v => new Intl.NumberFormat("en-US").format(Math.round(v));
const uTrim = v => { const a = Math.abs(v); return v.toFixed(a >= 100 ? 0 : a >= 10 ? 1 : 2).replace(/\.0+$/, ""); };
function uTokens(v) {
  if (Math.abs(Math.round(v)) < 1000) return uCount(v);
  let s = v / 1000, i = 0;
  while (Math.abs(Number(uTrim(s))) >= 1000 && i < 3) { s /= 1000; i++; }      // 999,999 is 1M, not 1000K
  return uTrim(s) + "KMBT"[i];
}
function uPercent(share) {
  const p = share * 100;
  return p > 0 && p < 0.1 ? "<0.1%" : p < 100 && p > 99.9 ? ">99.9%" : p.toFixed(1) + "%";
}
const uPlural = (n, one) => `${uCount(n)} ${one}${n === 1 ? "" : "s"}`;
const uDay = d => new Date(d + "T00:00:00Z").toLocaleDateString("en-US", { timeZone: "UTC", month: "short", day: "numeric" });
const U_H12 = new Intl.DateTimeFormat(undefined, { hour: "numeric" }).resolvedOptions().hour12 === true;
const uTime = (ms, tz, opt) => new Date(ms).toLocaleString("en-US", { timeZone: tz, ...(U_H12 ? { hour12: true } : { hourCycle: "h23" }), ...opt });
const uHour = (ms, tz) => U_H12 ? uTime(ms, tz, { hour: "numeric" }) : uTime(ms, tz, { hour: "2-digit" }).slice(0, 2) + ":00";
const uDate = (ms, tz) => new Date(ms).toLocaleDateString("en-US", { timeZone: tz, month: "short", day: "numeric" });
function uDuration(ms) {
  const m = Math.floor(Math.max(0, ms) / 60000), d = Math.floor(m / 1440), h = Math.floor(m % 1440 / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m % 60}m` : `${ms > 0 ? Math.max(1, m) : 0}m`;
}

// ---------------------------------------------------------------------------------------------- adding buckets up
function uMerge(data, keep) {
  const m = { cost: 0, total: 0, tokens: [0, 0, 0, 0, 0], parts: [0, 0, 0, 0], fast: 0, ultrafast: 0, premium: 0, savings: 0,
    records: 0, unpriced: 0, sessions: 0, providers: {}, models: new Map(), periods: new Map() };
  const provider = p => m.providers[p] ||= { cost: 0, total: 0, sessions: 0 };
  for (const b of data.buckets) {
    if (!keep(b)) continue;
    const [input, read, write, out] = b.tokens, total = input + read + write + out;    // thinking is part of output
    const key = b.provider + ":" + b.model;
    if (!m.models.has(key)) m.models.set(key, { key, provider: b.provider, model: b.model, cost: 0, total: 0,
      tokens: [0, 0, 0, 0, 0], records: 0, unpriced: 0, unpricedTokens: 0 });
    if (!m.periods.has(b.period)) m.periods.set(b.period, { cost: 0, total: 0, by: {} });
    const mod = m.models.get(key), per = m.periods.get(b.period), by = per.by[b.provider] ||= { cost: 0, total: 0 };
    for (const t of [m, provider(b.provider), mod, per, by]) { t.cost += b.cost; t.total += total; }
    b.tokens.forEach((v, i) => { m.tokens[i] += v; mod.tokens[i] += v; });
    b.parts.forEach((v, i) => m.parts[i] += v);
    for (const k of ["fast", "ultrafast", "premium", "savings", "records", "unpriced"]) m[k] += b[k];
    mod.records += b.records; mod.unpriced += b.unpriced; mod.unpricedTokens += b.unpriced_tokens;
  }
  for (const s of data.sessions) if (keep(s)) { provider(s.provider).sessions += s.count; m.sessions += s.count; }
  return m;
}
const uCostUnknown = mod => mod.cost === 0 && mod.records > 0 && mod.unpriced === mod.records;
const uTokenSegments = t => [["Input", t[0], uInk(58)], ["Cache read", t[1], uInk(28)], ["Cache write", t[2], uInk(76)],
  ["Thinking", t[4], uInk(42)], [t[4] ? "Other output" : "Output", t[3] - t[4], uInk(100)]];
const uCostSegments = m => {
  const rest = m.cost - m.parts.reduce((a, b) => a + b, 0);
  return [["Input", m.parts[0], uInk(58)], ["Cache read", m.parts[1], uInk(28)], ["Cache write", m.parts[2], uInk(76)],
    ["Output", m.parts[3], uInk(100)], ["Other", rest >= 0.005 ? rest : 0, uInk(42)]];
};
const uSpeedSegments = m => [["Standard", Math.max(0, m.cost - m.fast - m.ultrafast), uInk(34)], ["Fast", m.fast, uInk(66)],
  ["Ultrafast", m.ultrafast, uInk(100)]];
const uPremium = m => el("span", { class: "u-sub" }, "Premium ", el("span", { class: "u-num" }, uUsd(m.premium)));

function uShareBar(label, segments, format, aside) {
  const seen = segments.filter(s => s[1] > 0), total = seen.reduce((a, s) => a + s[1], 0);
  if (!total) return null;
  return el("div", { class: "u-share" },
    el("div", { class: "u-between" }, el("h3", {}, label), aside),
    el("div", { class: "u-bar", "aria-hidden": "true" }, seen.map(([name, v, color]) =>
      uHover(css(el("div"), { flex: `${v / total * 100} 1 0`, backgroundColor: color }),
        () => `${name} · ${format(v)} · ${uPercent(v / total)}`, { cls: "tip" }))),
    el("ul", { "aria-label": label }, seen.map(([name, v, color]) => el("li", {},
      css(el("i", { "aria-hidden": "true" }), { backgroundColor: color }), el("span", {}, name), " ",
      el("span", { class: "u-num" }, format(v)), el("span", { class: "u-sr" }, `, ${uPercent(v / total)}`)))));
}

// ---------------------------------------------------------------------------------------------- the chart
const U_W = 960, U_HT = 260, U_TOP = 8;
function uScale(peak, minStep) {
  if (peak <= 0) return { max: 0, ticks: [0] };
  const raw = peak / 4, mag = 10 ** Math.floor(Math.log10(raw)), n = raw / mag;
  const step = Math.max((n > 5 ? 10 : n > 2 ? 5 : n > 1 ? 2 : 1) * mag, minStep), max = Math.ceil(peak / step) * step, ticks = [];
  for (let v = 0; v <= max + step * 1e-6; v += step) ticks.push(v);
  return { max, ticks };
}
// a smooth line that never overshoots its points (monotone cubic)
function uCurve(pts) {
  if (pts.length < 2) return "";
  const n = pts.length, slope = [], tan = new Array(n).fill(0);
  for (let i = 0; i < n - 1; i++) slope.push((pts[i + 1][1] - pts[i][1]) / (pts[i + 1][0] - pts[i][0]));
  tan[0] = slope[0]; tan[n - 1] = slope[n - 2];
  for (let i = 1; i < n - 1; i++) tan[i] = slope[i - 1] * slope[i] <= 0 ? 0 : (slope[i - 1] + slope[i]) / 2;
  for (let i = 0; i < n - 1; i++) {
    if (!slope[i]) { tan[i] = tan[i + 1] = 0; continue; }
    const a = tan[i] / slope[i], b = tan[i + 1] / slope[i], r = a * a + b * b;
    if (r > 9) { const k = 3 / Math.sqrt(r); tan[i] = k * a * slope[i]; tan[i + 1] = k * b * slope[i]; }
  }
  let d = `M${pts[0].map(v => v.toFixed(2))}`;
  for (let i = 0; i < n - 1; i++) {
    const [x0, y0] = pts[i], [x1, y1] = pts[i + 1], dx = (x1 - x0) / 3;
    d += ` C${[x0 + dx, y0 + tan[i] * dx, x1 - dx, y1 - tan[i + 1] * dx, x1, y1].map(v => v.toFixed(2)).join(" ")}`;
  }
  return d;
}
function uChart(win, merged, providers, metric) {
  const field = metric === "tokens" ? "total" : "cost", fmt = metric === "tokens" ? uTokens : uUsd;
  const hourly = win.resolution === "hour", tz = win.timezone, periods = win.periods;
  const value = (per, p) => merged.periods.get(per)?.by[p]?.[field] || 0;
  const total = per => providers.reduce((a, p) => a + value(per, p), 0);
  const { max, ticks } = uScale(Math.max(0, ...periods.flatMap(x => providers.map(p => value(x, p)))), metric === "tokens" ? 1 : 0.01);
  const y = v => max ? U_HT - v / max * (U_HT - U_TOP) : U_HT, step = periods.length < 2 ? 0 : U_W / (periods.length - 1);
  const name = per => hourly ? uHour(per, tz) : uDay(per);
  const longName = per => !hourly ? uDay(per) : `${uHour(per, tz)} ${uDate(per, tz) === uDate(win.until, tz) ? "today" : "yesterday"}`;
  const lines = providers.map(p => ({ p, sum: periods.reduce((a, x) => a + value(x, p), 0),
    d: uCurve(periods.map((x, i) => [i * step, y(value(x, p))])) })).sort((a, b) => b.sum - a.sum);
  const cross = uSvg("line", { y1: U_TOP, y2: U_HT, class: "u-cross", "vector-effect": "non-scaling-stroke", visibility: "hidden" });
  const plot = el("div", { class: "u-plot" }, uSvg("svg", { viewBox: `0 0 ${U_W} ${U_HT}`, preserveAspectRatio: "none", "aria-hidden": "true" },
    ticks.map(t => uSvg("line", { x1: 0, x2: U_W, y1: y(t), y2: y(t), class: "u-grid", "vector-effect": "non-scaling-stroke" })),
    lines.map(l => uSvg("path", { d: l.d ? `${l.d} L${U_W} ${U_HT} L0 ${U_HT} Z` : "", class: "u-area " + l.p })),
    lines.map(l => uSvg("path", { d: l.d, class: "u-line " + l.p, "vector-effect": "non-scaling-stroke" })), cross));
  let tip = null, shown = -1;
  const leave = () => { tip?.remove(); tip = null; shown = -1; cross.setAttribute("visibility", "hidden"); };
  const move = e => {
    const r = plot.getBoundingClientRect();
    if (!r.width || !periods.length) return;
    const x = Math.min(r.width, Math.max(0, e.clientX - r.left)), yy = Math.min(r.height, Math.max(0, e.clientY - r.top));
    const i = Math.min(periods.length - 1, Math.round(x / r.width * (periods.length - 1)));
    if (i !== shown) {
      shown = i; tip?.remove();
      for (const a of ["x1", "x2"]) cross.setAttribute(a, i * step);
      cross.setAttribute("visibility", "visible");
      plot.append(tip = el("div", { class: "u-tip" }, el("div", { class: "u-sub" }, longName(periods[i])),
        providers.map(p => el("div", { class: "u-between" }, el("span", { class: "u-who" }, css(el("i"), { backgroundColor: uColor(p) }), uMark(p),
          U_PROVIDERS[p].label), el("span", { class: "u-num" }, fmt(value(periods[i], p))))),
        el("div", { class: "u-between sum" }, el("span", {}, "Total"), el("span", { class: "u-num" }, fmt(total(periods[i]))))));
    }
    const put = (at, size, room) => Math.min(Math.max(0, at + 12 + size <= room ? at + 12 : at - 12 - size), Math.max(0, room - size));
    css(tip, { left: put(x, tip.offsetWidth, r.width) + "px", top: put(yy, tip.offsetHeight, r.height) + "px" });
  };
  plot.addEventListener("pointermove", move);
  plot.addEventListener("pointerdown", move);
  plot.addEventListener("pointerleave", leave);
  const ends = periods.length ? [periods[0], periods[Math.floor(periods.length / 2)], periods[periods.length - 1]] : [];
  return el("div", { class: "u-chart" },
    el("div", { class: "u-axes" }, el("div", { class: "u-yaxis", "aria-hidden": "true" }, ticks.map(t =>
      css(el("span", {}, t ? fmt(t) : "0"), { top: y(t) / U_HT * 100 + "%" }))), plot),
    el("div", { class: "u-xaxis", "aria-hidden": "true" }, ends.map(x => el("span", {}, name(x)))),
    el("div", { class: "u-sr" }, el("table", {},
      el("caption", {}, `${hourly ? "Hourly" : "Daily"} ${metric === "tokens" ? "processed tokens" : "cost"} by provider`),
      el("tr", {}, el("th", {}, hourly ? "Hour" : "Day"), providers.map(p => el("th", {}, U_PROVIDERS[p].label)), el("th", {}, "Total")),
      periods.map(x => el("tr", {}, el("th", {}, longName(x)), providers.map(p => el("td", {}, fmt(value(x, p)))), el("td", {}, fmt(total(x))))))));
}

// ---------------------------------------------------------------------------------------------- limits
const U_PACE = { ahead: "Ahead of pace: spending faster than the window elapses", on: "On pace with the window",
  under: "Under pace: headroom left for the rest of the window" };
const uLeft = w => Math.round(100 - w.used);
function uElapsed(w, now) {
  return w.resets_at && w.minutes ? Math.max(0, Math.min(1, 1 - (w.resets_at - now) / (w.minutes * 60000))) : null;
}
const uPace = (used, elapsed) => used - elapsed * 100 > 5 ? "ahead" : used - elapsed * 100 < -5 ? "under" : "on";
function uResets(w, now, style) {
  if (!w.resets_at) return "";
  if (w.resets_at <= now) return "resets now";
  const d = uDuration(w.resets_at - now);
  return style === "refill" ? d : style === "in" ? "in " + d : "resets in " + d;
}
function uPools(accounts, now) {
  const pools = [];
  for (const p of U_ORDER) {
    const mine = accounts.filter(a => a.provider === p && a.windows.length);
    if (!mine.length) continue;
    const rows = new Map();
    for (const a of mine) for (let w of a.windows) {
      let refill = w.used;
      // a spent week blocks the session too, until the week resets
      const week = w.kind === "session" && a.windows.find(x => (x.id === "seven_day" || x.id === "weekly" || (w.id.endsWith("-5h") && x.id === w.id.replace(/-5h$/, "-weekly"))) && x.used >= 100);
      if (week) { w = { ...w, used: 100, resets_at: Math.max(week.resets_at || 0, w.used >= 100 ? w.resets_at || 0 : 0) || null, minutes: null }; refill = 100; }
      if (!rows.has(w.id)) rows.set(w.id, { id: w.id, kind: w.kind, label: w.label, members: [] });
      rows.get(w.id).members.push({ account: a, window: w, refill });
    }
    const order = { session: 0, weekly: 1, monthly: 2 };
    pools.push({ provider: p, accounts: mine, windows: [...rows.values()].sort((a, b) => order[a.kind] - order[b.kind]).map(r => {
      const n = r.members.length, used = r.members.reduce((s, x) => s + x.window.used, 0) / n;
      const timed = r.members.map(x => [x.window.used, uElapsed(x.window, now)]).filter(x => x[1] !== null);
      return { ...r, left: Math.round(100 - used), pace: timed.length ? uPace(timed.reduce((s, x) => s + x[0], 0) / timed.length,
        timed.reduce((s, x) => s + x[1], 0) / timed.length) : null,
        next: r.members.map(x => ({ at: x.window.resets_at, back: Math.round(x.refill / n) }))
          .filter(x => x.at > now && x.back > 0).sort((a, b) => a.at - b.at)[0] };
    }) });
  }
  return pools;
}
function uAccountName(a, all) {
  const same = all.filter(x => x.provider === a.provider);
  return same.length > 1 ? `Account ${same.indexOf(a) + 1}` : U_PROVIDERS[a.provider].label;
}
function uAccountDetails(a, w, back, now, name) {
  const elapsed = uElapsed(w, now), row = (k, v) => el("div", {}, el("dt", {}, k), el("dd", {}, v));
  const mail = a.email ? el("button", { type: "button", class: "u-mail", "aria-label": "Show account email" }, "Show email") : null;
  if (mail) mail.addEventListener("click", () => { const on = mail.classList.toggle("on"); mail.textContent = on ? a.email : "Show email"; });
  return el("div", { class: "u-details" },
    el("div", {}, el("div", { class: "u-who strong" }, uMark(a.provider), name), mail),
    el("dl", {}, a.plan ? row("Plan", a.plan) : null, row("Signed in", a.sources.map(s => s.label).join(", "))),
    el("dl", {}, row("Left", `${uLeft(w)}%`),
      w.resets_at ? row("Resets", `${uTime(w.resets_at, undefined, { weekday: "short", hour: "numeric", minute: "2-digit" })} · ${uResets(w, now, "in")}`) : null,
      elapsed !== null ? row("Even pace", `${Math.round((1 - elapsed) * 100)}% left by now`) : null,
      back > 0 && name !== U_PROVIDERS[a.provider].label ? row("Restores", `+${back}% of pool`) : null),
    a.credits ? el("dl", {}, row("Reset credits", `${a.credits} banked${a.credits_expire ? ` · expires in ${uDuration(a.credits_expire - now)}` : ""}`)) : null);
}
function uLimitCard(pool, win, all, now) {
  const many = pool.accounts.length > 1;
  return el("div", { class: "u-limit" },
    el("div", { class: "u-limit-head" }, el("span", { class: "u-title" }, win.label),
      el("span", { class: "u-left" }, el("b", {}, `${win.left}%`), " left ", win.pace ? uHover(el("span", { class: "u-pace", role: "img", tabindex: "0",
        "aria-label": U_PACE[win.pace] }, uIcon(win.pace)), () => U_PACE[win.pace], { cls: "tip" }) : null),
      many && win.next ? el("span", { class: "u-sub" }, uIcon("restore"), " ", el("span", { class: "u-num" }, `+${win.next.back}%`), ` in ${uDuration(win.next.at - now)}`) : null),
    el("div", { class: "u-segments" }, win.members.map(({ account: a, window: w, refill }) => {
      const left = uLeft(w), elapsed = uElapsed(w, now), name = uAccountName(a, all), back = Math.round(refill / win.members.length);
      const seg = el("button", { type: "button", class: "u-seg", "aria-label": [`${name}, ${win.label}: ${left}% left`, uResets(w, now),
        elapsed === null ? "" : `${Math.round((1 - elapsed) * 100)}% of the window left`, a.credits ? uPlural(a.credits, "reset credit") + " banked" : ""].filter(Boolean).join(", ") },
        css(el("span", { class: "u-fill" }), { width: left + "%", backgroundColor: uColor(a.provider) }),
        left < 100 && w.resets_at ? css(el("span", { class: "u-hatch " + a.provider }), { width: Math.min(100 - left, refill) + "%" }) : null,
        elapsed === null ? null : css(el("span", { class: "u-even" }), { left: `clamp(3px, ${(1 - elapsed) * 100}%, calc(100% - 3px))` }),
        el("span", { class: "u-seg-text" }, many ? el("span", {}, name, " ", el("b", {}, left + "%")) : null,
          w.resets_at || a.credits ? el("span", { class: "u-refill" }, w.resets_at > now ? uIcon("restore") : null, uResets(w, now, "refill"),
            a.credits ? [w.resets_at ? " · " : "", uIcon("ticket"), String(a.credits)] : null) : null));
      return uHover(seg, () => uAccountDetails(a, w, back, now, name));
    })));
}
function uLimits(res, st, now) {
  const seen = a => !st.hidden.includes(a.provider) && (st.sources === null || a.sources.some(s => st.sources.has(s.id)));
  const accounts = res.accounts.filter(seen), pools = uPools(accounts, now);
  const notes = [...accounts.filter(a => a.error && a.error !== "This account has no subscription limits.")
    .map(a => `${U_PROVIDERS[a.provider].label} on ${a.sources.map(s => s.label).join(", ")}: ${a.error}`),
    ...res.sources.filter(s => s.error && (st.sources === null || st.sources.has(s.id))).map(s => `${s.label}: ${s.error}`)];
  return el("div", { class: "u-limits" },
    pools.length || notes.length ? null : el("p", { class: "u-empty" }, "No provider on the selected machines reports subscription limits."),
    pools.map(p => el("section", {}, el("h2", { class: "u-who" }, uMark(p.provider), p.provider === "claude" ? "Claude" : U_PROVIDERS[p.provider].label),
      p.windows.map(w => uLimitCard(p, w, accounts, now)))),
    notes.length ? el("div", { class: "u-note", role: "status" }, uIcon("alert"), el("div", {}, notes.map(n => el("p", {}, n)))) : null);
}

// ---------------------------------------------------------------------------------------------- dialogs
function uModelDialog(key, data, keep, metric, setPrice) {
  const m = uMerge(data, b => keep(b) && b.provider + ":" + b.model === key), all = uMerge(data, keep), mod = m.models.get(key);
  if (!mod) return;
  const unknown = uCostUnknown(mod), [input, read, write] = mod.tokens, prompt = input + read + write, priced = mod.total - mod.unpricedTokens;
  const stats = [["Cost", unknown ? "Unpriced" : uUsd(mod.cost)], ["Tokens", uTokens(mod.total)],
    unknown || priced <= 0 ? null : ["Per 1M tokens", uUsd(mod.cost / priced * 1e6)], prompt ? ["Cache hit", uPercent(read / prompt)] : null];
  uPopClose();
  const close = modal(el("span", { class: "u-who" }, uMark(mod.provider), mod.model), el("div", { class: "u-model usage-ui" },
    el("p", { class: "u-sub" }, U_PROVIDERS[mod.provider].label + (unknown ? "" : ` · ${uPercent(all.cost ? mod.cost / all.cost : 0)} of cost`)),
    el("dl", { class: "u-stats" }, stats.filter(Boolean).map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, v)))),
    uChart(data.window, m, [mod.provider], unknown ? "tokens" : metric),
    el("div", { class: "u-shares" }, unknown ? null : uShareBar("Cost by type", uCostSegments(m), uUsd),
      uShareBar("Tokens by type", uTokenSegments(mod.tokens), uTokens),
      m.fast + m.ultrafast > 0 ? uShareBar("Cost by speed", uSpeedSegments(m), uUsd, uPremium(m)) : null),
    mod.unpricedTokens ? el("div", { class: "u-between" }, el("span", { class: "u-sub" }, `${uTokens(mod.unpricedTokens)} tokens have no known price`),
      el("button", { class: "primary", onclick: () => { close(); setPrice(mod.model); } }, "Set price")) : null));
}

const U_PRICE_FIELDS = [["input", "Input"], ["output", "Output"], ["cache_read", "Cache read"], ["cache_write", "Cache write"]];
function uPriceDialog(data, model, done) {
  const rows = el("tbody"), err = el("p", { class: "err", role: "alert" });
  const add = (name, price, alias, fixed) => {
    const cells = U_PRICE_FIELDS.map(([k, label], i) => inp(k, price?.[k] ?? "", { inputmode: "decimal", autocomplete: "off",
      "aria-label": label + " price", placeholder: i > 1 ? "Input rate" : "0.00" }));
    const id = inp("model", name, { list: "u-models", placeholder: "Model ID", autocomplete: "off", spellcheck: "false", "aria-label": "Model ID", readonly: fixed });
    const map = inp("alias", alias, { list: "u-models", placeholder: "Optional", autocomplete: "off", spellcheck: "false", "aria-label": "Map to model" });
    const sync = () => cells.forEach(c => { c.disabled = map.value.trim() !== ""; });
    map.addEventListener("input", sync);
    const tr = el("tr", {}, el("td", {}, id), el("td", {}, map), cells.map(c => el("td", {}, c)),
      el("td", {}, el("button", { type: "button", class: "u-icon", title: "Reset to automatic", "aria-label": "Remove this price", onclick: () => tr.remove() }, uIcon("x"))));
    sync(); rows.append(tr);
    return fixed || name ? cells[0] : id;
  };
  for (const [k, p] of Object.entries(data.prices)) add(k, p, "", true);
  for (const [k, a] of Object.entries(data.aliases)) add(k, null, a, true);
  const have = model && [...rows.children].find(tr => tr.querySelector("[name=model]").value === model);
  const focus = have ? have.querySelector("[name=input]") : model || !rows.children.length ? add(model || "", null, "") : null;
  const save = async () => {
    const body = { prices: {}, aliases: {} };
    err.textContent = "";
    for (const tr of rows.children) {
      const v = formData(tr), name = v.model.trim(), num = s => s.trim() === "" ? null : Number(s.trim().replace(",", "."));
      if (!name && !v.alias.trim() && !U_PRICE_FIELDS.some(([k]) => v[k].trim())) continue;
      const nums = U_PRICE_FIELDS.map(([k]) => num(v[k]));
      if (!name) err.textContent = "Enter a model ID.";
      else if (name in body.prices || name in body.aliases) err.textContent = `${name} is in the list twice.`;
      else if (v.alias.trim()) body.aliases[name] = v.alias.trim();
      else if (nums.some(x => x !== null && !(x >= 0 && x <= 100000))) err.textContent = `${name}: prices are numbers from 0 to 100000.`;
      else if (nums[0] === null || nums[1] === null) err.textContent = `${name}: enter an input and an output price.`;
      else body.prices[name] = Object.fromEntries(U_PRICE_FIELDS.map(([k], i) => [k, nums[i]]));
      if (err.textContent) return;
    }
    try { await api("PUT", "/api/usage/prices", body); } catch (e) { err.textContent = typeof e.message === "string" ? e.message : "Could not save."; return; }
    close(); toast("Model prices saved"); done();
  };
  uPopClose();
  const close = modal("Custom model prices", el("div", { class: "u-prices usage-ui" },
    el("p", { class: "u-sub" }, "Prices and mappings apply to all past and future usage. USD per million tokens."),
    el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, el("tr", {}, el("th", {}, "Model ID"), el("th", {}, "Map to"),
      U_PRICE_FIELDS.map(f => el("th", {}, f[1])), el("th", {}, el("button", { type: "button", class: "u-icon", title: "Add model price",
        "aria-label": "Add model price", onclick: () => add("", null, "").focus() }, uIcon("plus"))))), rows)),
    el("datalist", { id: "u-models" }, data.models.map(m => el("option", { value: m }))),
    el("p", { class: "u-sub" }, "Blank cache rates use the input price. Enter 0 for free tokens. A mapped model’s usage counts as the model it maps to."), err),
    () => [el("button", { class: "primary", onclick: save }, "Save")]);
  focus?.focus();
}

// ---------------------------------------------------------------------------------------------- no waste tasks
const U_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const U_DAYS_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function uFormatRunning(list) {
  const counts = new Map();
  for (const name of list) counts.set(name, (counts.get(name) || 0) + 1);
  return [...counts.entries()].map(([n, c]) => c > 1 ? `${n} ×${c}` : n).join(", ");
}

function uWasteState(a, rule, res) {
  const at = ts => new Date(ts * 1000).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit", timeZone: res.rules.timezone });
  const left = a.left === null ? "" : `${Math.round(a.left)}% of the week left. `;
  if (!rule.enabled) return left + "Off.";
  if (!a.tasks_on) return left + "No task is turned on.";
  const next = !a.rounds ? "Continuous tasks repeat" : a.next && a.next * 1000 > Date.now() ? `Next round ${at(a.next)}` : "Next round soon";
  const keep = a.keep ?? rule.keep;
  const sessKeep = a.session_keep ?? rule.session_keep ?? res.session_min;
  const burnNote = a.session_burning ? ` (burning full session until ${rule.session_burn_end})` : "";
  const target = keep > rule.keep ? `today's ${keep}% reserve (end goal ${rule.keep}%)` : `${rule.keep}% is left`;
  const resetTail = a.resets ? ` or the week resets ${at(a.resets)}` : "";
  const resetParen = a.resets ? ` (week resets ${at(a.resets)})` : "";
  const resetUntil = a.resets ? `the week resets ${at(a.resets)}` : "the next active day";
  const sessWait = a.session_resume ? `resumes ${at(a.session_resume)}` : "waiting for it to reset";
  const p = a.panic;
  const activeText = p && p.active
    ? `Panic: targeting ${p.slots} parallel (${p.effort} effort, ~${p.est_pct}% / ~${p.est_minutes}m avg${p.measured ? "" : " est."}, ~${p.runs_needed} runs before ${at(p.deadline)}), until ${target}${resetTail}${burnNote}.`
    : `${next}${a.rounds && a.continuous ? "; continuous tasks repeat in between" : ""}, until ${target}${resetTail}${burnNote}.`;
  return (a.running.length ? `Running now: ${uFormatRunning(a.running)}. ` : "") + left + ({
    unknown: "Waiting for the limits of this machine; nothing starts without them.",
    no_week: "This plan reports no weekly limit, so nothing starts.",
    not_begun: "A new week has not begun yet, so there is nothing to lose.",
    waiting: `Starts ${at(a.start)}${a.resets ? `, the week resets ${at(a.resets)}` : ""}.`,
    day_reached: `Today's ${keep}% reserve is reached. Daily reserve drops to ${a.resume_keep}% ${at(a.resume)}; eligible tasks may run again then${resetParen}.`,
    reached: `Your ${keep}% is reached: no more tasks until ${resetUntil}.`,
    session: sessKeep > 0 ? `Session at ${Math.round(a.session_left ?? 0)}% (keeping ${sessKeep}%): ${sessWait}.` : `Session exhausted (0% left): ${sessWait}.`,
    done: `Every task had its turn, or its machine is not connected.${a.resets ? ` The week resets ${at(a.resets)}.` : ""}`,
    active: activeText }[a.state] || "");
}
function uWaste() {
  let res = null, seq = 0;
  const board = taskBoard(true, () => res?.rules), rules = el("div", { class: "u-rules" }), lines = {}, controls = {}, dirty = new Set();
  const tzInp = inp("timezone", "", { "aria-label": "Schedule time zone", placeholder: "Europe/Istanbul", spellcheck: "false" });
  tzInp.addEventListener("input", () => dirty.add("timezone"));
  const modelCache = {};
  const draw = () => {
    for (const p of U_WASTE_ORDER) {
      const mine = res.accounts.filter(a => a.provider === p);
      lines[p].replaceChildren(...(mine.length ? mine.map(a => el("p", {}, mine.length > 1 ? el("b", {}, a.machines.join(", ") + ": ") : null, uWasteState(a, res.rules[p], res)))
        : [el("p", {}, res.rules[p].enabled ? "No task runs on this subscription yet." : "Off.")]));
    }
  };
  const syncKeep = p => {
    const c = controls[p];
    if (!c) return;
    const k = c.keep.value === "" ? "0" : c.keep.value;
    for (const input of c.days) {
      input.placeholder = k;
      input.min = k;
    }
  };
  const loadQueueModels = async p => {
    const c = controls[p];
    const mids = res?.machine_ids?.[p] || [];
    if (!c || !mids.length) return;
    const ag = p.startsWith("antigravity");
    const matches = m => (p === "antigravity_3p" ? /^(claude|gpt)/i : /^gemini/i).test(m.trim().split("/").pop());
    const apply = (models, note) => c.picker.set(ag ? models.filter(matches) : models, note);
    for (const mid of mids) {
      if (modelCache[mid]?.complete) return apply(modelCache[mid].models, "");
    }
    c.picker.set([], "loading the models…");
    let best = null;
    for (const mid of mids) {
      try {
        const r = await api("GET", `/api/machines/${mid}/models`);
        if (r.complete) {
          modelCache[mid] = { models: r.models || [], complete: true };
          return apply(r.models || [], "");
        }
        if (r.models?.length && !best) best = r.models;
      } catch { /* try next machine; do not cache failures */ }
    }
    apply(best || [], best ? "model list incomplete (machine offline?): type a name" : "could not load models: type a name");
  };
  const syncForm = () => {
    if (!dirty.has("timezone")) tzInp.value = res.rules.timezone || "";
    for (const p of U_WASTE_ORDER) {
      const c = controls[p], r = res.rules[p];
      if (!c) continue;
      if (!dirty.has(c.enabled.name)) c.enabled.checked = !!r.enabled;
      if (!dirty.has(c.keep.name)) c.keep.value = String(r.keep);
      if (!dirty.has(c.day.name)) c.day.value = String(r.day);
      if (!dirty.has(c.time.name)) c.time.value = r.time;
      if (!dirty.has(c.every_minutes.name)) c.every_minutes.value = String(r.every_minutes);
      if (!dirty.has(c.count.name)) c.count.value = String(r.count);
      if (!dirty.has(c.concurrent.name)) c.concurrent.value = String(r.concurrent);
      if (!dirty.has(c.model.name)) c.model.value = r.model || "";
      if (!dirty.has(c.panic.name)) c.panic.checked = !!r.panic;
      if (!dirty.has(c.panic_max.name)) c.panic_max.value = String(r.panic_max ?? 5);
      if (!dirty.has(c.session_keep.name)) c.session_keep.value = String(r.session_keep ?? 10);
      if (!dirty.has(c.session_burn.name)) c.session_burn.checked = !!r.session_burn;
      if (!dirty.has(c.session_burn_start.name)) c.session_burn_start.value = r.session_burn_start || "23:00";
      if (!dirty.has(c.session_burn_end.name)) c.session_burn_end.value = r.session_burn_end || "07:00";
      c.days.forEach((input, i) => {
        if (!dirty.has(input.name)) {
          const v = r.day_keep?.[String(i)] ?? r.day_keep?.[i];
          input.value = v === undefined || v === null ? "" : String(v);
        }
      });
      syncKeep(p);
    }
  };
  function card(p) {
    const r = res.rules[p], ag = p.startsWith("antigravity");
    const one = (k, input) => {
      input.name = p + "_" + k;
      input.addEventListener(input.type === "checkbox" || input.tagName === "SELECT" ? "change" : "input", () => dirty.add(input.name));
      return input;
    };
    lines[p] = el("div", { class: "u-state", role: "status" });
    const enabledChk = chk(p + "_enabled", r.enabled, "On");
    const enabledInp = enabledChk.querySelector("input");
    enabledInp.addEventListener("change", () => dirty.add(enabledInp.name));
    const keepInp = one("keep", num("", r.keep, { min: 0, max: 95, step: 1, required: true }));
    const daySel = one("day", sel("", r.day, U_DAYS.map((d, i) => [i, d])));
    const timeInp = one("time", el("input", { type: "time", value: r.time, required: true }));
    const everyInp = one("every_minutes", num("", r.every_minutes, { min: 15, max: 1440, step: 1, required: true }));
    const countInp = one("count", num("", r.count, { min: 1, max: 5, step: 1, required: true }));
    const concInp = one("concurrent", num("", r.concurrent, { min: 1, max: 10, step: 1, required: true }));
    const picker = modelPicker(p + "_model", r.model || "", true);
    picker.input.placeholder = p === "antigravity" ? "Gemini model (optional)" : p === "antigravity_3p" ? "Claude/GPT model (optional)" : "Machine default";
    picker.input.addEventListener("input", () => dirty.add(picker.input.name));
    picker.input.addEventListener("change", () => dirty.add(picker.input.name));
    picker.input.addEventListener("focus", () => loadQueueModels(p));
    const panicChk = chk(p + "_panic", !!r.panic, "Panic mode");
    const panicInp = panicChk.querySelector("input");
    panicInp.addEventListener("change", () => dirty.add(panicInp.name));
    const panicMaxInp = one("panic_max", num("", r.panic_max ?? 5, { min: 1, max: 10, step: 1, required: true }));
    const sessKeepInp = one("session_keep", num("", r.session_keep ?? 10, { min: 0, max: 95, step: 1, required: true }));
    const sessBurnChk = chk(p + "_session_burn", !!r.session_burn, "Burn full session during sleep");
    const sessBurnInp = sessBurnChk.querySelector("input");
    sessBurnInp.addEventListener("change", () => dirty.add(sessBurnInp.name));
    const burnStartInp = one("session_burn_start", el("input", { type: "time", value: r.session_burn_start || "23:00", required: true }));
    const burnEndInp = one("session_burn_end", el("input", { type: "time", value: r.session_burn_end || "07:00", required: true }));
    const dayInps = U_DAYS_SHORT.map((label, i) => {
      const val = r.day_keep?.[String(i)] ?? r.day_keep?.[i] ?? "";
      const input = one("day_keep_" + i, num("", val, { min: r.keep, max: 100, step: 1, placeholder: String(r.keep), inputmode: "numeric", "aria-label": `${U_DAYS[i]} keep at least (%)` }));
      return input;
    });
    controls[p] = { enabled: enabledInp, keep: keepInp, day: daySel, time: timeInp, every_minutes: everyInp, count: countInp, concurrent: concInp, model: picker.input, picker, panic: panicInp, panic_max: panicMaxInp, session_keep: sessKeepInp, session_burn: sessBurnInp, session_burn_start: burnStartInp, session_burn_end: burnEndInp, days: dayInps };
    keepInp.addEventListener("input", () => syncKeep(p));
    return el("section", { class: "u-rule" },
      el("div", { class: "u-between" }, el("h2", { class: "u-who" }, uMark(p === "antigravity_3p" ? "antigravity" : p), p === "antigravity_3p" ? "Antigravity 3P" : p === "claude" ? "Claude" : U_PROVIDERS[p].label), enabledChk),
      lines[p], board.queues[p],
      el("details", { class: "u-settings" }, el("summary", {}, "Schedule & quota"),
        el("div", { class: "u-fields" },
          field("Weekly end goal (%)", keepInp),
          field("Start on", daySel),
          field("At", timeInp),
          field("Every (minutes)", everyInp),
          field("Tasks each time", countInp),
          field("Most at the same time", concInp)),
        el("div", { class: "u-model-row" },
          field("Default model", picker.el, ag ? "Prefilled for new tasks in this queue (Antigravity tasks require an explicit model)." : "Used by tasks in this queue without their own model.")),
        el("div", { class: "u-session-row" },
          el("div", { class: "u-fields" },
            field("Keep session at least (%)", sessKeepInp),
            el("div", { class: "u-panic-toggle" }, sessBurnChk),
            field("Sleep from", burnStartInp),
            field("Until", burnEndInp)),
          el("p", { class: "hint" }, "Stops starting tasks when the 5-hour session window is at or below this reserve. During the sleep window (schedule time zone), tasks may burn through the entire session down to 0%.")),
        el("div", { class: "u-panic-row" },
          el("div", { class: "u-fields" },
            el("div", { class: "u-panic-toggle" }, panicChk),
            field("Max parallel (panic)", panicMaxInp)),
          el("p", { class: "hint" }, "When behind today's reserve or the weekly reset, predicts sessions needed from average run usage, scales persistent new-session tasks in parallel up to the cap, and raises effort to medium or high (never above high).")),
        el("div", { class: "u-day-keep" },
          el("span", { class: "u-day-label" }, "Daily keep at least (%)"),
          el("div", { class: "u-days" }, dayInps.map((input, i) => el("label", { class: "f u-day-cell" }, el("span", {}, U_DAYS_SHORT[i]), input))),
          el("p", { class: "hint" }, "Optional minimum left per weekday (at least the weekly end goal above). Blank uses the end goal; 100 prevents new automatic starts that day. Days with a daily limit stay active even across a reset."))));
  }
  async function save() {
    for (const input of [tzInp, ...rules.querySelectorAll("input, select")]) {
      if (!input.checkValidity()) {
        const det = input.closest("details");
        if (det) det.open = true;
        input.focus();
        input.reportValidity();
        return;
      }
    }
    const d = formData(rules), out = { timezone: tzInp.value.trim() || res.rules.timezone };
    for (const p of U_WASTE_ORDER) {
      const day_keep = {};
      for (let i = 0; i < 7; i++) {
        const v = d[p + "_day_keep_" + i];
        if (v !== null && v !== undefined && v !== "") day_keep[String(i)] = v;
      }
      out[p] = { enabled: d[p + "_enabled"], keep: d[p + "_keep"], day_keep, day: Number(d[p + "_day"]), time: d[p + "_time"], every_minutes: d[p + "_every_minutes"], count: d[p + "_count"], concurrent: d[p + "_concurrent"], model: (d[p + "_model"] || "").trim(), panic: !!d[p + "_panic"], panic_max: d[p + "_panic_max"], session_keep: d[p + "_session_keep"], session_burn: !!d[p + "_session_burn"], session_burn_start: d[p + "_session_burn_start"], session_burn_end: d[p + "_session_burn_end"] };
    }
    const gen = ++seq;
    await act(async () => {
      const saved = await api("PUT", "/api/usage/no-waste", out);
      if (gen === seq) {
        res = saved;
        dirty.clear();
        syncForm();
        draw();
      }
    }, "Saved");
  }
  async function load() {
    const gen = ++seq;
    const [r] = await Promise.all([api("GET", "/api/usage/no-waste"), board.idle() ? board.load() : null]);
    if (gen !== seq) return;
    const first = !res;
    res = r;
    if (first) rules.replaceChildren(...U_WASTE_ORDER.map(card));
    syncForm();
    draw();
  }
  const box = el("div", { class: "u-waste" },
    el("div", { class: "u-between u-waste-bar" },
      el("p", { class: "u-sub" }, "The first eligible task runs next. Persistent tasks rejoin at the end. Arrows save the order immediately."),
      el("div", { class: "u-waste-actions" },
        el("label", { class: "u-tz" }, el("span", {}, "Time zone"), tzInp),
        el("button", { class: "primary", onclick: save }, "Save settings"))),
    rules, board.list);
  return { box, load, ready: () => !!res };
}

// ---------------------------------------------------------------------------------------------- the page
function uPrefs() {
  const d = { metric: "cost", days: 30, hidden: [] };
  try {
    const p = JSON.parse(localStorage.getItem("tr-usage") || "{}");
    if (U_METRICS.some(m => m[0] === p.metric)) d.metric = p.metric;
    if (U_WINDOWS.some(w => w[0] === p.days)) d.days = p.days;
    if (Array.isArray(p.hidden)) d.hidden = U_ORDER.filter(x => p.hidden.includes(x));
  } catch { /* storage is off: defaults */ }
  return d;
}

async function usagePage(main) {
  const st = { ...uPrefs(), sources: null, breakdown: "model", timeSort: "date", data: null, limits: null, busy: false, stale: false, error: "" };
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const head = el("header", { class: "u-head" }), body = el("div", { class: "u-body" });
  const keep = b => !st.hidden.includes(b.provider) && (st.sources === null || st.sources.has(b.source));
  let ask = 0, waste = null;

  async function load() {
    const n = ++ask, data = await api("GET", `/api/usage?days=${st.days}&tz=${encodeURIComponent(tz)}`);
    if (n === ask) { st.data = data; st.stale = false; }
  }
  const show = () => { if (main.isConnected) { drawHead(); drawBody(); } };
  async function refresh(automatic) {
    if (st.busy) return;
    const metric = st.metric;
    st.busy = true; st.error = ""; show();
    try {
      if (st.metric === "waste") await (waste ||= uWaste()).load();
      else if (st.metric === "limits") st.limits = await api("POST", "/api/usage/limits", { automatic });
      else { await api("POST", "/api/usage/refresh", { automatic }); await load(); }
    } catch (e) { st.error = e.message; }
    st.busy = false; show();
    if (st.metric !== metric && main.isConnected) return refresh(true);     // the tab was switched meanwhile
  }
  function set(patch) {
    const before = st.days, metric = st.metric;
    Object.assign(st, patch);
    try { localStorage.setItem("tr-usage", JSON.stringify({ metric: st.metric, days: st.days, hidden: st.hidden })); } catch { /* not kept */ }
    if (st.metric !== metric && (st.metric === "limits" || st.metric === "waste")) return refresh(true);
    if (st.days !== before) { st.stale = true; load().catch(e => { st.error = e.message; }).then(show); }
    show();
  }

  // a menu of checkboxes that stays open while you choose
  function filter(name, label, options, chosen, onChange, extra) {
    const btn = el("button", { type: "button", class: "u-filter", "aria-expanded": "false", "aria-haspopup": "true", "aria-label": `${name}: ${label}`, "data-menu": name },
      el("span", {}, label), uIcon("down"));
    const open = () => {
      const all = chosen.length === options.length;
      const item = (on, text, click) => el("button", { type: "button", role: "menuitemcheckbox", "aria-checked": String(on), onclick: click },
        el("span", { class: "u-check" }, on ? uIcon("check") : null), text);
      const box = el("div", { role: "menu", "aria-label": name }, item(all, `All ${name}`, () => again(all ? [] : options.map(o => o[0]))), el("hr"),
        options.map(([id, text]) => item(chosen.includes(id), text, () => again(options.map(o => o[0]).filter(x => x === id ? !chosen.includes(id) : chosen.includes(x))))),
        extra ? extra() : null);
      uPopOpen(btn, box, { cls: "menu", side: "bottom" });
      box.querySelector("button").focus({ preventScroll: true });
      box.addEventListener("keydown", e => {
        const list = [...box.querySelectorAll("button")], i = list.indexOf(document.activeElement);
        if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); list[(i + (e.key === "ArrowDown" ? 1 : -1) + list.length) % list.length].focus(); }
      });
    };
    const again = next => { onChange(next); head.querySelector(`[data-menu="${name}"]`)?.click(); };
    btn.addEventListener("click", () => uPop.anchor === btn ? uPopClose() : open());
    return btn;
  }
  function drawHead() {
    const d = st.data, noWaste = st.metric === "waste", limits = noWaste || st.metric === "limits", w = d?.window, menu = uPop.anchor?.dataset.menu;
    const focus = head.contains(document.activeElement) ? document.activeElement.textContent : null;
    const sources = d?.sources || [], ids = sources.map(s => s.id), picked = st.sources === null ? ids : ids.filter(i => st.sources.has(i));
    const status = s => s.scanning ? "Scanning…" : s.error ? "Unavailable" : "Ready";
    const failed = !limits && sources.some(s => s.error && picked.includes(s.id));
    const names = st.sources === null ? "All machines" : picked.length === 1 ? sources.find(s => s.id === picked[0]).label : uPlural(picked.length, "machine");
    const seen = U_ORDER.filter(p => !st.hidden.includes(p));
    const machines = filter("machines", names, sources.map(s => [s.id, el("span", { class: "u-between grow" }, el("span", {}, s.label),
      limits ? null : el("span", { class: "u-sub" + (s.error ? " err" : "") }, status(s)))]), picked,
      next => { st.sources = next.length === ids.length ? null : new Set(next); show(); },
      () => [limits ? null : sources.filter(s => s.error && picked.includes(s.id)).map(s => el("p", { class: "u-sub" }, `${s.label}: ${s.error}`)), el("hr"),
        el("button", { type: "button", onclick: () => prices() }, uIcon("sliders"), "Model prices"),
        el("button", { type: "button", onclick: turnOff }, uIcon("x"), "Turn off usage tracking")]);
    if (failed) machines.lastChild.replaceWith(uIcon("alert", "warn"));
    const label = !w || limits ? "" : w.resolution === "hour" ? `${uDate(w.since, w.timezone)}, ${uHour(w.since, w.timezone)} to ${uDate(w.until, w.timezone)}, ${uHour(w.until, w.timezone)}`
      : `${uDay(w.periods[0])} to ${uDay(w.periods[w.periods.length - 1])}`;
    const pick = (aria, options, value, fn) => {
      const s = el("select", { class: "u-select", "aria-label": aria, onchange: e => fn(e.target.value) }, options.map(([v, t]) => el("option", { value: v }, t)));
      s.value = value;
      return s;
    };
    const days = v => set({ days: Number(v) }), metric = v => set({ metric: v });
    const provLabel = seen.length === U_ORDER.length ? "All providers" : seen.length === 1 ? U_PROVIDERS[seen[0]].label
      : seen.length ? uPlural(seen.length, "provider") : "No providers";
    const gemOnly = !!d?.antigravity_gemini_only;
    if (menu) uPopClose();
    head.replaceChildren(...[
      el("div", { class: "u-crumbs" }, el("h1", {}, "Usage"), noWaste ? null : [el("span", { class: "u-sep", "aria-hidden": "true" }, "/"), machines, el("span", { class: "u-sep", "aria-hidden": "true" }, "/"),
        filter("providers", provLabel,
          U_ORDER.map(p => [p, el("span", { class: "u-who" }, uMark(p), U_PROVIDERS[p].label)]), seen, next => set({ hidden: U_ORDER.filter(p => !next.includes(p)) }),
          () => [el("hr"), el("button", { type: "button", role: "menuitemcheckbox", "aria-checked": String(gemOnly), onclick: () => toggleGeminiOnly() },
            el("span", { class: "u-check" }, gemOnly ? uIcon("check") : null), "Antigravity: Gemini only")])]),
      label ? el("span", { class: "u-range" }, label) : null,
      el("div", { class: "u-controls" },
        limits ? null : [uToggle("Usage period", U_WINDOWS, st.days, days), pick("Usage period", U_WINDOWS, st.days, days)],
        uToggle("Usage metric", U_METRICS.map(([v, t, k]) => [v, t, `${t} (${k.toUpperCase()})`]), st.metric, metric), pick("Usage metric", U_METRICS, st.metric, metric),
        el("button", { type: "button", class: "u-icon" + (st.busy || d?.scanning ? " spin" : ""), "aria-label": noWaste ? "Refresh tasks" : limits ? "Refresh limits" : "Refresh usage",
          title: "Refresh", disabled: st.busy, onclick: () => refresh(false) }, uIcon("refresh")))].filter(Boolean));
    if (menu) head.querySelector(`[data-menu="${menu}"]`)?.click();
    else if (focus !== null) [...head.querySelectorAll("button")].find(b => b.textContent === focus)?.focus({ preventScroll: true });
  }
  const prices = model => uPriceDialog(st.data, model, () => load().then(show));
  async function toggleGeminiOnly() {
    const next = !st.data?.antigravity_gemini_only;
    await act(async () => {
      await api("PUT", "/api/usage/options", { antigravity_gemini_only: next });
      await load();
      if (st.metric === "limits") st.limits = await api("POST", "/api/usage/limits", { automatic: true });
    });
    show();
    head.querySelector('[data-menu="providers"]')?.click();
  }
  async function turnOff() {
    if (!confirm("Turn off usage tracking? The history collected so far is kept.")) return;
    await act(() => api("PUT", "/api/usage/enabled", { enabled: false }), "Usage tracking is off");
    uPopClose(); await load(); start();
  }

  function drawBody() {
    const anchor = uPop.anchor;
    if (anchor && body.contains(anchor)) uPopClose();
    const note = st.error ? el("div", { class: "u-note", role: "status" }, uIcon("alert"), el("p", {}, st.error)) : null;
    if (st.metric === "waste") {
      body.classList.remove("busy");
      if (waste?.ready() && !note && body.firstChild === waste.box) return;      // keep what is being typed
      body.replaceChildren(...[note, waste?.ready() ? waste.box : note ? null : uLoading("Loading the tasks…")].filter(Boolean));
      return;
    }
    if (st.metric === "limits") {
      body.replaceChildren(...[note, st.limits ? uLimits(st.limits, st, Date.now()) : note ? null : uLoading("Asking Claude Code, Codex and Antigravity for their limits…")].filter(Boolean));
      body.classList.toggle("busy", st.busy && !!st.limits);
      return;
    }
    if (!st.data) { body.replaceChildren(note || uLoading("Loading usage…")); return; }
    body.classList.toggle("busy", st.stale);
    body.replaceChildren(...[note, overview()].filter(Boolean));
  }
  const uLoading = text => el("div", { class: "u-loading", role: "status" }, el("div"), el("div"), el("div"), el("p", { class: "u-sub" }, text));

  function overview() {
    const d = st.data, m = uMerge(d, keep), cost = st.metric === "cost", field = cost ? "cost" : "total", hourly = d.window.resolution === "hour";
    const fmt = cost ? uUsd : uTokens, first = d.scanning && !d.buckets.length;
    if (first) return uLoading("Reading the session files on your machines. The first time takes a moment…");
    const providers = U_ORDER.filter(p => m.providers[p] && (m.providers[p].total || m.providers[p].cost));
    const ranked = [...providers].sort((a, b) => m.providers[b][field] - m.providers[a][field]);
    const models = [...m.models.values()].sort((a, b) => b[field] - a[field] || b.total - a.total), peak = Math.max(0, ...models.map(x => x[field]));
    const share = (v, all) => all ? v / all : 0;
    const section = (title, ...kids) => el("section", {}, el("h2", {}, title), kids);
    return el("div", { class: "u-overview", "aria-busy": String(st.stale) },
      d.prices_error && !d.prices_at ? el("p", { class: "u-sub" }, d.prices_error + " Costs are missing until the price list can be fetched.") : null,
      el("section", { class: "u-top" },
        el("div", { class: "u-summary" },
          el("div", {}, el("p", { class: "u-big" }, fmt(m[field])), el("p", { class: "u-sub u-line-info" }, uPlural(m.sessions, "session") + (cost ? " · API estimate" : ""),
            cost && m.unpriced ? uHover(el("button", { type: "button", class: "u-info", "aria-label": "Unpriced usage details" }, uIcon("info")),
              () => `API estimate excludes ${uPercent(m.unpriced / m.records)} unpriced records.`, { cls: "tip" }) : null)),
          ranked.map(p => { const x = m.providers[p]; return el("div", { class: "u-provider" },
            el("div", { class: "u-between" }, el("span", { class: "u-who" }, css(el("i", { "aria-hidden": "true" }), { backgroundColor: uColor(p) }), uMark(p), U_PROVIDERS[p].label,
              el("small", {}, uPlural(x.sessions, "session"))), el("span", { class: "u-num strong" }, fmt(x[field]))),
            el("p", { class: "u-sub" }, cost ? `${uPercent(share(x.cost, m.cost))} of cost · ${uTokens(x.total)} tokens` : `${uPercent(share(x.total, m.total))} of tokens · ${uUsd(x.cost)}`)); })),
        el("div", { class: "u-chartbox" }, el("h2", {}, `${hourly ? "Hourly" : "Daily"} ${cost ? "cost" : "processed tokens"}`), uChart(d.window, m, providers, st.metric))),
      section("Totals", el("dl", { class: "u-totals" }, [["Processed tokens", uTokens(m.total)], ["Cached input", uTokens(m.tokens[1])], ["Uncached input", uTokens(m.tokens[0])],
        ["Output", uTokens(m.tokens[3])], ["Cache savings", uUsd(m.savings)]].map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, v))))),
      m.total ? el("section", { class: "u-shares" }, cost ? [uShareBar("Cost by type", uCostSegments(m), uUsd),
        m.fast + m.ultrafast > 0 ? uShareBar("Cost by speed", uSpeedSegments(m), uUsd, uPremium(m)) : null] : uShareBar("Tokens by type", uTokenSegments(m.tokens), uTokens)) : null,
      el("section", {}, el("div", { class: "u-between" }, el("h2", {}, "Breakdown"),
        uToggle("Usage breakdown", [["model", "Model"], ["time", hourly ? "Hour" : "Day"]], st.breakdown, v => { st.breakdown = v; drawBody(); })),
        st.breakdown === "model" ? modelTable(models, peak, field, m) : timeTable(d.window, m, providers)));
  }
  const none = n => el("tr", {}, el("td", { colspan: n, class: "u-none" }, "No activity in this window."));
  function modelTable(models, peak, field, m) {
    return el("table", { class: "u-table" }, el("thead", {}, el("tr", {}, el("th", {}, "#"), el("th", { class: "wide" }, "Model"), el("th", {}, "Cost"),
      el("th", { class: "hide-sm" }, "Share"), el("th", {}, "Tokens"))),
      el("tbody", {}, models.length ? models.map((x, i) => { const unknown = uCostUnknown(x); return el("tr", {}, el("td", {}, String(i + 1)),
        el("td", { class: "wide" }, el("button", { type: "button", class: "u-row", onclick: () => uModelDialog(x.key, st.data, keep, st.metric, prices) }, uMark(x.provider), x.model),
          x[field] > 0 ? el("div", { class: "u-mini", "aria-hidden": "true" }, css(el("div"), { width: `max(8px, ${x[field] / peak * 100}%)`, backgroundColor: uColor(x.provider) })) : null),
        el("td", { class: unknown ? "" : "u-num" }, unknown ? "Unpriced" : uUsd(x.cost)),
        el("td", { class: "hide-sm" }, field === "total" ? uPercent(m.total ? x.total / m.total : 0) : unknown ? "" : uPercent(m.cost ? x.cost / m.cost : 0)),
        el("td", {}, uTokens(x.total))); }) : none(5)));
  }
  function timeTable(win, m, providers) {
    const columns = [
      ["date", win.resolution === "hour" ? "Hour" : "Day"],
      ...providers.map(p => [p, U_PROVIDERS[p].label, x => x.by[p]?.cost || 0]),
      ["cost", "Total", x => x.cost], ["total", "Tokens", x => x.total],
    ];
    if (!columns.some(([key]) => key === st.timeSort)) st.timeSort = "date";
    const tbody = el("tbody");
    const headers = columns.map(([key, label]) => el("th", { class: key === "date" ? "wide" : null, scope: "col" },
      el("button", { type: "button", class: "u-sort", onclick: () => {
        st.timeSort = st.timeSort === key ? "date" : key;
        renderRows();
      } }, label)));
    function renderRows() {
      const rows = win.periods.filter(p => m.periods.has(p)).reverse();
      columns.forEach(([key, label, value], i) => {
        const active = key === st.timeSort;
        const header = headers[i];
        header.setAttribute("aria-sort", active ? "descending" : "none");
        header.firstChild.title = key === "date" || active ? "Newest first" : "Sort " + label + " from highest to lowest";
        if (active && value) rows.sort((a, b) => value(m.periods.get(b)) - value(m.periods.get(a)));
      });
      tbody.replaceChildren(...(rows.length ? rows.map(p => {
        const x = m.periods.get(p);
        return el("tr", {}, el("td", { class: "wide u-num" }, win.resolution === "hour" ? uHour(p, win.timezone) : uDay(p)),
          providers.map(k => el("td", {}, uUsd(x.by[k]?.cost || 0))), el("td", { class: "u-num" }, uUsd(x.cost)), el("td", {}, uTokens(x.total)));
      }) : [none(columns.length)]));
    }
    renderRows();
    return el("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Usage breakdown by time" },
      el("table", { class: "u-table time" }, el("thead", {}, el("tr", {}, headers)), tbody));
  }

  function start() {
    uPopClose();
    if (!st.data.enabled) {
      main.replaceChildren(el("h1", {}, "Usage"), el("div", { class: "card" }, el("h2", {}, "Track Claude Code, Codex and Antigravity"),
        el("p", {}, "See what you use and what it would cost at API prices, plus what is left of your subscription limits."),
        el("p", { class: "hint" }, "telerouter reads the session files of these tools over the SSH connections it already has and keeps only token counts, model names, session ids and times. Prompts and replies stay on the machine. Model prices come from a public list on GitHub."),
        st.data.machines.length ? [el("p", { class: "hint" }, "Machines: " + st.data.machines.join(", ")),
          el("button", { class: "primary", onclick: async () => {
            await act(() => api("PUT", "/api/usage/enabled", { enabled: true }));
            await load(); start();
          } }, "Turn on usage tracking")] : el("p", {}, "Add a machine in ", el("a", { href: "#/agents" }, "Agents & machines"), " first.")));
      return;
    }
    main.replaceChildren(el("div", { class: "card usage usage-ui" }, head, body));
    refresh(true);
  }
  await load();
  if (!main.isConnected) return;
  start();
  const keys = e => {
    if (!main.isConnected) return document.removeEventListener("keydown", keys);
    if (!st.data?.enabled || e.repeat || e.altKey || e.metaKey || e.ctrlKey || e.shiftKey || e.target.closest?.("input, textarea, select, .modal, .u-pop")) return;
    if (document.querySelector(".modal-bg")) return;
    const m = U_METRICS.find(x => x[2] === e.key.toLowerCase());
    if (m) { e.preventDefault(); if (m[0] !== st.metric) set({ metric: m[0] }); }
  };
  document.addEventListener("keydown", keys);
  poll(main, async () => { if (st.data?.enabled && st.metric === "waste" && waste?.ready() && !st.busy) await waste.load(); }, 10000);
  poll(main, async () => { if (st.data?.enabled && st.data.scanning && !st.busy) { await load(); show(); } }, 2000);
}
