"use strict";
// telerouter web UI: vanilla JS, no build step. DOM is built with el() (textContent only) - never innerHTML.

const S = { csrf: "", user: "", version: "", timer: null, page: "", sso: null };
// inside the telerouter Android app (its WebView adds this to the user agent): links to the phone's own screens
const APP = /telerouter-android\//.test(navigator.userAgent);

// ---------------------------------------------------------------------------------------------- helpers
function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "value") e.value = v;
    else if (k === "checked") e.checked = !!v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat(5)) {
    if (k === null || k === undefined || k === false) continue;
    e.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return e;
}
const $ = (sel, root) => (root || document).querySelector(sel);

async function api(method, path, body) {
  const opt = { method, headers: {}, credentials: "same-origin" };
  if (method !== "GET") opt.headers["X-CSRF-Token"] = S.csrf;
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  if (r.status === 401 && !path.startsWith("/api/login") && path !== "/api/setup" && !path.startsWith("/api/account")) {
    await boot(); throw new Error("Please log in again");
  }
  const ct = r.headers.get("content-type") || "";
  const data = ct.includes("json") ? await r.json() : await r.blob();
  if (!r.ok) throw new Error((data && data.detail) || r.statusText);
  return data;
}

function toast(msg, bad) {
  let box = $("#toast");
  if (!box) { box = el("div", { id: "toast" }); document.body.append(box); }
  const t = el("div", { class: bad ? "bad" : "" }, msg);
  box.append(t);
  setTimeout(() => t.remove(), bad ? 7000 : 3500);
}
async function act(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg); return r; }
  catch (e) { toast(e.message, true); throw e; }
}
function ago(ts) {
  if (!ts) return "never";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return `${Math.round(s)} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleString();
}
function when(ts) { return ts ? new Date(ts * 1000).toLocaleString() : ""; }
function stateDot(st) {
  const good = ["ready", "registered", "idle", "active", "connected", "speaking", "listening", "thinking", "call"];
  const warn = ["connecting", "starting", "registering", "ringing", "dialing"];
  return el("span", { class: "dot " + (good.includes(st) ? "ok" : warn.includes(st) ? "warn" : "bad") });
}
function field(label, input, hint) {
  return el("label", { class: "f" }, el("span", {}, label), input, hint ? el("div", { class: "hint" }, hint) : null);
}
function inp(name, value, attrs) { return el("input", { type: "text", name, value: value ?? "", ...(attrs || {}) }); }
function num(name, value, attrs) { return el("input", { type: "number", name, value: value ?? "", ...(attrs || {}) }); }
function pwd(name, placeholder) { return el("input", { type: "password", name, autocomplete: "new-password", placeholder: placeholder || "" }); }
function chk(name, checked, label) { return el("label", { class: "chk" }, el("input", { type: "checkbox", name, checked }), label); }
function sel(name, value, options) {
  return el("select", { name }, options.map(o => {
    const [v, t] = Array.isArray(o) ? o : [o, o];
    const opt = el("option", { value: v }, t);
    if (String(v) === String(value)) opt.selected = true;
    return opt;
  }));
}
function formData(root) {
  const out = {};
  root.querySelectorAll("input[name], select[name], textarea[name]").forEach(i => {
    if (i.type === "checkbox") out[i.name] = i.checked;
    else if (i.type === "number") out[i.name] = i.value === "" ? null : Number(i.value);
    else out[i.name] = i.value;
  });
  return out;
}
function copyBox(text) {
  const pre = el("pre", {}, text);
  const b = el("button", { class: "small", onclick: async () => {
    try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("Select and copy the text", true); }
  } }, "Copy");
  return el("div", { class: "copy" }, pre, b);
}
function modal(title, body, actions) {
  const bg = el("div", { class: "modal-bg" });
  const close = () => bg.remove();
  bg.append(el("div", { class: "modal" }, el("h2", {}, title), body,
    el("div", { class: "row end" }, ...(actions ? actions(close) : []), el("button", { onclick: close }, "Close"))));
  bg.addEventListener("click", e => { if (e.target === bg) close(); });
  document.body.append(bg);
  return close;
}

// ---------------------------------------------------------------------------------------------- boot / auth
async function boot() {
  clearInterval(S.timer);
  let s;
  try { s = await (await fetch("/api/session", { credentials: "same-origin" })).json(); }
  catch { $("#app").replaceChildren(el("div", { class: "boot" }, "Cannot reach telerouter.")); return; }
  S.csrf = s.csrf; S.user = s.username; S.version = s.version; S.sso = s.sso;
  if (s.setup_needed) return setupPage();
  if (s.totp_needed) return totpPage();
  if (!s.logged_in) return loginPage();
  if (location.search) history.replaceState(null, "", "/" + location.hash);     // drop ?sso=failed
  shell();
}

function authCard(title, form, note) {
  $("#app").replaceChildren(el("div", { class: "auth" }, el("div", { class: "card" },
    el("h1", {}, el("img", { src: "/static/icon.svg", alt: "" }), title), note ? el("p", { class: "hint" }, note) : null, form)));
}

function setupPage() {
  const err = el("div", { class: "err" });
  const f = el("form", {},
    field("Setup code", inp("setup_code", "", { autocomplete: "off", placeholder: "XXXX-XXXX" }),
      "Printed in the server log on first start: docker logs telerouter 2>&1 | grep 'setup code'"),
    field("Admin user name", inp("username", "admin", { autocomplete: "username" })),
    field("Password (12+ characters)", pwd("password")),
    field("Repeat password", pwd("password2")), err,
    el("button", { class: "primary", type: "submit" }, "Create admin account"));
  f.addEventListener("submit", async e => {
    e.preventDefault(); err.textContent = "";
    const d = formData(f);
    if (d.password !== d.password2) { err.textContent = "The passwords differ."; return; }
    try { await api("POST", "/api/setup", { setup_code: d.setup_code, username: d.username, password: d.password }); boot(); }
    catch (x) { err.textContent = x.message; }
  });
  authCard("Welcome to telerouter", f, "Create the admin account. There is no default password.");
}

// after "Log out" the login page doesn't send you straight back to the single sign-on provider
function noAuto(on) {
  try { if (on === undefined) return sessionStorage.getItem("tr-no-auto") === "1"; on ? sessionStorage.setItem("tr-no-auto", "1") : sessionStorage.removeItem("tr-no-auto"); }
  catch { return false; }
}

function loginPage() {
  const sso = S.sso;
  const failed = new URLSearchParams(location.search).get("sso") === "failed";
  if (sso && sso.auto && !failed && !noAuto()) { location.href = "/api/oidc/start"; return; }
  const err = el("div", { class: "err" }, failed ? "Single sign-on failed. The server log says why." : "");
  const f = el("form", {},
    field("User name", inp("username", "", { autocomplete: "username" })),
    field("Password", el("input", { type: "password", name: "password", autocomplete: "current-password" })), err,
    el("button", { class: sso ? "" : "primary", type: "submit" }, "Log in"));
  f.addEventListener("submit", async e => {
    e.preventDefault(); err.textContent = "";
    try { await api("POST", "/api/login", formData(f)); boot(); } catch (x) { err.textContent = x.message; }
  });
  const top = sso ? el("div", { class: "sso" },
    el("a", { class: "button primary wide", href: "/api/oidc/start", onclick: () => noAuto(false) }, `Sign in with ${sso.label}`),
    el("div", { class: "or" }, "or with the admin password")) : null;
  authCard("telerouter", el("div", {}, top, f));
}

function totpPage() {
  const err = el("div", { class: "err" });
  const f = el("form", {}, field("Code from your authenticator app", inp("code", "", { autocomplete: "one-time-code", inputmode: "numeric" })),
    err, el("button", { class: "primary", type: "submit" }, "Verify"));
  f.addEventListener("submit", async e => {
    e.preventDefault(); err.textContent = "";
    try { await api("POST", "/api/login/totp", formData(f)); boot(); } catch (x) { err.textContent = x.message; }
  });
  authCard("Two-factor check", f);
}

function ssoForm(d) {
  const o = d.sso;
  const list = v => v.split(",").map(x => x.trim()).filter(Boolean);
  const f = el("form", {},
    el("p", { class: "hint" }, "Lets the people you list here log in as the admin through your identity provider, e.g. Authentik: create an OAuth2/OpenID provider (confidential client) with the redirect URI below, and an application for it. Its own login (and 2FA, if you set one up there) replaces telerouter's password and 2FA for that sign-in. The password login keeps working."),
    chk("enabled", o.enabled, "Allow single sign-on"),
    el("div", { class: "form2" },
      field("Issuer URL", inp("issuer", o.issuer, { placeholder: "https://auth.example.com/application/o/telerouter/" }), "Authentik: the provider's “OpenID Configuration Issuer”."),
      field("Button name", inp("label", o.label)),
      field("Client ID", inp("client_id", o.client_id, { autocomplete: "off" })),
      field("Client secret", pwd("client_secret", o.client_secret_set ? "stored (leave empty to keep)" : "")),
      field("Allowed users", inp("allowed_users", o.allowed_users.join(", "), { placeholder: "user name or e-mail, comma separated" })),
      field("Allowed groups", inp("allowed_groups", o.allowed_groups.join(", "), { placeholder: "e.g. telerouter admins" })),
      field("Scopes", inp("scopes", o.scopes))),
    chk("auto_redirect", o.auto_redirect, "The login page goes straight to the provider"),
    el("h3", {}, "Redirect URI (add it in the provider, for every address you open telerouter with)"), copyBox(d.redirect_uri),
    el("div", { class: "form2" }, field("Your password (to save)", el("input", { type: "password", name: "password", autocomplete: "current-password", required: true }))),
    el("button", { class: "primary", type: "submit" }, "Save single sign-on"));
  f.addEventListener("submit", async e => {
    e.preventDefault();
    const v = formData(f);
    const body = { password: v.password, sso: { enabled: v.enabled, issuer: v.issuer.trim(), label: v.label, client_id: v.client_id.trim(), client_secret: v.client_secret,
      scopes: v.scopes, allowed_users: list(v.allowed_users), allowed_groups: list(v.allowed_groups), auto_redirect: v.auto_redirect } };
    await act(() => api("PUT", "/api/account/sso", body), "Single sign-on saved");
    route();
  });
  return f;
}

// ---------------------------------------------------------------------------------------------- shell
const NAV_GROUPS = [
  ["Workspace", [["dashboard", "Overview"], ["messages", "Messages"], ["tasks", "Scheduled tasks"], ["usage", "Usage"], ["history", "History"]]],
  ["Voice & devices", [["speakers", "Speakers"], ["screens", "Screens"], ["connections", "Connections"], ["voice", "Voice & calls"]]],
  ["Automation", [["agents", "Agents & machines"], ["tmux", "tmux sessions"], ["memory", "Shared memory"]]],
  ["System", [["integrations", "Integrations"], ["mcp", "MCP access"], ["logs", "Logs"]]],
];
const PAGES = [...NAV_GROUPS.flatMap(([, pages]) => pages), ["account", "Account"]];
const ICONS = {
  dashboard: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  messages: "M21 14a4 4 0 0 1-4 4H9l-6 4V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4zM8 9h8m-8 4h5",
  tasks: "M4 5h16v16H4zM8 3v4m8-4v4M4 10h16m-11 5 2 2 4-4",
  history: "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v5l4 2",
  usage: "M4 20V11m5.3 9V4m5.4 16v-7M20 20V8",
  speakers: "M5 2h14v20H5zM12 11a4 4 0 1 0 .01 0M12 6v1",
  screens: "M2 4h20v13H2zM12 17v4m-5 0h10",
  connections: "M8 8a3 3 0 1 0 .01-6A3 3 0 0 0 8 8m-6 12v-2a6 6 0 0 1 12 0v2m1-17a3 3 0 0 1 0 6m2 4q5 1 5 7",
  voice: "M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0zM5 10a7 7 0 0 0 14 0m-7 7v5m-4 0h8",
  agents: "M4 7h16v13H4zM12 7V3m-1 0h2M8 12v2m8-2v2M2 11v5m20-5v5",
  tmux: "M2 4h20v16H2zM6 9l3 3-3 3m6 0h5",
  memory: "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
  integrations: "M9 3v5m6-5v5M5 8h14v3a7 7 0 0 1-14 0zM12 18v4",
  mcp: "M12 2l9 4v5q0 7-9 11-9-4-9-11V6zM8 12l3 3 5-6",
  logs: "M5 2h10l4 4v16H5zM9 9h6m-6 4h6m-6 4h4",
  arrow: "M5 12h14m-6-6 6 6-6 6",
  gmail: "M2 5h20v14H2zM2 6l10 8L22 6",
  telegram: "M2 11l20-8-5 18-7-6 6-6-9 5z",
  calls: "M4 3h4l2 5-3 3q2 4 6 6l3-3 5 2v4Q5 23 3 4z",
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}
function shell() {
  const nav = el("nav", { class: "side", "aria-label": "Main" },
    el("div", { class: "brand" }, el("img", { src: "/static/icon.svg", alt: "" }), "telerouter"),
    NAV_GROUPS.map(([title, pages]) => el("section", {}, el("h3", {}, title),
      pages.map(([id, t]) => el("a", { href: "#/" + id, "data-p": id, onclick: () => menu(false) }, icon(id), t)))),
    APP ? el("div", { class: "phone" }, el("a", { href: "telerouter-app://talk" }, "Talk to Jarvis"),
      el("a", { href: "telerouter-app://assistant" }, "This phone")) : null,
    el("a", { class: "foot", href: "#/account", "data-p": "account", onclick: () => menu(false) },
      el("b", {}, S.user.slice(0, 1).toUpperCase()), el("span", {}, S.user, el("small", {}, "Account · v" + S.version)), icon("arrow")));
  const scrim = el("div", { class: "scrim", onclick: () => menu(false) });
  // phones: a top bar with the page name and a menu button; the navigation slides in
  const top = el("header", { class: "top" },
    el("button", { class: "menu", "aria-label": "Menu", onclick: () => menu(true) }, el("span"), el("span"), el("span")),
    el("div", { class: "title", id: "page-title" }, "telerouter"),
    APP ? el("a", { class: "button primary talk", href: "telerouter-app://talk" }, "Talk") : null);
  $("#app").replaceChildren(el("div", { class: "layout" }, top, nav, scrim, el("main", { id: "main" })));
  window.onhashchange = route;
  route();
}
function menu(open) { document.querySelector(".layout")?.classList.toggle("menu-open", open); }

function route() {
  clearInterval(S.timer);
  const raw = location.hash.replace(/^#\//, "") || "dashboard";
  const parts = raw.split("?")[0].split("/");
  const id = parts[0] === "contacts" ? "connections" : parts[0] || "dashboard";
  const rest = parts.slice(1).filter(x => x !== "");
  if (S.page !== id) S.section = 0;
  S.page = id;
  menu(false);
  document.querySelectorAll("nav.side a").forEach(a => {
    if (a.classList.toggle("active", a.dataset.p === id)) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  const t = $("#page-title"), p = PAGES.find(x => x[0] === id);
  if (t) t.textContent = p ? p[1] : "telerouter";
  if (S.dirty && S.dirty() && !confirm("Leave without saving your changes?")) { history.back(); return; }
  S.dirty = null;
  const fn = { dashboard, speakers, screens: screensPage, agents, tmux: tmuxPage, messages: main => messagesPage(main), memory: memoryPage, tasks: tasksPage, connections: connectionsPage, integrations, voice, mcp,
    usage: usagePage, history: historyPage, logs, account }[id] || dashboard;
  const main = el("main", { id: "main" });
  $("#main").replaceWith(main);
  document.title = (p?.[1] || "Overview") + " · telerouter";
  window.scrollTo(0, 0);
  main.replaceChildren(el("div", { class: "muted" }, "Loading…"));
  fn(main, rest).catch(e => main.replaceChildren(el("div", { class: "err" }, e.message)));
}
function poll(container, fn, ms) {
  // A slow initial request can finish after the user has navigated away.
  if (container.isConnected) S.timer = setInterval(() => fn().catch(() => {}), ms);
}

// ---------------------------------------------------------------------------------------------- dashboard
async function dashboard(main) {
  const box = el("div");
  main.replaceChildren(el("h1", {}, "Overview"), box);
  const [agentsCfg, spCfg] = await Promise.all([api("GET", "/api/agents"), api("GET", "/api/speakers")]);
  let speech = null;
  let st = await api("GET", "/api/status");
  const checkSpeech = () => api("GET", "/api/speech").then(s => { speech = s; draw(); }).catch(() => { speech = null; });
  checkSpeech();
  let ticks = 0;
  const heading = (name, page, count) => el("h2", {}, icon(page), name, el("small", {}, count),
    el("a", { href: "#/" + page, "aria-label": "Manage " + name }, icon("arrow")));
  function draw() {
    const online = Object.fromEntries(st.speakers.map(c => [c.id, c]));
    const speakers = el("div", { class: "card" }, heading("Speakers", "speakers", spCfg.speakers.length),
      spCfg.speakers.length ? el("table", {}, el("tr", {}, el("th", {}, "Name"), el("th", {}, "State"), el("th", { class: "hide-sm" }, "Last heard"), el("th", {}, "")),
        spCfg.speakers.map(c => {
          const o = online[c.id];
          return el("tr", {}, el("td", {}, c.name, c.room ? el("span", { class: "muted" }, ` · ${c.room}`) : ""),
            el("td", {}, stateDot(o ? o.state : "offline"), el("span", { class: "state" }, o ? o.state : "offline"),
              o && o.aec ? el("span", { class: "chip", title: "client echo cancellation" }, " AEC") : ""),
            el("td", { class: "hide-sm muted" }, o ? (o.last_text || "") : ""),
            el("td", {}, o && o.state === "idle" && c.mic ? el("button", { class: "small", onclick: () => act(() => api("POST", `/api/speakers/${c.id}/talk`), "Listening…") }, "Talk") : ""));
        })) : el("p", { class: "hint" }, "No speakers yet. ", el("a", { href: "#/speakers" }, "Add one")));
    const agentsBox = el("div", { class: "card" }, heading("Agents", "agents", agentsCfg.agents.length),
      agentsCfg.agents.length ? agentsCfg.agents.map(a => {
        const rt = st.agents[a.id];
        const s = rt ? rt.state : (a.host_key ? "disabled" : "host key not confirmed");
        return el("div", { class: "row agentline" }, stateDot(s), el("b", {}, a.name), el("span", { class: "muted" }, `${a.kind} on ${a.username}@${a.host}`),
          el("span", { class: "chip" }, s), rt && rt.busy ? el("span", { class: "chip warn" }, "working") : "",
          rt && rt.error ? el("span", { class: "err" }, rt.error) : "");
      }) : el("p", { class: "hint" }, "No agent yet. ", el("a", { href: "#/agents" }, "Add Claude Code or Hermes")));
    const calls = el("div", { class: "card" }, heading("Calls", "history", st.calls.length),
      st.calls.length ? el("table", {}, st.calls.map(c => el("tr", {},
        el("td", {}, c.direction === "in" ? "← " : "→ ", c.label), el("td", {}, c.mode), el("td", {}, stateDot(c.state), c.state),
        el("td", {}, el("button", { class: "small danger", onclick: () => act(() => api("POST", `/api/calls/${c.id}/hangup`), "Hung up") }, "Hang up")))))
        : el("div", { class: "empty" }, icon("calls"), "No active calls"));
    const mins = Math.floor(st.uptime / 60);
    const sys = el("section", { class: "health" },
      el("div", { class: "row" }, el("h2", {}, "System status"),
        el("span", {}, `Up ${Math.floor(mins / 60)}h ${mins % 60}m`)),
      el("div", { class: "checks" },
        el("a", { href: "#/integrations/pbx" }, stateDot(st.pbx.state), "PBX · ", st.pbx.state),
        ["stt", "tts", "wake"].map(k => el("a", { href: "#/voice" },
          stateDot(!speech ? "starting" : speech.health[k] ? "ready" : "down"),
          { stt: "Whisper", tts: "Piper", wake: "openWakeWord" }[k],
          !speech ? " · checking" : speech.health[k] ? "" : " · down"))),
      st.pbx.error && el("div", {}, st.pbx.error));
    box.replaceChildren(sys, el("div", { class: "overview" }, speakers, agentsBox, calls));
  }
  draw();
  poll(main, async () => {
    st = await api("GET", "/api/status");
    if (++ticks % 15 === 0) checkSpeech();
    draw();
  }, 2000);
}

// ---------------------------------------------------------------------------------------------- speakers
// A speaker (what agents see, e.g. "odam") takes its microphone from one device and its output from another
// or the same: an enrolled client (mic + loudspeaker) or a Google Cast speaker (output only).
function deviceOptions(clients, casts) {
  return {
    mics: [["", "none (announcements only)"], ...clients.map(d => [d.id, d.name])],
    outs: [["", "none"], ...clients.map(d => ["client:" + d.id, d.name]), ...casts.map(d => ["cast:" + d.id, `${d.name} (Cast)`])],
  };
}

// Keep forms mounted when switching sections so unfinished edits survive.
function settingsTabs(main, title, sections) {
  const tabs = el("div", { class: "tabs", role: "group", "aria-label": title });
  const selected = S.section || 0;
  const panels = sections.map(([name, ...content], i) => {
    const panel = el("div", { hidden: i !== selected }, content);
    tabs.append(el("button", { "aria-pressed": String(i === selected), class: i === selected ? "on" : "", onclick: () => {
      S.section = i;
      panels.forEach((p, j) => {
        p.hidden = i !== j;
        tabs.children[j].classList.toggle("on", i === j);
        tabs.children[j].setAttribute("aria-pressed", String(i === j));
      });
    } }, name));
    return panel;
  });
  main.replaceChildren(el("h1", {}, title), tabs, ...panels);
}

async function speakers(main) {
  const [spD, devD, castD, agentsCfg, settings] = await Promise.all([api("GET", "/api/speakers"), api("GET", "/api/clients"),
    api("GET", "/api/casts"), api("GET", "/api/agents"), api("GET", "/api/settings")]);
  let wakeModels = [];
  try { wakeModels = (await api("GET", "/api/speech")).wake_models; } catch { }
  const st = await api("GET", "/api/status");
  const online = Object.fromEntries(st.speakers.map(x => [x.id, x]));
  const devOnline = Object.fromEntries(st.clients.map(x => [x.id, x]));
  const opts = deviceOptions(devD.clients, castD.casts);
  const devName = Object.fromEntries([...devD.clients.map(d => [d.id, d.name]), ...devD.clients.map(d => ["client:" + d.id, d.name]),
    ...castD.casts.map(d => ["cast:" + d.id, d.name])]);
  const micOwner = mic => spD.speakers.find(x => x.mic === mic);

  async function saveSpeaker(sp, body) {
    const owner = body.mic && micOwner(body.mic);
    if (owner && (!sp || owner.id !== sp.id) && !confirm(`${devName[body.mic]}'s microphone is used by "${owner.name}". Move it to this speaker? ("${owner.name}" keeps its output.)`)) return;
    await act(() => sp ? api("PUT", `/api/speakers/${sp.id}`, body) : api("POST", "/api/speakers", body), "Saved");
    route();
  }

  const cards = spD.speakers.map(sp => {
    const o = online[sp.id];
    const f = el("div", { class: "form2" },
      field("Name (what agents see)", inp("name", sp.name)), field("Room", inp("room", sp.room)),
      field("Microphone", sel("mic", sp.mic, opts.mics)),
      field("Output", sel("output", sp.output, opts.outs), sp.output.startsWith("cast:") ? "The Cast speaker plays answers; live calls are heard on the microphone's device." : null),
      field("Beeps", sel("cues", sp.cues, [["auto", "auto (mic device when the output is Cast)"], ["output", "on the output"], ["mic", "on the mic device (faster)"]])),
      field("Agent", sel("agent_id", sp.agent_id, [["", "default agent"], ...agentsCfg.agents.map(a => [a.id, a.name])])),
      field("Wake word", sel("wake_word", (sp.wake_words || [])[0] || "", [["", `default (${settings.voice.wake_words.join(", ")})`], ...wakeModels.map(m => [m.name, m.phrase])])),
      field("Volume %", num("volume", sp.volume, { min: 0, max: 200 })),
      field("Beeps while the agent works", sel("thinking_cue", sp.thinking_cue || "default", [["default", `default (${settings.voice.thinking_cue ? "on" : "off"})`], ["on", "on"], ["off", "off"]])));
    const card = el("details", { class: "card" },
      el("summary", {}, stateDot(o ? o.state : "offline"), sp.name, " ",
        el("span", { class: "chip" }, o ? o.state : "offline")),
      el("p", { class: "muted" }, `Mic: ${devName[sp.mic] || "none"} · Output: ${devName[sp.output] || "none"}`, o?.aec ? " · AEC" : ""),
      f, el("div", { class: "row" }, chk("enabled", sp.enabled, "Enabled"), chk("visible_to_agents", sp.visible_to_agents, "Agents may use it (announce / calls)")),
      o && o.mic_level !== null ? el("div", { class: "row muted" }, `mic ${o.mic_level} dBFS`, o.last_text ? ` · heard: "${o.last_text}"` : "") : "",
      el("div", { class: "row" },
        el("button", { class: "primary", onclick: () => {
          const d = formData(f);
          saveSpeaker(sp, { name: d.name, room: d.room, mic: d.mic, output: d.output, cues: d.cues, agent_id: d.agent_id, volume: d.volume,
            thinking_cue: d.thinking_cue, wake_words: d.wake_word ? [d.wake_word] : [], enabled: $("input[name=enabled]", card).checked,
            visible_to_agents: $("input[name=visible_to_agents]", card).checked });
        } }, "Save"),
        el("button", { disabled: !o || !sp.mic, onclick: () => act(() => api("POST", `/api/speakers/${sp.id}/talk`), "Listening…") }, "Talk (like the wake word)"),
        el("button", { disabled: !o, onclick: () => { const t = prompt("Say on " + sp.name + ":"); if (t) act(() => api("POST", `/api/speakers/${sp.id}/say`, { text: t })); } }, "Say…"),
        el("span", { class: "spacer" }),
        el("button", { class: "danger", onclick: async () => { if (confirm(`Remove the speaker ${sp.name}? Its devices stay.`)) { await act(() => api("DELETE", `/api/speakers/${sp.id}`), "Removed"); route(); } } }, "Remove")));
    return card;
  });

  function newSpeaker() {
    const f = el("div", {}, field("Name (what agents see)", inp("name", "", { placeholder: "e.g. odam" })), field("Room", inp("room", "")),
      field("Microphone", sel("mic", "", opts.mics)), field("Output", sel("output", "", opts.outs)));
    modal("New speaker", f, close => [el("button", { class: "primary", onclick: async () => {
      const d = formData(f);
      await saveSpeaker(null, { name: d.name, room: d.room, mic: d.mic, output: d.output }); close();
    } }, "Create")]);
  }

  // devices: enrolled clients
  const devTable = devD.clients.length ? el("table", {}, el("tr", {}, ["Device", "State", "Used by", ""].map(t => el("th", {}, t))),
    devD.clients.map(d => {
      const o = devOnline[d.id];
      const used = spD.speakers.filter(x => x.mic === d.id || x.output === "client:" + d.id).map(x => x.name);
      return el("tr", {}, el("td", {}, el("b", {}, d.name), el("div", { class: "muted" }, [d.platform, d.client_version ? `client ${d.client_version}` : ""].filter(Boolean).join(" · "))),
        el("td", {}, stateDot(o ? "connected" : "offline"), o ? `connected · mic ${o.mic_level} dBFS` : `last seen ${ago(d.last_seen)}`),
        el("td", {}, used.join(", ") || el("span", { class: "muted" }, "no speaker")),
        el("td", {}, el("button", { class: "small", onclick: async () => {
          if (!d.agent_approvals && !confirm("Trust this device to see live activity and approve agent actions? Anyone with access to its screen could approve requests.")) return;
          await act(() => api("PUT", `/api/clients/${d.id}`, {agent_approvals: !d.agent_approvals}), "Saved");
          route();
        } }, d.agent_approvals ? "Disable approvals" : "Allow approvals"),
        el("button", { class: "small danger", onclick: async () => { if (confirm(`Remove the device ${d.name}? Its token stops working.`)) { await act(() => api("DELETE", `/api/clients/${d.id}`), "Removed"); route(); } } }, "Remove")));
    })) : el("p", { class: "hint" }, "No device yet.");
  const addForm = el("form", { class: "row" }, inp("name", "", { placeholder: "Device name, e.g. Kitchen", required: true }), inp("room", "", { placeholder: "Room (optional)" }),
    el("button", { class: "primary", type: "submit" }, "Add device"));
  addForm.addEventListener("submit", async e => {
    e.preventDefault();
    const r = await act(() => api("POST", "/api/clients/enroll", formData(addForm)));
    addForm.reset();
    modal("Install the speaker client", el("div", {},
      el("p", {}, "On the Linux or macOS machine with the microphone and speaker, run this as the user who should own the client (not root). It installs into ~/.local/share/telerouter-client and starts it as a user service. The code works once, for 15 minutes. The device gets its own speaker; you can also use its microphone or loudspeaker in other speakers."),
      copyBox(r.command),
      el("h3", {}, "Needs"),
      el("p", { class: "hint" }, "Python 3.9+ with venv, curl; on Linux also PortAudio (Debian/Ubuntu: sudo apt install python3-venv libportaudio2). The command pins this server's certificate, so it is safe on an untrusted network."),
      el("h3", {}, "Manual install"),
      el("p", { class: "hint" }, `Code ${r.code} · server ${r.server} · CA sha256 ${r.ca_sha256}`),
      el("h3", {}, "Android phone"),
      el("p", { class: "hint" }, "Phones don't need this code: install the telerouter app and sign in with the address you open this page with. The phone adds itself as a device.")));
  });

  // Google Cast speakers
  const castTable = castD.casts.length ? el("table", {}, el("tr", {}, ["Cast speaker", "State", "Used by", ""].map(t => el("th", {}, t))),
    castD.casts.map(d => {
      const rt = castD.runtime[d.id];
      const used = spD.speakers.filter(x => x.output === "cast:" + d.id).map(x => x.name);
      const s = !d.enabled ? "disabled" : rt ? rt.state : "idle";
      return el("tr", {}, el("td", {}, el("b", {}, d.name), el("div", { class: "muted mono" }, `${d.host}${d.model ? " · " + d.model : ""}`)),
        el("td", {}, stateDot(s === "idle" ? "ready" : s), s, rt && rt.error ? el("div", { class: "err" }, rt.error) : ""),
        el("td", {}, used.join(", ") || el("span", { class: "muted" }, "no speaker")),
        el("td", {}, el("div", { class: "row" },
          el("button", { class: "small", disabled: !d.enabled, onclick: () => act(() => api("POST", `/api/casts/${d.id}/test`), "Played") }, "Test"),
          el("button", { class: "small", onclick: async () => { await act(() => api("PUT", `/api/casts/${d.id}`, { enabled: !d.enabled }), d.enabled ? "Disabled" : "Enabled"); route(); } }, d.enabled ? "Disable" : "Enable"),
          el("button", { class: "small danger", onclick: async () => { if (confirm(`Remove ${d.name}?`)) { await act(() => api("DELETE", `/api/casts/${d.id}`), "Removed"); route(); } } }, "Remove"))));
    })) : el("p", { class: "hint" }, "No Cast speaker yet.");
  async function findCasts() {
    const box = el("div", {}, el("p", { class: "hint" }, "Looking for Cast speakers on the network…"));
    modal("Google Cast speakers", box);
    const r = await act(() => api("GET", "/api/casts/discover"));
    box.replaceChildren(r.found.length ? el("table", {}, r.found.map(f => el("tr", {},
      el("td", {}, el("b", {}, f.name || f.uuid), el("div", { class: "muted mono" }, `${f.host} · ${f.model}`)),
      el("td", {}, f.added ? el("span", { class: "muted" }, "added") : el("button", { class: "small primary", onclick: async () => {
        await act(() => api("POST", "/api/casts", { name: f.name || f.model || "Cast speaker", host: f.host, port: f.port, uuid: f.uuid, model: f.model }), "Added");
        document.querySelector(".modal-bg").remove(); route();
      } }, "Add")))))
      : el("p", { class: "hint" }, "None found. mDNS needs telerouter on the same network as the speaker (host networking); you can add one by its address."));
  }
  const castForm = el("form", { class: "row" }, inp("name", "", { placeholder: "Name", required: true }), inp("host", "", { placeholder: "Address, e.g. 192.168.1.38", required: true }),
    el("button", { type: "submit" }, "Add by address"));
  castForm.addEventListener("submit", async e => {
    e.preventDefault();
    await act(() => api("POST", "/api/casts", formData(castForm)), "Added"); route();
  });

  settingsTabs(main, "Speakers", [
    ["Speakers",
    el("div", { class: "card" }, el("div", { class: "row" }, el("h2", {}, "Speakers"), el("span", { class: "spacer" }),
        el("button", { class: "primary", onclick: newSpeaker }, "New speaker")),
      el("p", { class: "hint" }, "A speaker is what you and the agents talk to. Each one takes its microphone from a device and its output from the same or another device, e.g. a laptop's microphone with a Cast speaker's loudspeaker. A microphone feeds one speaker.")),
    ...cards],
    ["Devices", el("div", { class: "card" }, el("h2", {}, "Devices"),
      el("p", { class: "hint" }, "A device is a small client on a Linux or macOS machine, or a phone with the telerouter app (it adds itself when you sign in there): it streams its microphone here and plays what telerouter sends. Wake words, speech recognition and the agent all run on this server (phones hear “Hey Jarvis” themselves)."),
      devTable, el("h3", {}, "Add a device"), addForm)],
    ["Google Cast", el("div", { class: "card" }, el("div", { class: "row" }, el("h2", {}, "Google Cast speakers"), el("span", { class: "spacer" }),
        el("button", { onclick: findCasts }, "Find on the network")),
      el("p", { class: "hint" }, "Chromecast built-in speakers (Google Nest, Mi Smart Speaker…) as outputs. They have no microphone telerouter can use, so pair one with a device's microphone in a speaker. Answers start in about 0.2 s; the first one after a few idle minutes takes ~1.5 s longer, and taking over the speaker stops whatever else it was casting. Cast speakers fetch the audio over plain HTTP on port " + (castD.port || 8480) + " (single-use links only they may fetch)."),
      castTable, el("h3", {}, "Add by address"), castForm)]]);
}

// ---------------------------------------------------------------------------------------------- screens
// Smart displays: a speaker device whose client serves the display page (client >= 0.12). Its home screen is a
// clock plus sections (website / VNC / a scheduled task's summary), placed in percent of the screen.
const PANEL_KINDS = [["rtsp", "Camera (RTSP)"], ["web", "Website"], ["vnc", "VNC (remote screen, NVR)"], ["task", "Scheduled task summary"], ["calendar", "Calendar (Calendula)"], ["usage", "Usage (Claude Code, Codex)"]];
const PANEL_LABEL = { web: "Website", vnc: "VNC", rtsp: "Camera", task: "Task summary", calendar: "Calendar", usage: "Usage" };
const PANEL_USAGE_DAYS = [[1, "Past 24 hours"], [7, "7 days"], [30, "30 days"], [90, "90 days"]];

const oldClient = (v, major, minor) => { const [a, b] = (v || "").split(".").map(Number); return !!v && (a < major || (a === major && b < minor)); };

async function screensPage(main, rest) {
  const d = await api("GET", "/api/screens");
  const fonts = Object.fromEntries(d.fonts.map(f => [f.id, f.family]));
  const help = el("div", { class: "card" }, el("h2", {}, "Add a screen"),
    el("p", { class: "hint" }, "Any speaker device can drive a screen: on its machine, turn on the smart display page and open it full-screen in a browser there (a kiosk). It needs the speaker client 0.12 or newer."),
    copyBox("telerouter-client set --display 8770\nsystemctl --user restart telerouter-client   # or: sudo systemctl restart telerouter-client\n# then show http://127.0.0.1:8770/ full-screen, e.g. chromium --kiosk http://127.0.0.1:8770/"),
    el("p", { class: "hint" }, "The screen appears here once its client connects. The page is served only on the machine itself (loopback)."));
  if (!d.screens.length) {
    main.replaceChildren(el("h1", {}, "Screens"), el("div", { class: "card" }, el("p", { class: "hint" }, "No screen yet.")), help);
    return;
  }
  const cur = d.screens.find(x => x.client_id === rest[0]) || d.screens[0];
  const sc = JSON.parse(JSON.stringify(cur.screen));
  const saved = JSON.stringify(sc);
  S.dirty = () => JSON.stringify(sc) !== saved;
  let selected = "clock";

  const tabs = el("div", { class: "tabs" }, d.screens.map(x => el("button", {
    class: x.client_id === cur.client_id ? "on" : "", onclick: () => { location.hash = "#/screens/" + x.client_id; } },
    stateDot(x.online ? "connected" : "offline"), x.name)));
  const old = cur.client_version && !cur.display;
  const status = el("div", { class: "row muted" },
    el("span", {}, cur.online ? "connected" : `offline · last seen ${ago(cur.last_seen)}`),
    cur.client_version ? el("span", {}, `client ${cur.client_version}`) : null,
    sc.width ? el("span", {}, `screen ${sc.width} × ${sc.height}`) : null,
    old ? el("span", { class: "err" }, "this client does not serve a display page (needs 0.12+ with --display)") : null);

  // ---- settings
  const color = (name, v) => el("input", { type: "color", name, value: v });
  const settings = el("div", { class: "form2" },
    field("Background", color("background", sc.background)),
    field("Accent colour", color("accent", sc.accent), "Listening ring, bullets."),
    field("Back to the home screen after (s)", num("idle_after_s", sc.idle_after_s, { min: 5, max: 3600 }), "Once the answer was given."));
  const toggles = el("div", { class: "row" },
    chk("conversation", sc.conversation, "Show the conversation while you talk"),
    chk("header", sc.header, "Show the device name and connection dot"),
    chk("t3_threads", sc.t3_threads, "Show T3 Code threads that are working"));
  const onSetting = () => {
    const f = formData(settings);
    sc.background = f.background; sc.accent = f.accent; sc.idle_after_s = f.idle_after_s ?? 45;
    sc.conversation = $("input[name=conversation]", toggles).checked; sc.header = $("input[name=header]", toggles).checked;
    sc.t3_threads = $("input[name=t3_threads]", toggles).checked;
    draw();
  };
  settings.addEventListener("input", onSetting); toggles.addEventListener("change", onSetting);

  // ---- the editor canvas
  const canvas = el("div", { class: "scr-canvas" });
  const ratio = sc.width && sc.height ? sc.width / sc.height : 16 / 9;
  canvas.style.aspectRatio = String(ratio);
  const props = el("div", { class: "scr-props" });
  let snap = true;
  const snapBox = el("label", { class: "chk" }, el("input", { type: "checkbox", checked: true, onchange: e => { snap = e.target.checked; } }), "Snap to 1 %");
  const r1 = v => Math.round(v * 10) / 10;
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  const snapV = v => snap ? Math.round(v) : r1(v);

  function panelLabel(p) {
    if (p.kind === "web") { try { return new URL(p.url).host; } catch { return p.url || "no address yet"; } }
    if (p.kind === "vnc") return p.host ? `${p.host}:${p.port}` : "no server yet";
    if (p.kind === "rtsp") { const m = /^rtsps?:\/\/([^/?]+)/.exec(p.rtsp_url || ""); return m ? m[1] : "no address yet"; }
    if (p.kind === "calendar") {
      const m = d.calendars.find(x => x.id === p.mcp_server);
      return m ? `${m.name} · ${p.view === "month" ? "month" : p.days === 1 ? "today" : p.days + " days"}` : "pick the calendar server";
    }
    if (p.kind === "usage") return [p.usage_show !== "history" ? "limits" : "", p.usage_show !== "limits" ? PANEL_USAGE_DAYS.find(x => x[0] === p.usage_days)[1].toLowerCase() : ""].filter(Boolean).join(" · ");
    const t = d.tasks.find(x => x.id === p.task_id);
    return t ? t.name : "pick a task";
  }

  function draw() {
    canvas.style.background = sc.background;
    const items = [];
    sc.panels.forEach(p => {
      const box = el("div", { class: "scr-item panel" + (selected === p.id ? " sel" : ""), "data-id": p.id },
        el("div", { class: "scr-kind" }, PANEL_LABEL[p.kind]), el("div", { class: "scr-title" }, p.title || panelLabel(p)),
        p.title ? el("div", { class: "scr-sub" }, panelLabel(p)) : null,
        el("div", { class: "scr-handle", "data-handle": "1" }));
      box.style.left = p.x + "%"; box.style.top = p.y + "%"; box.style.width = p.w + "%"; box.style.height = p.h + "%";
      items.push(box);
    });
    const c = sc.clock;
    if (c.show) {
      const now = new Date();
      const opt = { hour: "2-digit", minute: "2-digit", hour12: !!c.hour12 };
      if (c.seconds) opt.second = "2-digit";
      const ck = el("div", { class: "scr-item clock" + (selected === "clock" ? " sel" : ""), "data-id": "clock" },
        el("div", {}, now.toLocaleTimeString([], opt)),
        c.date ? el("div", { class: "scr-date" }, now.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" })) : null);
      ck.style.left = c.x + "%"; ck.style.top = c.y + "%"; ck.style.color = c.color;
      ck.style.fontFamily = c.font === "custom" ? (c.font_name ? `"${c.font_name}", system-ui, sans-serif` : fonts.system) : fonts[c.font];
      ck.style.fontWeight = String(c.weight);
      ck.style.fontSize = (canvas.clientHeight * c.size / 100 || 40) + "px";
      items.push(ck);
    }
    canvas.replaceChildren(...items);
  }
  new ResizeObserver(() => draw()).observe(canvas);

  // drag to move, the corner handle resizes (pointer events: mouse and touch)
  let drag = null;
  canvas.addEventListener("pointerdown", e => {
    const item = e.target.closest(".scr-item");
    if (!item) return;
    const id = item.dataset.id;
    if (selected !== id) { selected = id; drawProps(); }
    const target = id === "clock" ? sc.clock : sc.panels.find(p => p.id === id);
    drag = { id, target, resize: !!e.target.dataset.handle, x0: e.clientX, y0: e.clientY,
      start: { x: target.x, y: target.y, w: target.w, h: target.h }, rect: canvas.getBoundingClientRect() };
    canvas.setPointerCapture(e.pointerId);
    e.preventDefault();
    draw();
  });
  canvas.addEventListener("pointermove", e => {
    if (!drag) return;
    const dx = (e.clientX - drag.x0) / drag.rect.width * 100, dy = (e.clientY - drag.y0) / drag.rect.height * 100;
    const t = drag.target, s0 = drag.start;
    if (drag.id === "clock") { t.x = clamp(snapV(s0.x + dx), 0, 100); t.y = clamp(snapV(s0.y + dy), 0, 100); }
    else if (drag.resize) { t.w = clamp(snapV(s0.w + dx), 3, 100 - t.x); t.h = clamp(snapV(s0.h + dy), 3, 100 - t.y); }
    else { t.x = clamp(snapV(s0.x + dx), 0, 100 - t.w); t.y = clamp(snapV(s0.y + dy), 0, 100 - t.h); }
    draw();
    syncProps();
  });
  const end = () => { drag = null; };
  canvas.addEventListener("pointerup", end); canvas.addEventListener("pointercancel", end);

  // ---- properties of the selected item
  function syncProps() {
    const t = selected === "clock" ? sc.clock : sc.panels.find(p => p.id === selected);
    if (!t) return;
    for (const k of ["x", "y", "w", "h"]) { const i = $(`input[name=${k}]`, props); if (i && document.activeElement !== i) i.value = t[k]; }
  }
  function bind(form, target, after) {
    form.addEventListener("input", e => {
      const i = e.target;
      if (!i.name) return;
      let v = i.type === "checkbox" ? i.checked : i.type === "number" || i.type === "range" ? Number(i.value) : i.value;
      if ((i.type === "number" || i.type === "range") && (i.value === "" || isNaN(v))) return;
      if (i.name === "weight" || i.name === "usage_days") v = Number(v);
      target[i.name] = v;
      if (i.dataset.mirror) { const m = $(`input[name=${i.dataset.mirror}]`, form); if (m) m.value = i.value; }
      if (after) after(i.name);
      draw();
    });
  }
  function drawProps() {
    if (selected === "clock") {
      const c = sc.clock;
      const custom = inp("font_name", c.font_name, { placeholder: "e.g. Ubuntu, DejaVu Sans" });
      const customF = field("Font name (installed on the screen's machine)", custom);
      customF.classList.toggle("hidden", c.font !== "custom");
      const f = el("div", {},
        el("div", { class: "row" }, el("h2", {}, "Clock"), el("span", { class: "spacer" }), chk("show", c.show, "Show the clock")),
        el("div", { class: "form2" },
          field("Size (% of the screen height)", el("div", { class: "row" },
            el("input", { type: "range", name: "size", min: 2, max: 60, step: 0.5, value: c.size, "data-mirror": "size_n", class: "grow" }),
            el("input", { type: "number", name: "size_n", min: 2, max: 60, step: 0.5, value: c.size, class: "n4" }))),
          field("Font", sel("font", c.font, d.fonts.map(x => [x.id, { system: "System", inter: "Inter / Helvetica", serif: "Serif", mono: "Monospace", rounded: "Rounded", condensed: "Condensed", custom: "Other font…" }[x.id] || x.id]))),
          customF,
          field("Weight", sel("weight", c.weight, [[100, "Thin"], [200, "Extra light"], [300, "Light"], [400, "Regular"], [500, "Medium"], [600, "Semibold"], [700, "Bold"], [800, "Extra bold"], [900, "Black"]])),
          field("Colour", el("input", { type: "color", name: "color", value: c.color })),
          field("Centre x %", num("x", c.x, { min: 0, max: 100, step: 0.5 })), field("Centre y %", num("y", c.y, { min: 0, max: 100, step: 0.5 }))),
        el("div", { class: "row" }, chk("date", c.date, "Date"), chk("seconds", c.seconds, "Seconds"), chk("hour12", c.hour12, "12-hour")),
        el("p", { class: "hint" }, "Drag the clock on the screen above to move it."));
      bind(f, c, name => {
        if (name === "size_n") { c.size = clamp(Number($("input[name=size_n]", f).value) || c.size, 2, 60); delete c.size_n; $("input[name=size]", f).value = c.size; }
        if (name === "font") customF.classList.toggle("hidden", c.font !== "custom");
      });
      props.replaceChildren(f);
      return;
    }
    const p = sc.panels.find(x => x.id === selected);
    if (!p) { props.replaceChildren(el("p", { class: "hint" }, "Select the clock or a section to change it.")); return; }
    const kindFields = p.kind === "web" ? [
      field("Address", inp("url", p.url, { placeholder: "https://…" }), "The site must allow being shown in a frame (many big sites don't). Home Assistant dashboards, Grafana, camera web pages usually do."),
      field("Reload every (minutes, 0 = never)", num("refresh_minutes", p.refresh_minutes, { min: 0, max: 1440 })),
      field("Zoom %", num("zoom", p.zoom, { min: 25, max: 400 }))]
      : p.kind === "rtsp" ? [
      field("Camera address", inp("rtsp_url", p.rtsp_url, { placeholder: "rtsp://camera:554/stream1" }), "Paste the camera's rtsp:// address. If it contains user:password@, telerouter takes them out and keeps the password like a secret."),
      field("User name", inp("username", p.username, { autocomplete: "off" })),
      field("Password", el("input", { type: "password", name: "password", autocomplete: "new-password", placeholder: p.password_set ? "unchanged" : "none" }), "Kept in telerouter and sent only to this screen's client, which reads the stream with ffmpeg (it must be installed there: sudo apt install ffmpeg)."),
      field("Pictures per second", num("fps", p.fps, { min: 0.2, max: 10, step: 0.1 })),
      field("Fit", sel("fit", p.fit, [["contain", "whole picture"], ["cover", "fill, crop the edges"], ["fill", "stretch"]]))]
      : p.kind === "vnc" ? [
      field("VNC server", inp("host", p.host, { placeholder: "address of the camera / NVR / machine" })),
      field("Port", num("port", p.port, { min: 1, max: 65535 })),
      field("Password", el("input", { type: "password", name: "password", autocomplete: "new-password", placeholder: p.password_set ? "unchanged" : "none" }), "Kept in telerouter and sent only to this screen's client. Use a view-only password if the server has one."),
      field("Pictures per second", num("fps", p.fps, { min: 0.2, max: 10, step: 0.1 })),
      field("Fit", sel("fit", p.fit, [["contain", "whole picture"], ["cover", "fill, crop the edges"], ["fill", "stretch"]]))]
      : p.kind === "calendar" ? [
      field("Calendar server", sel("mcp_server", p.mcp_server, [["", d.calendars.length ? "pick the server…" : "none yet: add Calendula under Integrations → External MCP servers"],
        ...d.calendars.map(m => [m.id, m.name + (m.status === "connected" ? "" : ` (${m.status})`)])]),
        "Your Calendula, connected under Integrations → External MCP servers (its MCP address and a read-only token are enough). telerouter reads the agenda every 5 minutes and when you save; the screen never gets the token."),
      field("Layout", sel("view", p.view || "agenda", [["month", "Month (like Calendula's month view)"], ["agenda", "Agenda (list of the next days)"]])),
      ...(p.view === "month" ? [] : [
        field("Days to show", num("days", p.days, { min: 1, max: 31 }), "Today and the days after it. Empty days after today are left out.")]),
      field("Text size (% of the screen height)", num("font_size", p.font_size, { min: 0.8, max: 10, step: 0.1 }), p.view === "month" ? "About 1.3 suits a month grid." : ""),
      p.view === "month" ? null : el("div", { class: "row" }, chk("show_todo", p.show_todo, "Also list tasks that are not on a day yet (To do)"))]
      : p.kind === "usage" ? [
      field("Show", sel("usage_show", p.usage_show, [["both", "Limits and history"], ["limits", "Only what is left of the limits"], ["history", "Only the history"]]),
        !d.usage ? "Usage tracking is off: turn it on under Usage, or this section stays empty."
          : oldClient(cur.client_version, 0, 19) ? "This screen's speaker client must be updated to 0.19 or newer to show this section."
          : "The same numbers as the Usage page. Limits are read every 10 minutes while the screen is connected; no account email is sent to it."),
      ...(p.usage_show === "limits" ? [] : [
        field("History of", sel("usage_days", p.usage_days, PANEL_USAGE_DAYS)),
        field("Chart", sel("usage_metric", p.usage_metric, [["cost", "Cost"], ["tokens", "Tokens"]]))]),
      field("Text size (% of the screen height)", num("font_size", p.font_size, { min: 0.8, max: 10, step: 0.1 }))]
      : [
      field("Scheduled task", sel("task_id", p.task_id, [["", "pick a task…"], ...d.tasks.map(t => [t.id, t.name])]), "Shows the summary of its last successful run and updates after every run. Long summaries scroll slowly."),
      field("Text size (% of the screen height)", num("font_size", p.font_size, { min: 0.8, max: 10, step: 0.1 }))];
    const f = el("div", {},
      el("div", { class: "row" }, el("h2", {}, PANEL_LABEL[p.kind] + " section"), el("span", { class: "spacer" }),
        el("button", { class: "small", onclick: () => { sc.panels = sc.panels.filter(x => x !== p).concat([p]); draw(); } }, "Bring to front"),
        el("button", { class: "small danger", onclick: () => { sc.panels = sc.panels.filter(x => x !== p); selected = "clock"; draw(); drawProps(); } }, "Delete")),
      el("div", { class: "form2" }, field("Title (optional)", inp("title", p.title, { maxlength: 64 })), ...kindFields,
        field("Left %", num("x", p.x, { min: 0, max: 97, step: 0.5 })), field("Top %", num("y", p.y, { min: 0, max: 97, step: 0.5 })),
        field("Width %", num("w", p.w, { min: 3, max: 100, step: 0.5 })), field("Height %", num("h", p.h, { min: 3, max: 100, step: 0.5 }))),
      el("p", { class: "hint" }, "Drag the section to move it; drag its bottom-right corner to resize it."));
    bind(f, p, name => {
      if (name === "password") p.password_set = false;
      if (name === "usage_show") setTimeout(drawProps);
      if (name === "view") {               // a month grid needs smaller text and room: redraw the fields
        if (p.view === "month" && p.font_size >= 2) { p.font_size = 1.3; if (p.w < 50) { p.w = Math.min(60, 100 - p.x); p.h = Math.min(70, 100 - p.y); } }
        if (p.view === "agenda" && p.font_size < 2) p.font_size = 2.4;
        setTimeout(drawProps);
      }
      if (name === "rtsp_url") {          // user:password@ pasted with the address: split it out right away
        const m = /^(rtsps?:\/\/)([^/@]*)@(.*)$/.exec(p.rtsp_url);
        if (m) {
          const [user, ...pw] = m[2].split(":");
          p.rtsp_url = m[1] + m[3];
          try { p.username = decodeURIComponent(user); } catch { p.username = user; }
          if (pw.length) { try { p.password = decodeURIComponent(pw.join(":")); } catch { p.password = pw.join(":"); } p.password_set = false; }
          $("input[name=rtsp_url]", f).value = p.rtsp_url;
          $("input[name=username]", f).value = p.username;
          if (pw.length) { $("input[name=password]", f).value = ""; $("input[name=password]", f).placeholder = "set from the address"; }
          toast("User name and password taken out of the address");
        }
      }
    });
    props.replaceChildren(f);
  }

  function addPanel(kind) {
    if (sc.panels.length >= 12) { toast("At most 12 sections", true); return; }
    const id = Array.from(crypto.getRandomValues(new Uint8Array(4)), b => b.toString(16).padStart(2, "0")).join("");
    const n = sc.panels.length;
    const p = { id, kind, title: "", x: clamp(4 + n * 3, 0, 60), y: clamp(6 + n * 3, 0, 60), w: 36, h: 36, font_size: 2.4,
      url: "", refresh_minutes: 0, zoom: 100, host: "", port: 5900, password: "", fps: 2, fit: "contain", task_id: "",
      rtsp_url: "", username: "", mcp_server: "", days: 7, show_todo: true, view: "month",
      usage_show: "both", usage_days: 7, usage_metric: "cost" };
    if (kind === "usage") p.font_size = 2;
    if (kind === "task" && d.tasks.length) p.task_id = d.tasks[0].id;
    if (kind === "calendar") {
      const m = d.calendars.find(x => /calend/i.test(x.name)) || (d.calendars.length === 1 ? d.calendars[0] : null);
      if (m) p.mcp_server = m.id;
      p.w = 60; p.h = 70; p.font_size = 1.3;
    }
    sc.panels.push(p);
    selected = id;
    draw(); drawProps();
  }

  async function save() {
    const body = JSON.parse(JSON.stringify(sc));
    body.panels.forEach(p => delete p.password_set);
    delete body.client_id; delete body.width; delete body.height;
    const r = await act(() => api("PUT", `/api/screens/${cur.client_id}`, body));
    toast(r.sent ? "Saved and shown on the screen" : "Saved; the screen gets it when it connects");
    S.dirty = null;
    route();
  }

  main.replaceChildren(el("h1", {}, "Screens"), tabs,
    el("div", { class: "card" }, el("div", { class: "row" }, el("h2", {}, cur.name), cur.room ? el("span", { class: "muted" }, cur.room) : null), status,
      el("h3", {}, "Settings"), settings, toggles),
    el("div", { class: "card" },
      el("div", { class: "row" }, el("h2", {}, "Home screen"), el("span", { class: "spacer" }), snapBox),
      el("div", { class: "row scr-add" }, el("span", { class: "muted" }, "Add a section:"),
        PANEL_KINDS.map(([k, t]) => el("button", { class: "small", onclick: () => addPanel(k) }, "+ " + t)),
        el("button", { class: "small", onclick: () => { selected = "clock"; if (!sc.clock.show) sc.clock.show = true; draw(); drawProps(); } }, "Clock")),
      canvas, props),
    el("div", { class: "savebar" }, el("button", { class: "primary", onclick: save }, "Save"),
      el("button", { onclick: () => { S.dirty = null; route(); } }, "Discard changes"),
      el("span", { class: "spacer" }),
      cur.stored ? el("button", { class: "danger", onclick: async () => { if (confirm("Reset this screen to the default (clock only)?")) { await act(() => api("DELETE", `/api/screens/${cur.client_id}`), "Reset"); S.dirty = null; route(); } } }, "Reset") : null),
    help);
  draw(); drawProps();
}

// ---------------------------------------------------------------------------------------------- agents
const EFFORTS = ["low", "medium", "high", "xhigh", "max"];
const PERMS = [["auto", "auto (classifier decides)"], ["default", "default (asks in the terminal)"], ["acceptEdits", "acceptEdits"], ["dontAsk", "dontAsk"], ["bypassPermissions", "bypassPermissions (dangerous)"], ["plan", "plan"]];

function voiceAgentForm(data) {
  const saved = data.voice_agent;
  const choices = data.agents.filter(a => a.enabled && (a.native || a.kind === "codex" || a.kind === "antigravity"));
  const base = sel("voice_base", saved.agent_id, [["", "Follow default agent"], ...choices.map(a => [a.id, a.name])]);
  const options = el("div");
  const body = el("div", {}, field("Base agent", base, "Applies to speakers and incoming calls without a specific agent assigned."),
    options, el("p", { class: "hint" }, "Voice shares the base agent’s conversation and tools. Messages and tasks keep their own settings."));
  let picker, effort, limit;
  function draw() {
    const a = choices.find(x => x.id === base.value);
    options.replaceChildren();
    if (!a) {
      options.append(el("p", { class: "hint" }, "Choose an enabled native agent to customize voice settings."));
      return;
    }
    const v = a.id === saved.agent_id ? saved : {};
    const models = modelPicker("voice_model", v.model || "");
    picker = models;
    models.input.placeholder = a.model || "Provider default";
    const levels = EFFORTS.filter(e => (a.kind !== "codex" && a.kind !== "antigravity") || e !== "max");
    effort = sel("voice_effort", v.effort || "", [["", "Use base setting (" + (a.effort || "default") + ")"], ...levels]);
    limit = num("voice_context", v.context_limit_k, { min: 0, max: 2000, placeholder: String(a.context_limit_k) });
    options.append(field("Model", models.el, "Leave blank to use the base model."),
      a.kind === "hermes" ? el("p", { class: "hint" }, "Hermes does not support effort overrides.") : field("Effort", effort),
      field("Advised context (thousands of tokens)", limit, "After a voice reply at this limit, the shared conversation is summarized. Leave blank to inherit or enter 0 to disable for voice."));
    models.set([], "Loading models…");
    api("GET", `/api/agents/${a.id}/models`).then(r => models.set(r.models, r.models.length ? "" : "Type a model name"))
      .catch(() => models.set([], "Couldn’t load models. Type a model name."));
  }
  base.addEventListener("change", draw);
  draw();
  modal("Voice agent", body, close => [el("button", { class: "primary", onclick: async () => {
    if (base.value && !limit.reportValidity()) return;
    const payload = base.value ? { agent_id: base.value, model: picker.input.value.trim(), effort: effort.value,
      context_limit_k: limit.value === "" ? null : Number(limit.value) } : {};
    await act(() => api("PUT", "/api/voice-agent", payload), "Voice agent saved");
    close(); route();
  } }, "Save")]);
}

async function agents(main) {
  const [data, mdata] = await Promise.all([api("GET", "/api/agents"), api("GET", "/api/machines")]);
  data.machines = mdata.machines;
  const kindName = k => KIND_LABEL[k] || k;
  const machinesCard = el("div", { class: "card" }, el("div", { class: "row" }, el("h2", {}, "Machines"), el("span", { class: "spacer" }),
      el("button", { onclick: () => machineForm(null, mdata) }, "Add machine")),
    el("p", { class: "hint" }, "Hosts telerouter reaches over SSH. Agents (like Jarvis) run on a machine, and the machine's other tmux sessions show up under Connections → tmux, so you can say \"connect me to the wa_logger tmux\" and talk to the agent in it. Pick the agent type you run there."),
    mdata.machines.length ? el("table", {}, mdata.machines.map(m => {
      const rt = m.runtime;
      return el("tr", {}, el("td", {}, stateDot(rt ? rt.state : (m.host_key ? "disabled" : "error")), el("b", {}, m.name)),
        el("td", { class: "mono" }, `${m.username}@${m.host}${m.port !== 22 ? ":" + m.port : ""}`),
        el("td", {}, kindName(m.agent_kind)),
        el("td", { class: "muted" }, !m.host_key ? "host key not confirmed" : rt && rt.error ? rt.error :
          m.list_tmux ? `${rt ? rt.sessions.length : 0} tmux sessions` : "tmux not listed",
          m.agents.length ? ` · runs ${m.agents.join(", ")}` : ""),
        el("td", {}, el("button", { class: "small", onclick: () => machineForm(m, mdata) }, "Edit")));
    })) : el("p", { class: "hint" }, "No machine yet."));
  main.replaceChildren(el("h1", {}, "Agents & machines"),
    el("details", { class: "card", open: !mdata.machines.length }, el("summary", {}, "SSH setup and public key"),
      el("p", { class: "hint" }, "telerouter logs in over SSH with its own key, starts the agent (Claude Code or Hermes) inside a tmux session you can attach to, types each voice request into it and reads the answer through the agent's hooks. The agent gets telerouter's MCP tools through an SSH reverse tunnel (127.0.0.1 on the agent host). Add this public key to ~/.ssh/authorized_keys of the user on each machine:"),
      copyBox(data.ssh_public_key),
      el("p", { class: "hint" }, "Install and sign in to the agent on its SSH host. Native sessions use structured messages. Only terminal sessions need tmux.")),
    el("div", { class: "card row" }, el("h2", {}, "Voice agent"),
      el("span", { class: "muted" }, data.agents.find(a => a.id === data.voice_agent.agent_id)?.name || "Follows default agent"),
      el("span", { class: "spacer" }), el("button", { onclick: () => voiceAgentForm(data) }, "Configure voice agent")),
    machinesCard,
    el("div", { class: "row" }, el("button", { class: "primary", onclick: () => mdata.machines.length ? agentForm(null, data) : toast("Add the machine first", true) }, "Add agent"),
      data.agents.length > 1 ? el("label", { class: "chk" }, "Default agent:", sel("default", data.default_agent_id, data.agents.map(a => [a.id, a.name]))) : ""),
    el("div", { id: "agentlist" }));
  const def = $("select[name=default]", main);
  if (def) def.addEventListener("change", () => act(() => api("PUT", "/api/settings", { default_agent_id: def.value }), "Default agent set"));
  const list = $("#agentlist", main);
  for (const a of data.agents) {
    const rt = data.runtime[a.id];
    const screen = el("pre", { class: "screen", hidden: true });
    const askIn = inp("ask", "", { placeholder: "Type a test request…" });
    const askOut = el("div", { class: "muted" });
    const card = el("div", { class: "card" },
      el("div", { class: "row" }, stateDot(rt ? rt.state : "stopped"), el("h2", {}, a.name), el("span", { class: "chip" }, kindName(a.kind)),
        el("span", { class: "chip" }, rt ? rt.state : (a.enabled ? "host key not confirmed" : "disabled")), cfgId(a), el("span", { class: "spacer" }),
        el("button", { onclick: () => agentForm(a, data) }, "Edit")),
      rt && rt.error ? el("p", { class: "err" }, rt.error) : null,
      (a.mcp_servers || []).length ? el("p", { class: "hint" }, "Extra MCP: ", a.mcp_servers.map(s => s.name + (s.enabled ? "" : " (off)")).join(", ")) : null,
      el("p", { class: "hint" }, `${(data.machines.find(m => m.id === a.machine_id) || { name: a.host }).name} · ${a.workdir} · ${a.native || a.kind === "codex" || a.kind === "antigravity" ? "native" : "tmux " + (a.tmux_session || "telerouter-" + a.id)}`,
        a.kind === "claude" ? ` · model ${a.model || "default"} · effort ${a.effort || "default"} · permissions ${a.permission_mode}` : ` · model ${a.model || "default"}`),
      rt?.attach ? copyBox(rt.attach) : null,
      el("div", { class: "row" },
        el("button", { disabled: !rt, onclick: () => act(() => api("POST", `/api/agents/${a.id}/restart`), "Restarting the session…") }, "Start / restart session"),
        el("button", { disabled: !rt, onclick: () => act(() => api("POST", `/api/agents/${a.id}/stop`), "Stopped") }, "Stop session"),
        el("button", { disabled: !rt, onclick: () => { if (confirm(`Start a fresh conversation? The old one stays in ${kindName(a.kind)}'s history.`)) act(() => api("POST", `/api/agents/${a.id}/new-conversation`), "New conversation"); } }, "New conversation"),
        (a.native || a.kind === "codex" || a.kind === "antigravity") ? el("button", { disabled: !rt || rt.busy, onclick: () =>
          act(() => api("POST", `/api/agents/${a.id}/compact`), "Summary saved for the next conversation") }, "Compact context") : null,
        rt?.attach ? el("button", { disabled: !rt, onclick: async () => { screen.hidden = false; screen.textContent = (await act(() => api("GET", `/api/agents/${a.id}/screen`))).screen || "(empty)"; } }, "Show terminal") : null,
        rt?.attach ? el("a", { class: "button small", href: `#/tmux/${encodeURIComponent(a.machine_id)}/${encodeURIComponent(a.tmux_session || "telerouter-" + a.id)}` }, "Open in tmux") : null,
        el("span", { class: "spacer" }),
        el("button", { class: "danger", onclick: async () => { if (confirm(`Remove ${a.name}?`)) { await act(() => api("DELETE", `/api/agents/${a.id}`), "Removed"); route(); } } }, "Remove")),
      screen,
      el("form", { class: "row", onsubmit: async e => {
        e.preventDefault(); if (!askIn.value.trim()) return;
        askOut.textContent = "Asking…";
        try { askOut.textContent = (await api("POST", `/api/agents/${a.id}/ask`, { text: askIn.value })).reply; } catch (x) { askOut.textContent = x.message; }
      } }, askIn, el("button", { type: "submit" }, "Ask")), askOut,
      rt && rt.log.length ? el("div", {}, el("h3", {}, "Recent voice requests"), rt.log.slice().reverse().map(l =>
        el("div", { class: "hint" }, el("b", {}, l.source), `: ${l.text}`, el("br"), "→ ", l.reply === null ? "…" : l.reply))) : null);
    list.append(card);
  }
}
function serverRow(s) {
  // a server with its own private certificate (e.g. the Zigbee IR Remote app): pin its CA
  const caIn = el("input", { type: "hidden", "data-k": "tls_ca", value: s.tls_ca || "" });
  const caNote = el("span", { class: "hint" }, s.tls_ca ? "Its own certificate is pinned." : "Public certificate (or none pinned).");
  const caBtn = el("button", { class: "small", onclick: async () => {
    const url = $("[data-k=url]", row).value.trim();
    const r = await act(() => api("POST", "/api/agents/mcp-certificate", { url }));
    if (confirm(`Trust this certificate for ${url}?\n\nSHA-256 ${r.fingerprint}\n\nCompare it with the fingerprint the server shows (Zigbee IR Remote: Settings → AI agents).`)) {
      caIn.value = r.pem; caNote.textContent = `Pinned: ${r.fingerprint.slice(0, 23)}… (saved when you press Save)`;
    }
  } }, "Fetch & pin its certificate");
  const tok = el("input", { type: "password", "data-k": "token", autocomplete: "new-password",
    placeholder: s.token_set ? "(unchanged)" : "token (e.g. HA long-lived access token)" });
  const row = el("div", { class: "card" },
    el("div", { class: "form2" },
      field("Name (tool prefix)", el("input", { type: "text", "data-k": "name", value: s.name, placeholder: "home-assistant" })),
      field("URL", el("input", { type: "text", "data-k": "url", value: s.url, placeholder: "https://ha.example.com/api/mcp" })),
      field("Token", tok),
      field("What it is for (told to the agent)", el("input", { type: "text", "data-k": "description", value: s.description }))),
    el("div", { class: "row" },
      el("label", { class: "chk" }, el("input", { type: "checkbox", "data-k": "enabled", checked: s.enabled }), "Enabled"),
      el("label", { class: "chk" }, el("input", { type: "checkbox", "data-k": "auto_approve", checked: s.auto_approve }), "Use its tools without permission prompts"),
      el("span", { class: "spacer" }),
      el("button", { class: "small danger", onclick: () => row.remove() }, "Remove")),
    el("div", { class: "row" }, caBtn, caNote, caIn));
  return row;
}

function cfgId(a) { return el("span", { class: "muted mono" }, a.id); }

function machineForm(m, mdata) {
  const isNew = !m;
  m = m || { name: "", host: "", port: 22, username: "root", host_key: "", enabled: true, agent_kind: "claude", native: true, list_tmux: false, reply_timeout: 600,
    allow_new_sessions: false, allow_api_sessions: false, new_session_model: "", new_session_permission_mode: "auto" };
  let hostKey = m.host_key;
  const fp = el("div", { class: "hint" }, m.host_key ? `Host key confirmed: ${m.host_key_fingerprint}` : "Host key not confirmed yet.");
  const f = el("div", {},
    el("div", { class: "form2" },
      field("Name", inp("name", m.name, { placeholder: "e.g. claude LXC" })),
      field("SSH host", inp("host", m.host, { placeholder: "192.168.1.20" })),
      field("SSH port", num("port", m.port)),
      field("SSH user", inp("username", m.username)),
      field("Default session provider", sel("agent_kind", m.agent_kind, [["claude", "Claude Code"], ["hermes", "Hermes Agent"], ["codex", "Codex"], ["antigravity", "Antigravity"]])),
      field("Wait for a session's answer (s)", num("reply_timeout", m.reply_timeout))),
    el("div", { class: "row" }, chk("enabled", m.enabled, "Enabled"), chk("native", m.native, "Use native connections for new sessions (always on for Codex and Antigravity)"), chk("list_tmux", m.list_tmux, "List its tmux sessions under Connections")),
    el("h3", {}, "New sessions"),
    el("div", { class: "row" }, chk("allow_new_sessions", m.allow_new_sessions, "Agents may start new sessions here (\"start a new Claude session called pokerbot\")")),
    el("div", { class: "row" }, chk("allow_api_sessions", m.allow_api_sessions, "Apps may start agent sessions here (Sessions API: MCP tokens with the \"start agent sessions\" scope)")),
    field("Codex app job folder", inp("api_codex_root", m.api_codex_root || "", { placeholder: "Blank for read-only" })),
    el("p", { class: "hint" }, "Codex only. Leave blank for read-only. A folder such as ~/kopyo-jobs lets apps run commands without prompts, use the network and write inside one job subfolder. Codex can still read files accessible to the SSH user."),
    el("p", { class: "hint" }, "Hermes runs as the SSH user. Its commands can access files outside the job folder. Use a dedicated account for untrusted jobs."),
    el("div", { class: "form2" },
      field("Model of new sessions", inp("new_session_model", m.new_session_model, { placeholder: "agent default" })),
      field("Permission mode of new sessions", sel("new_session_permission_mode", m.new_session_permission_mode, PERMS))),
    el("p", { class: "hint" }, "A new session runs the machine's agent type in a folder the agent names (created if missing), as this machine's SSH user. It shows up under Connections → tmux; the person who asked is connected to it."),
    el("div", { class: "row" }, el("button", { onclick: async () => {
      const d = formData(f);
      const r = await act(() => api("POST", "/api/agents/hostkey", { host: d.host, port: d.port }));
      if (confirm(`Trust this SSH host key for ${d.host}?\n\n${r.fingerprint}\n\nCompare it with: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub (on that host)`)) {
        hostKey = r.host_key; fp.textContent = `Host key confirmed: ${r.fingerprint} (saved when you press Save)`;
      }
    } }, "Fetch & confirm host key"), fp));
  modal(isNew ? "Add machine" : `Edit ${m.name}`, f, close => [
    isNew ? null : el("button", { class: "danger", onclick: async () => { if (confirm(`Remove ${m.name}?`)) { await act(() => api("DELETE", `/api/machines/${m.id}`), "Removed"); close(); route(); } } }, "Remove"),
    el("button", { class: "primary", onclick: async () => {
      const d = formData(f);
      d.host_key = hostKey;
      if (!d.host_key) { toast("Confirm the host key first", true); return; }
      await act(() => isNew ? api("POST", "/api/machines", d) : api("PUT", `/api/machines/${m.id}`, d), "Saved");
      close(); route();
    } }, "Save")].filter(Boolean));
}

function agentForm(a, data) {
  const isNew = !a;
  a = a || { name: "Jarvis", kind: (data.machines[0] || {}).agent_kind || "claude", machine_id: (data.machines[0] || {}).id || "", workdir: "~",
    native: true, tmux_session: "", model: "", effort: "medium", permission_mode: "auto", hermes_provider: "", extra_instructions: "",
    mcp_remote_port: 47801, reply_timeout: 300, context_limit_k: 200, enabled: true, autostart: true };
  const servers = el("div", {}, (a.mcp_servers || []).map(serverRow));
  const f = el("div", {},
    el("div", { class: "form2" },
      field("Name (how it introduces itself)", inp("name", a.name)),
      field("Agent", sel("kind", a.kind, [["claude", "Claude Code"], ["hermes", "Hermes Agent"], ["codex", "Codex"], ["antigravity", "Antigravity"]])),
      field("Machine", sel("machine_id", a.machine_id, data.machines.map(m => [m.id, `${m.name} (${m.username}@${m.host})`]))),
      field("Working directory", inp("workdir", a.workdir)),
      field("Model", inp("model", a.model), "Leave blank for the provider default. Codex uses a read-only sandbox."),
      field("Effort (Claude Code)", sel("effort", a.effort, [["", "default"], ...EFFORTS])),
      field("Permission mode", sel("permission_mode", a.permission_mode, PERMS), "Claude Code only. Trust a screen or phone under Speakers → Devices to answer supported approval requests."),
      field("Hermes provider (optional)", inp("hermes_provider", a.hermes_provider)),
      chk("native", a.native || a.kind === "codex" || a.kind === "antigravity", "Native connection (required for Codex and Antigravity)"),
      field("Legacy tmux session name", inp("tmux_session", a.tmux_session, { placeholder: "telerouter-<id>" })),
      field("MCP tunnel port on the agent host", num("mcp_remote_port", a.mcp_remote_port)),
      field("Answer timeout (s)", num("reply_timeout", a.reply_timeout)),
      field("Context limit (k tokens)", num("context_limit_k", a.context_limit_k ?? 200, { min: 0, max: 2000 }), "Native conversations compact automatically after a reply over the limit. 200 = 200k tokens; 0 = off.")),
    field("Extra instructions for voice requests", el("textarea", { name: "extra_instructions" }, a.extra_instructions)),
    el("h3", {}, "Extra MCP servers"),
    el("p", { class: "hint" }, "Other tools the agent gets, e.g. Home Assistant (Settings → Devices & services → add \"Model Context Protocol Server\", then a long-lived access token from your HA profile). HTTPS only; the token is sent as a Bearer header and is never shown again."),
    servers,
    el("div", { class: "row" },
      el("button", { onclick: () => servers.append(serverRow({ name: "home-assistant", url: "", description: "Home Assistant: lights, switches, covers, climate, media and sensors", enabled: true, auto_approve: true })) }, "Add Home Assistant"),
      el("button", { onclick: () => servers.append(serverRow({ name: "ir-remote", url: "https://homeassistant.local:8098/mcp", description: "Zigbee IR Remote: room climate (target temperature, humidity, on/off) and IR remote buttons (AC, TV)", enabled: true, auto_approve: true })) }, "Add Zigbee IR Remote"),
      el("button", { onclick: () => servers.append(serverRow({ name: "", url: "", description: "", enabled: true, auto_approve: true })) }, "Add other MCP server")),
    el("div", { class: "row" }, chk("enabled", a.enabled, "Enabled"), chk("autostart", a.autostart, "Start the tmux session automatically")));
  modal(isNew ? "Add agent" : `Edit ${a.name}`, f, close => [el("button", { class: "primary", onclick: async () => {
    const d = formData(f);
    for (const k of Object.keys(d)) if (k.startsWith("srv_")) delete d[k];
    d.mcp_servers = [...servers.children].map(r => ({
      name: $("[data-k=name]", r).value.trim(), url: $("[data-k=url]", r).value.trim(), token: $("[data-k=token]", r).value,
      description: $("[data-k=description]", r).value, enabled: $("[data-k=enabled]", r).checked,
      auto_approve: $("[data-k=auto_approve]", r).checked, tls_ca: $("[data-k=tls_ca]", r).value })).filter(s => s.name || s.url);
    await act(() => isNew ? api("POST", "/api/agents", d) : api("PUT", `/api/agents/${a.id}`, d), "Saved");
    close(); route();
  } }, "Save")]);
}

// ---------------------------------------------------------------------------------------------- messages
async function messagesPage(main, telegram = false) {
  let last = 0, target = "default", choices = [], bots = [];
  const log = el("div", { class: "chatlog" });
  const picker = el("select", { name: "target", "aria-label": "Talk to" });
  const box = el("textarea", { name: "text", rows: 2, maxlength: 4000, placeholder: "Write to your assistant… (/session switches tmux session)", "aria-label": "Message" });
  const botsBox = el("div");
  const fill = () => {
    picker.replaceChildren(...choices.map(c => { const o = el("option", { value: c.key }, c.label); if (c.key === target) o.selected = true; return o; }));
  };
  const bubble = m => el("div", { class: "msg " + (m.dir === "in" ? "mine" : "theirs"), "data-id": m.id },
    el("div", { class: "meta" }, (m.dir === "in" ? (m.who || "you") : "agent") + " · " + m.channel + " · " + when(m.at)),
    el("div", { class: "txt" }, m.text),
    m.footer ? el("div", { class: "foot" }, m.footer) : null);
  const add = msgs => {
    const stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 40;
    for (const m of msgs) { if (m.id > last) { log.append(bubble(m)); last = m.id; } }
    if (stick) log.scrollTop = log.scrollHeight;
  };
  const send = async () => {
    const text = box.value.trim();
    if (!text) return;
    box.value = "";
    await act(() => api("POST", "/api/messages", { text }));
  };
  box.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send().catch(() => {}); } });
  picker.addEventListener("change", async () => {
    const r = await act(() => api("PUT", "/api/messages/target", { key: picker.value }), "Switched");
    target = r.target;
  });

  const drawBots = () => botsBox.replaceChildren(...(bots.length ? bots.map(botCard) : [el("p", { class: "hint" }, "No Telegram bot yet.")]));
  const reload = async () => {
    const d = await api("GET", "/api/messaging");
    bots = d.bots; choices = d.choices; target = d.target;
    if (telegram) drawBots();
    else fill();
    return d;
  };
  const botCard = b => el("div", { class: "card" },
    el("div", { class: "row" }, stateDot(b.state === "ok" ? "ready" : b.state === "error" ? "error" : "connecting"),
      el("strong", {}, b.name), b.username ? el("span", { class: "chip" }, "@" + b.username) : null,
      el("span", { class: "hint" }, b.state === "error" ? b.error : b.enabled ? b.state : "turned off")),
    el("p", { class: "hint" }, b.allowed_chats.length ? "Paired chats:" : "No chat is paired yet: only paired chats get an answer."),
    el("div", {}, b.allowed_chats.map(c => el("div", { class: "row" }, c.name || String(c.id),
      el("button", { class: "danger", onclick: async () => { if (confirm(`Unpair ${c.name || c.id}?`)) { await act(() => api("DELETE", `/api/messaging/bots/${b.id}/chats/${c.id}`), "Unpaired"); await reload(); } } }, "Unpair")))),
    el("div", { class: "row" },
      el("button", { onclick: async () => {
        const r = await act(() => api("POST", `/api/messaging/bots/${b.id}/pair`));
        alert(`Open Telegram, find @${r.username} and send:\n\n/start ${r.code}\n\nThe code works once, for ${Math.round(r.expires_in / 60)} minutes.`);
        setTimeout(() => reload().catch(() => {}), 15000);
      } }, "Pair a chat"),
      el("button", { onclick: async () => { await act(() => api("PUT", `/api/messaging/bots/${b.id}`, { enabled: !b.enabled }), b.enabled ? "Turned off" : "Turned on"); await reload(); } }, b.enabled ? "Turn off" : "Turn on"),
      el("button", { class: "danger", onclick: async () => { if (confirm(`Remove the bot ${b.name}?`)) { await act(() => api("DELETE", `/api/messaging/bots/${b.id}`), "Removed"); await reload(); } } }, "Remove")));
  const addForm = () => {
    const f = el("form", {}, el("div", { class: "form2" }, field("Name", inp("name", "Telegram bot")),
      field("Bot token", pwd("token", "123456789:AA…"), "From @BotFather (/newbot). Kept on the server and never shown again.")),
      el("button", { class: "primary", type: "submit" }, "Add bot"));
    f.addEventListener("submit", async e => {
      e.preventDefault();
      const d = Object.fromEntries(new FormData(f));
      await act(() => api("POST", "/api/messaging/bots", d), "Bot added");
      f.reset(); await reload();
    });
    return f;
  };

  if (telegram) {
    main.replaceChildren(
      el("h2", {}, "Telegram bots"),
      el("p", { class: "hint" }, "Create a bot with @BotFather, add its token here, then pair your own chat with the one-time code. Writing to the bot reaches your default assistant; /session lists tmux sessions and switches to one."),
      botsBox, el("div", { class: "card" }, el("h3", {}, "Add a bot"), addForm()));
    await reload();
    return;
  }
  main.replaceChildren(el("h1", {}, "Messages"),
    el("div", { class: "card" },
      el("div", { class: "row" }, el("span", {}, "Talking to"), picker),
      log,
      el("div", { class: "composer" }, box, el("button", { class: "primary", onclick: () => send().catch(() => {}) }, "Send")),
      el("p", { class: "hint" }, "Everything said in your Telegram chats shows up here too. Each answer ends with the tmux session it came from.")),
    el("a", { href: "#/integrations/telegram" }, "Manage Telegram bots"));
  const d = await reload();
  add(d.messages);
  log.scrollTop = log.scrollHeight;
  poll(main, async () => {
    const r = await api("GET", "/api/messages?after=" + last);
    add(r.messages);
    if (r.target !== target) { target = r.target; fill(); }
  }, 2500);
}

// ---------------------------------------------------------------------------------------------- shared memory
// What the owner's agents share: messages between them (so two agents on one server don't clash) and notes in
// folders they build themselves (servers/<host>/<lxc|vm>/<service>, repos/<repo>, ...). The agents use MCP tools;
// this page shows everything and lets you write, fix and restore.
async function memoryPage(main, rest) {
  const tab = rest[0] === "notes" ? "notes" : "messages";
  const tabs = el("div", { class: "tabs" },
    el("button", { class: tab === "messages" ? "on" : "", onclick: () => { location.hash = "#/memory/messages"; } }, "Agent messages"),
    el("button", { class: tab === "notes" ? "on" : "", onclick: () => { location.hash = "#/memory/notes"; } }, "Project notes"));
  const body = el("div");
  main.replaceChildren(el("h1", {}, "Shared memory"), tabs, body);
  if (tab === "notes") return memoryNotes(body, rest.slice(1).map(decodeURIComponent).join("/"));
  return memoryMessages(body);
}

function peerCard(a) {
  return el("div", { class: "peer" },
    el("div", { class: "row" }, el("span", { class: "dot" + (a.last_seen && Date.now() - Date.parse(a.last_seen) < 900000 ? " ok" : "") }),
      el("strong", {}, a.name), a.key.startsWith("agent:") ? el("span", { class: "chip" }, "telerouter agent") : null),
    el("div", { class: a.status ? "" : "hint" }, a.status || (a.name === "owner" ? "you" : "no status")),
    el("div", { class: "hint" }, a.name === "owner" ? "" : "last seen " + (a.last_seen ? ago(Date.parse(a.last_seen) / 1000) : "never")
      + (a.status_at ? " · status set " + ago(Date.parse(a.status_at) / 1000) : "")));
}

async function memoryMessages(box) {
  let last = 0, agents = [];
  const peers = el("div", { class: "peers" });
  const log = el("div", { class: "chatlog" });
  const to = el("select", { name: "to", "aria-label": "To" });
  const project = el("input", { type: "text", name: "project", maxlength: 120, placeholder: "about (optional): servers/pve1/ct-118, repos/telerouter…" });
  const text = el("textarea", { name: "text", rows: 2, maxlength: 4000, placeholder: "Write to your agents…", "aria-label": "Message" });
  let replyTo = null;
  const replying = el("div", { class: "hint hidden" });
  const fillTo = () => {
    const keep = to.value || "everyone";
    to.replaceChildren(el("option", { value: "everyone" }, "everyone"),
      ...agents.filter(a => a.name !== "owner").map(a => el("option", { value: a.name }, a.name)));
    to.value = [...to.options].some(o => o.value === keep) ? keep : "everyone";
  };
  const bubble = m => el("div", { class: "msg " + (m.from_key === "owner" ? "mine" : "theirs") },
    el("div", { class: "meta" }, `#${m.id} · ${m.from} → ${m.to}` + (m.project ? ` · ${m.project}` : "") + ` · ${when(m.at)}`
      + (m.reply_to ? ` · reply to #${m.reply_to}` : "")),
    el("div", { class: "txt" }, m.text),
    el("div", { class: "foot row" }, el("span", {}, m.read_by.length ? "read by " + m.read_by.join(", ") : "not read yet"),
      el("span", { class: "spacer" }),
      el("button", { class: "small", onclick: () => {
        replyTo = m.id; to.value = m.from_key === "owner" ? to.value : (agents.some(a => a.name === m.from) ? m.from : "everyone");
        project.value = m.project || ""; replying.textContent = `Replying to #${m.id} (${m.from})`; replying.classList.remove("hidden"); text.focus();
      } }, "Reply")));
  const add = msgs => {
    const stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 40;
    for (const m of msgs) { if (m.id > last) { log.append(bubble(m)); last = m.id; } }
    if (stick) log.scrollTop = log.scrollHeight;
  };
  const load = async () => {
    const r = await api("GET", "/api/memory/messages?after=" + last);
    agents = r.agents;
    peers.replaceChildren(...agents.map(peerCard));
    if (document.activeElement !== to) fillTo();
    add(r.messages);
  };
  const send = async () => {
    const t = text.value.trim();
    if (!t) return;
    await act(() => api("POST", "/api/memory/messages", { to: to.value, text: t, project: project.value.trim(), reply_to: replyTo }));
    text.value = ""; replyTo = null; replying.classList.add("hidden");
    await load();
  };
  text.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send().catch(() => {}); } });
  box.replaceChildren(
    el("div", { class: "card" }, el("h2", {}, "Agents"),
      el("p", { class: "hint" }, "Every agent that shares this memory and what it says it is working on. telerouter's own agents are in automatically; give any other agent (e.g. Claude Code or Hermes on another machine) an MCP token with “shared memory” under MCP access."),
      peers),
    el("div", { class: "card" }, el("h2", {}, "Messages between agents"),
      el("p", { class: "hint" }, "Agents write here before touching something another agent works on (send_agent_message) and read their new messages with read_agent_messages. You see every message and who has read it; yours go to the agents the same way."),
      log, replying,
      el("div", { class: "row" }, el("span", {}, "To"), to, project),
      el("div", { class: "composer" }, text, el("button", { class: "primary", onclick: () => send().catch(() => {}) }, "Send"))));
  await load();
  log.scrollTop = log.scrollHeight;
  poll(box, load, 4000);
}

async function memoryNotes(box, path) {
  const [st, folder] = await Promise.all([api("GET", "/api/memory"), path ? api("GET", "/api/memory/folder?path=" + encodeURIComponent(path)).catch(() => null) : api("GET", "/api/memory/folder")]);
  if (path && !folder) { location.hash = "#/memory/notes"; return; }
  const go = p => { location.hash = "#/memory/notes" + (p ? "/" + p.split("/").map(encodeURIComponent).join("/") : ""); };
  const view = el("div");

  // folder tree (all folders, indented; the open folder's parents are highlighted)
  const tree = el("div", { class: "tree" },
    el("a", { href: "#/memory/notes", class: path === "" ? "on" : "" }, "/ (top level)"),
    st.folders.map(f => {
      const depth = f.path.split("/").length - 1;
      return el("a", { href: "#/memory/notes/" + f.path.split("/").map(encodeURIComponent).join("/"), class: "d" + Math.min(depth, 6) + (f.path === path ? " on" : path.startsWith(f.path + "/") ? " up" : ""), title: f.description || f.path },
        f.path.split("/").pop(), f.notes ? el("span", { class: "muted" }, " · " + f.notes) : null);
    }));

  const q = el("input", { type: "search", name: "q", placeholder: "Search notes…", "aria-label": "Search notes" });
  q.addEventListener("keydown", async e => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    if (!q.value.trim()) { showFolder(); return; }
    const r = await act(() => api("GET", "/api/memory/search?q=" + encodeURIComponent(q.value) + "&folder=" + encodeURIComponent(path)));
    view.replaceChildren(el("div", { class: "card" }, el("h2", {}, `Search: ${q.value}` + (path ? ` in ${path}` : "")),
      r.notes.length ? r.notes.map(n => el("div", { class: "note-row", onclick: () => showNote(n.id) },
        el("strong", {}, n.title), el("span", { class: "muted" }, " · " + n.folder), el("div", { class: "hint" }, n.snippet)))
        : el("p", { class: "hint" }, "Nothing found."),
      el("button", { onclick: showFolder }, "Back")));
  });

  const crumbs = () => {
    const parts = path ? path.split("/") : [];
    return el("div", { class: "crumbs" }, el("a", { href: "#/memory/notes" }, "top"),
      parts.map((p, i) => [" / ", el("a", { href: "#/memory/notes/" + parts.slice(0, i + 1).map(encodeURIComponent).join("/") }, p)]));
  };

  const newFolder = () => {
    const f = el("form", {}, field("Folder path", inp("path", path ? path + "/" : "", { required: true }), "Sub-folders with /, e.g. servers/pve1/ct-118-telerouter/telerouter. Missing parents are created."),
      field("Description", el("textarea", { name: "description", rows: 2, maxlength: 2000 })),
      el("button", { class: "primary", type: "submit" }, "Create"));
    const close = modal("New folder", f);
    f.addEventListener("submit", async e => { e.preventDefault(); const d = formData(f); const r = await act(() => api("POST", "/api/memory/folders", d), "Created"); close(); go(r.path); });
  };
  const editFolder = () => {
    const f = el("form", {}, field("Folder path", inp("new_path", path, { required: true }), "Change it to rename or move the folder with everything in it."),
      field("Description", el("textarea", { name: "description", rows: 3, maxlength: 2000, value: folder.description })),
      el("div", { class: "row" }, el("button", { class: "primary", type: "submit" }, "Save"), el("span", { class: "spacer" }),
        el("button", { class: "danger", type: "button", onclick: async () => {
          if (!confirm(`Delete ${path} and everything in it? Its notes go to the trash.`)) return;
          await act(() => api("POST", "/api/memory/folders/delete", { path }), "Deleted"); close(); go(path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : "");
        } }, "Delete folder")));
    const close = modal("Folder", f);
    f.addEventListener("submit", async e => { e.preventDefault(); const d = formData(f); const r = await act(() => api("PUT", "/api/memory/folders", { path, new_path: d.new_path, description: d.description }), "Saved"); close(); go(r.path); });
  };
  const editNote = n => {
    const isNew = !n;
    n = n || { folder: path, title: "", body: "" };
    const f = el("form", {}, el("div", { class: "form2" }, field("Title", inp("title", n.title, { required: true, maxlength: 120, placeholder: "e.g. architecture, changelog" })),
      field("Folder", inp("folder", n.folder))),
      field("Text (markdown)", el("textarea", { name: "body", class: "note-edit", maxlength: 100000, value: n.body })),
      el("button", { class: "primary", type: "submit" }, isNew ? "Create" : "Save"));
    const close = modal(isNew ? "New note" : "Edit note", f);
    f.addEventListener("submit", async e => {
      e.preventDefault();
      const d = formData(f);
      const r = isNew ? await act(() => api("POST", "/api/memory/notes", d), "Created")
        : await act(() => api("PUT", `/api/memory/notes/${n.id}`, { ...d, version: n.version }), "Saved");
      close();
      if (r.folder !== path) go(r.folder); else { await refreshFolder(); showNote(r.id); }
    });
  };

  let cur = folder;
  const refreshFolder = async () => { cur = await api("GET", "/api/memory/folder?path=" + encodeURIComponent(path)); };
  function showFolder() {
    const f = cur;
    view.replaceChildren(el("div", { class: "card" },
      el("div", { class: "row" }, crumbs(), el("span", { class: "spacer" }),
        path ? el("button", { class: "small", onclick: editFolder }, "Edit folder") : null,
        el("button", { class: "small", onclick: newFolder }, "New folder"),
        el("button", { class: "small primary", onclick: () => editNote(null) }, "New note")),
      f.description ? el("p", { class: "desc" }, f.description) : null,
      f.folders.length ? el("div", { class: "subfolders" }, f.folders.map(s => el("a", { class: "button small", href: "#/memory/notes/" + s.path.split("/").map(encodeURIComponent).join("/") },
        "📁 " + s.path.split("/").pop() + (s.notes_inside ? ` (${s.notes_inside})` : "")))) : null,
      f.notes.length ? f.notes.map(n => el("div", { class: "note-row", onclick: () => showNote(n.id) },
        el("strong", {}, n.title), el("span", { class: "muted" }, ` · v${n.version} · ${n.updated_by} · ${ago(n.updated)}`)))
        : el("p", { class: "hint" }, path ? "No notes in this folder yet." : "Notes live in folders: open or create one. Agents create their own too.")));
  }
  async function showNote(id) {
    const n = await act(() => api("GET", `/api/memory/notes/${id}`));
    const hist = el("div", { class: "hidden" }, el("h3", {}, "Earlier versions"),
      n.revisions.length ? n.revisions.map(r => el("div", { class: "note-row", onclick: async () => {
        const old = await act(() => api("GET", `/api/memory/notes/${id}/revisions/${r.version}`));
        modal(`${old.title} · version ${old.version}`, el("div", {}, el("p", { class: "hint" }, `${old.by} · ${when(old.at)} · in ${old.folder || "top level"}`),
          el("pre", { class: "note-body" }, old.body),
          el("button", { onclick: async () => {
            if (!confirm(`Put version ${old.version} back? The current text is kept as an earlier version.`)) return;
            await act(() => api("PUT", `/api/memory/notes/${id}`, { body: old.body, version: n.version }), "Restored");
            document.querySelector(".modal-bg")?.remove(); showNote(id);
          } }, "Restore this version")));
      } }, `v${r.version} · ${r.by} · ${when(r.at)} · ${r.size} characters`))
        : el("p", { class: "hint" }, "No earlier versions."));
    view.replaceChildren(el("div", { class: "card" },
      el("div", { class: "row" }, crumbs(), el("span", { class: "spacer" }), el("button", { class: "small", onclick: showFolder }, "Back")),
      el("h2", { class: "note-title" }, n.title),
      el("p", { class: "hint" }, `version ${n.version} · changed by ${n.updated_by} ${ago(n.updated)} · created by ${n.created_by} ${ago(n.created)}`),
      el("pre", { class: "note-body" }, n.body || "(empty)"),
      el("div", { class: "row" },
        el("button", { class: "primary", onclick: () => editNote(n) }, "Edit"),
        el("button", { onclick: () => hist.classList.toggle("hidden") }, `History (${n.revisions.length})`),
        el("span", { class: "spacer" }),
        el("button", { class: "danger", onclick: async () => {
          if (!confirm(`Delete “${n.title}”? It stays in the trash for 30 days.`)) return;
          await act(() => api("DELETE", `/api/memory/notes/${id}`), "Moved to the trash"); await refreshFolder(); showFolder();
        } }, "Delete")),
      hist));
  }
  const showTrash = async () => {
    const r = await act(() => api("GET", "/api/memory/trash"));
    view.replaceChildren(el("div", { class: "card" }, el("h2", {}, "Trash"),
      el("p", { class: "hint" }, "Deleted notes stay here for 30 days."),
      r.notes.length ? r.notes.map(n => el("div", { class: "row note-row" }, el("strong", {}, n.title),
        el("span", { class: "muted" }, `${n.folder || "top level"} · deleted by ${n.deleted_by} ${ago(n.deleted)}`), el("span", { class: "spacer" }),
        el("button", { class: "small", onclick: async () => { const x = await act(() => api("POST", `/api/memory/notes/${n.id}/restore`), "Restored"); go(x.folder); } }, "Restore")))
        : el("p", { class: "hint" }, "Empty."),
      el("button", { onclick: showFolder }, "Back")));
  };

  box.replaceChildren(el("div", { class: "notes-layout" },
    el("div", { class: "card notes-side" }, q, tree,
      el("div", { class: "row" }, el("button", { class: "small", onclick: newFolder }, "New folder"), el("button", { class: "small", onclick: showTrash }, `Trash (${st.stats.trash})`)),
      el("p", { class: "hint" }, `${st.stats.notes} notes in ${st.stats.folders} folders`)),
    view));
  showFolder();
}

// ---------------------------------------------------------------------------------------------- scheduled tasks
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const MODEL_SHOWN = 200;

// "opus 5.5" finds claude-opus-5-5 and explabs:claude-opus-5.5: every typed word must appear, ignoring - . _ : / and case
const squash = x => x.toLowerCase().replace(/[-._:/\s]+/g, "");
function modelMatches(models, query) {
  const words = query.trim().split(/\s+/).map(squash).filter(Boolean);
  if (!words.length) return models;
  const whole = words.join("");
  const found = models.filter(m => { const s = squash(m); return words.every(w => s.includes(w)); });
  // the words together ("opus5" in claude-opus-5-5) before scattered ones (claude-opus-4-5)
  return [...found.filter(m => squash(m).includes(whole)), ...found.filter(m => !squash(m).includes(whole))];
}

// A text box with a list of models under it: shows them all on focus, narrows them while typing; any name can be typed.
function modelPicker(name, value, allowDefault = true) {
  const input = inp(name, value, { autocomplete: "off", spellcheck: "false", maxlength: 80, role: "combobox", "aria-autocomplete": "list" });
  const list = el("div", { class: "combo-list hidden", role: "listbox" });
  let models = [], note = "", items = [], active = -1;
  function pick(v) { input.value = v; close(); input.dispatchEvent(new Event("change")); }
  function close() { list.classList.add("hidden"); active = -1; }
  function mark(i) {
    items.forEach((x, j) => x.classList.toggle("active", j === i)); active = i;
    if (items[i]) items[i].scrollIntoView({ block: "nearest" });
  }
  function render() {
    const found = modelMatches(models, input.value);
    const row = m => { const [p, n] = m.includes(":") ? [m.slice(0, m.indexOf(":")), m.slice(m.indexOf(":") + 1)] : ["", m];
      return el("div", { class: "combo-item", role: "option", onmousedown: e => { e.preventDefault(); pick(m); } }, p ? el("span", { class: "muted" }, p + " · ") : "", n); };
    items = [];
    const kids = [];
    if (allowDefault && !input.value.trim()) { const d = el("div", { class: "combo-item", role: "option", onmousedown: e => { e.preventDefault(); pick(""); } }, el("span", { class: "muted" }, "default (leave empty)")); kids.push(d); items.push(d); }
    const shown = found.slice(0, MODEL_SHOWN).map(row);
    items.push(...shown); kids.push(...shown);
    const head = note || (input.value.trim() ? `${found.length} of ${models.length} models match` : `${models.length} models · type to narrow`);
    if (found.length > MODEL_SHOWN) kids.push(el("div", { class: "combo-note" }, `${found.length - MODEL_SHOWN} more: keep typing`));
    if (!found.length && models.length) kids.push(el("div", { class: "combo-note" }, "No match: the name is used as typed."));
    list.replaceChildren(el("div", { class: "combo-note" }, head), ...kids);
    list.classList.remove("hidden"); active = -1;
  }
  input.addEventListener("focus", render);
  input.addEventListener("input", render);
  input.addEventListener("blur", () => setTimeout(close, 150));
  input.addEventListener("keydown", e => {
    if (list.classList.contains("hidden")) { if (e.key === "ArrowDown") { render(); e.preventDefault(); } return; }
    if (e.key === "ArrowDown") { mark(Math.min(active + 1, items.length - 1)); e.preventDefault(); }
    else if (e.key === "ArrowUp") { mark(Math.max(active - 1, 0)); e.preventDefault(); }
    else if (e.key === "Enter" && active >= 0) { items[active].dispatchEvent(new MouseEvent("mousedown")); e.preventDefault(); }
    else if (e.key === "Escape") { close(); e.stopPropagation(); }
  });
  return { el: el("div", { class: "combo" }, input, list), input,
    set(list_, note_) { models = list_; note = note_ || ""; if (document.activeElement === input) render(); } };
}

const TASK_REPEAT = [["always", "Persistent · each turn"], ["continuous", "Persistent · continuous"], ["week", "Persistent · weekly"], ["once", "One-time"]];

// the task cards and their form; noWaste: only the Usage page's no waste tasks, which have no clock and run in sessions
function taskBoard(noWaste, getWasteRules) {
  const list = el("div");
  let data, other = 0;
  const agentName = () => (data.agents.find(a => a.id === data.default_agent_id) || data.agents[0] || { name: "the agent" }).name;
  async function load() {
    data = await api("GET", "/api/tasks");
    const mine = data.tasks.filter(t => (t.schedule === "nowaste") === noWaste);
    other = data.tasks.length - mine.length;
    if (noWaste) {
      for (const [provider, box] of Object.entries(queues)) {
        const tasks = mine.filter(t => t.queue === provider);
        const machines = machinesFor(provider);
        box.replaceChildren(
          el("div", { class: "row" }, ...[["once", "+ One-time"], ["always", "+ Persistent"]].map(([repeat, label]) =>
            el("button", { disabled: !machines.length, onclick: () => taskForm(null, provider, repeat) }, label))),
          !machines.length ? el("p", { class: "hint" }, "Add a matching machine in Agents & machines to create tasks.") :
            !tasks.length ? el("p", { class: "hint" }, "No tasks queued.") : "",
          ...tasks.map(queueRow));
      }
      list.replaceChildren(...mine.filter(t => !t.queue).map(taskCard));
      return;
    }
    list.replaceChildren(...(mine.length ? mine.map(taskCard) : [el("div", { class: "card" }, "No scheduled task yet.")]),
      other ? el("p", { class: "hint" }, `${other} no waste task${other > 1 ? "s are" : " is"} on the `, el("a", { href: "#/usage" }, "Usage page"), ".") : "");
  }
  const queues = {};
  if (noWaste) for (const p of U_WASTE_ORDER) queues[p] = el("div", { class: "u-queue" });
  const machinesFor = provider => data.machines.filter(m => m.agent_kind === (provider === "antigravity_3p" ? "antigravity" : provider));
  function queueRow(t, index, tasks) {
    const move = (delta, label, icon) => el("button", {
      disabled: !tasks[index + delta], "aria-label": `Move ${t.name} ${label}`, title: "Move " + label,
      onclick: async () => {
        const ids = tasks.map(x => x.id);
        ids.splice(index + delta, 0, ...ids.splice(index, 1));
        await act(() => api("PUT", `/api/usage/no-waste/${t.queue}/order`, ids));
        await load();
      }
    }, icon);
    const state = t.running ? (t.running_count > 1 ? `Running ×${t.running_count}` : "Running") : !t.enabled ? "Off" : t.runs[0]?.status;
    return el("div", { class: "u-entry" }, el("span", { class: "muted" }, index + 1),
      el("details", {}, el("summary", {}, el("strong", {}, t.name),
        el("span", { class: "hint" }, TASK_REPEAT.find(([k]) => k === t.repeat)[1], state ? " · " + state : "")), taskCard(t)),
      move(-1, "up", "↑"), move(1, "down", "↓"));
  }
  function taskCard(t) {
    const status = t.running ? "thinking" : t.enabled ? "ready" : "disabled";
    return el("div", { class: "card" },
      el("div", { class: "row" }, stateDot(status), el("h2", {}, t.name), el("span", { class: "chip" }, t.schedule_text),
        el("span", { class: "chip" }, t.where), t.target === "task_session" && t.context_limit_k ? el("span", { class: "chip" }, `context limit ${t.context_limit_k}k`) : "",
        t.target !== "agent" && t.model ? el("span", { class: "chip" }, `model ${t.model}`) : "",
        t.enabled ? "" : el("span", { class: "chip warn" }, "off"), el("span", { class: "spacer" }),
        t.running ? el("button", { onclick: async () => { await act(() => api("POST", `/api/tasks/${t.id}/stop`), "Stop requested"); load(); } }, t.running_count > 1 ? `Stop all (${t.running_count})` : "Stop run")
          : el("button", { onclick: async () => { await act(() => api("POST", `/api/tasks/${t.id}/run`), "Started"); load(); } }, "Run now"),
        ...(t.native_context && !t.running ? ["compact", "clear"].map(mode => el("button", { onclick: async () => {
          if (mode === "clear" && !confirm("Start this task fresh without keeping a summary?")) return;
          await act(() => api("POST", `/api/tasks/${t.id}/context/${mode}`), mode === "clear" ? "Context cleared" : "Summary saved");
          await load();
        } }, mode === "clear" ? "Clear context" : "Compact context")) : []),
        el("button", { onclick: () => taskForm(t) }, "Edit"),
        el("button", { onclick: async () => { await act(() => api("PUT", `/api/tasks/${t.id}`, { enabled: !t.enabled }), t.enabled ? "Turned off" : "Turned on"); load(); } }, t.enabled ? "Turn off" : "Turn on"),
        el("button", { class: "danger", onclick: async () => { if (confirm(`Remove the task ${t.name}? Its sessions stay available.`)) { await act(() => api("DELETE", `/api/tasks/${t.id}`), "Removed"); load(); } } }, "Remove")),
      el("p", { class: "hint" }, t.running ? (t.running_count > 1 ? `Running now (${t.running_count} sessions). ` : "Running now. ") : "", t.next ? `Next run: ${t.next_local}${t.timezone !== Intl.DateTimeFormat().resolvedOptions().timeZone ? " (" + t.timezone + ")" : ""}` : noWaste ? "" : "No next run.",
        t.sessions.length && t.target !== "agent" ? `${noWaste ? "Sessions" : " · sessions"}: ${t.sessions.join(", ")}` : ""),
      el("p", { class: "muted" }, t.prompt.length > 240 ? t.prompt.slice(0, 240) + "…" : t.prompt),
      t.run_limit_pct || t.week_limit_pct ? el("p", { class: "hint" },
        [t.run_limit_pct ? t.run_limit_pct + "% per run" : "", t.week_limit_pct ? t.week_limit_pct + "% per week" : "",
         t.adaptive_budget && t.run_limit_pct ? "Spike adjustment on" : ""].filter(Boolean).join(" · ")) : "",
      t.runs.length ? el("table", {}, el("tr", {}, ["Started", "Result", "Took", "Answer"].map(x => el("th", {}, x))),
        t.runs.map(r => el("tr", {},
          el("td", {}, when(r.started), r.trigger === "manual" ? el("span", { class: "muted" }, " (by hand)") : ""),
          el("td", {}, el("span", { class: "chip " + (r.status === "ok" ? "ok" : r.status === "running" || r.status === "stopped" ? "warn" : "bad") }, r.status),
            r.session ? el("div", { class: "muted mono" }, r.session) : "",
            r.model || r.effort || r.parallel ? el("div", { class: "muted" }, [r.model, r.effort ? `${r.effort} effort` : "", r.parallel ? "parallel" : ""].filter(Boolean).join(" · ")) : "",
            r.run_used !== undefined ? el("div", { class: "muted" },
              `${r.run_used}% run · ${r.week_used}% week`, r.week_reset ? " · resets " + when(r.week_reset) : "",
              r.budget_confidence !== undefined ? ` · confidence ${r.budget_confidence}%` : "",
              r.budget_median ? ` · median ${Number(r.budget_median.toFixed(3))}%` : "",
              r.budget_extra ? ` · spike extension +${r.budget_extra}%` : "") : "",
            r.budget_note ? el("div", { class: "muted" }, r.budget_note) : "",
            r.context_k !== undefined ? el("div", { class: "muted" }, `context ${r.context_k}k`) : ""),
          el("td", {}, r.ended ? `${Math.max(1, Math.round((r.ended - r.started) / 60))} min` : ""),
          el("td", {}, r.error ? el("span", { class: "err" }, r.error) : "",
            r.reply ? (r.reply.length > 200 ? el("details", {}, el("summary", {}, r.reply.slice(0, 200) + "…"), el("pre", { class: "screen" }, r.reply)) : r.reply) : "",
            r.model_note ? el("div", { class: "muted" }, `model: ${r.model_note}`) : "",
            r.context_note ? el("div", { class: "muted" }, r.context_note) : "",
            r.messaged !== undefined ? el("div", { class: "muted" }, r.messaged ? `sent to Telegram (${r.messaged} chat${r.messaged > 1 ? "s" : ""})` : "no Telegram chat online; kept on the Messages page") : "",
            r.messaged_error ? el("div", { class: "muted" }, `Telegram message failed: ${r.messaged_error}`) : "")))) : null);
  }
  function taskForm(t, provider = t?.queue, repeat = "always") {
    const machines = noWaste && provider ? machinesFor(provider) : data.machines;
    const ag = provider?.startsWith("antigravity");
    const matches = model => (provider === "antigravity_3p" ? /^(claude|gpt)/i : /^gemini/i).test(model.trim().split("/").pop());
    const isNew = !t;
    const queueModel = noWaste && provider ? (getWasteRules?.()?.[provider]?.model || "") : "";
    t = t || { name: "", prompt: "", enabled: true, target: "agent", agent_id: "", machine_id: (machines[0] || {}).id || "", folder: "~",
      session_name: "", keep_sessions: 3, context_limit_k: 300, model: ag ? queueModel : "", schedule: "daily", times: ["09:00"], days: [], every_minutes: 60, at: "", cron: "",
      timezone: data.timezone, timeout_minutes: 60, calls: "agent", messages: "agent", repeat,
      ...(noWaste ? { target: "new_session", schedule: "nowaste", calls: "task", messages: "task" } : {}) };
    const box = (...kids) => el("div", {}, ...kids);
    const agentBox = box(data.agents.length > 1 ? field("Agent", sel("agent_id", t.agent_id || data.default_agent_id, data.agents.map(a => [a.id, a.name]))) : "",
      el("p", { class: "hint" }, "Typed into the agent's ongoing conversation: it remembers earlier runs and everything else you talked about. While a run is going on, voice requests to it get \"busy with the scheduled task\". It runs on the agent's own model (Agents & machines); to pick a model for a task, run it in a session."));
    const machineHint = el("p", { class: "hint" });
    const picker = modelPicker("model", t.model || "", !ag);
    const modelCache = {};
    const modelHint = el("span");
    const sessBox = box(el("div", { class: "form2" },
      field("Machine", sel("machine_id", t.machine_id, machines.map(m => [m.id, m.name]))),
      field("Folder", inp("folder", t.folder), "Created if missing."),
      field("Model", picker.el, modelHint)), machineHint);
    const newBox = box(field("Keep the sessions of the last … runs", num("keep_sessions", t.keep_sessions, { min: 1, max: 20 }), "Each run starts a fresh session (<name>-MMDD-HHMM); older ones are closed."));
    const ownBox = box(el("div", { class: "form2" },
      field("Session name", inp("session_name", t.session_name, { placeholder: t.tmux_name || "task-<name>" }), "Started on the first run, then reused."),
      field("Context limit (k tokens)", num("context_limit_k", t.context_limit_k, { min: 0, max: 2000 }), "Native sessions compact automatically at this limit. Legacy sessions get a reminder. Set 0 to disable.")),
      el("p", { class: "hint" }, "Above the advised size, after a run the agent gets a gentle reminder that its context is high and it may clear or compact it if it isn't working on something and doesn't need it. It's only a suggestion: the agent decides, and if it keeps its context it is reminded again only after its context grew another 10%."));
    const target = sel("target", t.target, [["agent", `In ${agentName()}'s conversation`], ["new_session", "A new session for every run"], ["task_session", "Its own session, kept between runs"]].slice(noWaste ? 1 : 0));
    const dayBoxes = DAYS.map((d, i) => chk(`day${i}`, t.days.includes(i), d));
    const dailyBox = box(field("Times of day", inp("times", t.times.join(", "), { placeholder: "09:00, 18:00" }), "24 h, separated by commas."),
      el("div", { class: "row" }, dayBoxes), el("p", { class: "hint" }, "No day ticked = every day."));
    const intervalBox = box(field("Every … minutes", num("every_minutes", t.every_minutes, { min: 5 }), "At least 5. Counted from when you save."));
    const onceBox = box(field("Date and time", el("input", { type: "datetime-local", name: "at", value: t.at })));
    const cronBox = box(field("Cron expression", inp("cron", t.cron, { placeholder: "0 8 * * 1-5" }), "minute hour day month weekday, e.g. 0 8 * * 1-5 = weekdays at 08:00, */30 * * * * = every 30 minutes."));
    const kind = sel("schedule", t.schedule, [["daily", "At times of day"], ["interval", "Every few minutes or hours"], ["once", "Once"], ["cron", "Cron expression"], ...(noWaste ? [["nowaste", "No waste"]] : [])]);
    async function loadModels(m) {
      if (modelCache[m.id]) return picker.set(modelCache[m.id].models, modelCache[m.id].note);
      picker.set([], "loading the models…");
      try {
        const r = await api("GET", `/api/machines/${m.id}/models`);
        modelCache[m.id] = { models: ag ? r.models.filter(matches) : r.models, note: r.complete ? "" : `${KIND_LABEL[m.agent_kind] || m.agent_kind} model list could not be read (machine offline?): type a name` };
      } catch (e) { modelCache[m.id] = { models: [], note: "could not load the models: type a name" }; }
      if ($("[name=machine_id]", sessBox).value === m.id) picker.set(modelCache[m.id].models, modelCache[m.id].note);
    }
    function sync() {
      agentBox.classList.toggle("hidden", target.value !== "agent");
      sessBox.classList.toggle("hidden", target.value === "agent");
      newBox.classList.toggle("hidden", target.value !== "new_session");
      ownBox.classList.toggle("hidden", target.value !== "task_session");
      const m = data.machines.find(x => x.id === $("[name=machine_id]", sessBox).value);
      const hermes = m && m.agent_kind === "hermes";
      const agy = m && m.agent_kind === "antigravity";
      picker.input.placeholder = ag ? (provider === "antigravity_3p" ? "Claude or GPT model" : "Gemini model") : queueModel ? `queue default (${queueModel})` : m?.agent_kind === "codex" ? "Codex default" : hermes ? "Hermes' default" : agy ? `machine default (${(m && m.new_session_model) || "Antigravity default"})` : `machine default (${(m && m.new_session_model) || "Claude Code's default"})`;
      modelHint.textContent = ag ? "Select a model for this quota. A model ID is required." : queueModel ? `Empty inherits this queue's default model (${queueModel}).` : m?.agent_kind === "codex" ? "Enter a Codex model or leave blank." : hermes ? "Hermes' models of the providers it has used, as provider:model. Empty = Hermes' default. A kept session switches with /model … --session."
        : agy ? "Click to see available Antigravity models, or type a model id. Empty = the machine's default."
        : "Click to see all models, or type part of a name (e.g. \"opus 5\"). Empty = the machine's model for new sessions. A kept session restarts on the new model and resumes its conversation.";
      if (m) loadModels(m);
      machineHint.textContent = m ? `Sessions run ${KIND_LABEL[m.agent_kind]} as the machine's SSH user, with its settings for new sessions (model ${m.new_session_model || "default"} unless the task picks one, permission mode ${m.new_session_permission_mode}; edit them under Agents & machines). Nobody can answer a permission prompt during a run, so use a mode that doesn't ask.${m.agent_kind === "hermes" ? " Hermes shows its context size only in panes at least 76 columns wide." : ""}` : "Add a machine under Agents & machines first.";
      for (const [v, b] of [["daily", dailyBox], ["interval", intervalBox], ["once", onceBox], ["cron", cronBox]]) b.classList.toggle("hidden", kind.value !== v);
    }
    const advanced = (...children) => noWaste
      ? el("details", {}, el("summary", {}, "Timeout, calls and messages"), ...children) : children;
    const f = el("div", {},
      el("div", { class: "form2" }, field("Name", inp("name", t.name, { placeholder: noWaste ? "e.g. tidy up the tests" : "e.g. morning mail summary" })), field("Where it runs", target)),
      field("What to do", el("textarea", { name: "prompt", rows: 5, placeholder: noWaste ? "e.g. Find untested code in this repo and write tests for it on a new branch." : "e.g. Check my mail and call me if anything is urgent." }, t.prompt)),
      agentBox, sessBox, newBox, ownBox,
      el("h3", {}, "Usage budget"),
      el("div", { class: "form2" },
        field("Limit per run (%)", num("run_limit_pct", t.run_limit_pct || "", { min: 0, max: 100, step: "any", placeholder: "Unlimited" })),
        field("Limit per week (%)", num("week_limit_pct", t.week_limit_pct || "", { min: 0, max: 100, step: "any", placeholder: "Unlimited" }))),
      el("p", { class: "hint" }, "Both use percentages of the full weekly quota. The weekly limit covers all runs of this task until the provider resets. Blank or 0 disables a limit. Requires Usage tracking and a weekly window for Claude, Codex or Antigravity. Other sessions can count and delayed readings can overshoot."),
      chk("adaptive_budget", t.adaptive_budget ?? false, "Allow a one-time extension for unusual spikes"),
      el("p", { class: "hint" }, "After three consistent runs, spikes at twice the median can extend the run budget. More consistent runs increase the allowance up to 50% of the run limit. Prompt edits lower confidence until new runs confirm the pattern. The weekly limit stays fixed."),
      noWaste ? field("How often", sel("repeat", t.repeat, TASK_REPEAT), "One-time switches off at start. Persistent tasks return to the back of the queue. Continuous tasks can repeat between rounds.") : [
        el("h3", {}, "When"),
        el("div", { class: "form2" }, field("Repeat", kind), field("Time zone", inp("timezone", t.timezone))),
        dailyBox, intervalBox, onceBox, cronBox],
      advanced(el("div", { class: "form2" }, field("Stop waiting after (minutes)", num("timeout_minutes", t.timeout_minutes, { min: 1 })),
        field("Calls about a run", sel("calls", t.calls, [["agent", "The agent's own rules decide"], ["task", "Only if the task asks for it"]]),
          "With its own rules, an agent that is told to call you when a scheduled check is done (e.g. in your CLAUDE.md) phones you after every run."),
        field("Telegram messages about a run", sel("messages", t.messages, [["agent", "The agent's own rules decide"], ["task", "Only if the task asks for it"], ["always", "Always send the result"]]),
          "Messages go to your paired Telegram chats (Integrations → Telegram). The agent sends them with send_message, which a session on a machine has only if its MCP token has the messaging scope. \"Always\" needs no token: telerouter sends the run's summary, or why it failed, itself."))),
      el("div", { class: "row" }, chk("enabled", t.enabled, "On")));
    target.addEventListener("change", sync); kind.addEventListener("change", sync);
    $("[name=machine_id]", sessBox).addEventListener("change", sync);
    sync();
    modal(isNew ? (noWaste ? repeat === "once" ? "New one-time task" : "New persistent task" : "New scheduled task") : `Edit ${t.name}`, f, close => [el("button", { class: "primary", onclick: async () => {
      const d = formData(f);
      d.run_limit_pct ??= 0;
      d.week_limit_pct ??= 0;
      if (ag && !matches(d.model)) return toast("Choose a model that matches this quota.", true);
      if (noWaste) d.schedule = "nowaste";
      else {
        d.days = DAYS.map((_, i) => d[`day${i}`] ? i : -1).filter(i => i >= 0);
        DAYS.forEach((_, i) => delete d[`day${i}`]);
        d.times = d.times.split(/[ ,;]+/).filter(Boolean);
      }
      await act(() => isNew ? api("POST", "/api/tasks", d) : api("PUT", `/api/tasks/${t.id}`, d), "Saved");
      close(); load();
    } }, "Save")]);
  }
  return { list, queues, load, add: () => taskForm(null), idle: () => ![list, ...Object.values(queues)].some(x => x.querySelector("details[open]")) };
}

async function tasksPage(main) {
  const { list, load, add, idle } = taskBoard(false);
  main.replaceChildren(el("h1", {}, "Scheduled tasks"),
    el("div", { class: "card" },
      el("p", { class: "hint" }, "A scheduled task sends its instructions to an agent at the times you pick and keeps the answer below. It runs in one of three places: the ongoing conversation of your assistant, a new session for every run (a fresh start each time), or a session of its own that it keeps between runs (it remembers earlier runs; you can give it an advised context size). Find sessions under Connections. Only terminal sessions support attaching. Tasks run during quiet hours too, but quiet hours still block their calls."),
      el("div", { class: "row" }, el("button", { class: "primary", onclick: add }, "New task"))),
    list);
  await load();
  poll(main, async () => { if (idle()) await load(); }, 10000);
}

// ---------------------------------------------------------------------------------------------- connections
const GROUPS = [["pbx", "Phone extensions", "PBX"], ["whatsapp", "WhatsApp", "wa2sip"], ["camera", "Cameras", "cam2sip"],
  ["tmux", "tmux sessions", "machines"]];
S.open = S.open || new Set();

async function connectionsPage(main) {
  const [data, spCfg, agentsCfg] = await Promise.all([api("GET", "/api/contacts"), api("GET", "/api/speakers"), api("GET", "/api/agents")]);
  const drafts = new Map();              // id -> changed fields
  const byId = new Map(data.contacts.map(c => [c.id, c]));
  const filter = inp("q", "", { placeholder: "Filter all connections…" });
  const groupsBox = el("div");
  const counter = el("span");
  const saveBtn = el("button", { class: "primary" }, "Save changes");
  const discardBtn = el("button", {}, "Discard");
  const bar = el("div", { class: "savebar hidden" }, counter, el("span", { class: "spacer" }), discardBtn, saveBtn);
  S.dirty = () => drafts.size > 0;
  const value = (c, k) => drafts.has(c.id) && k in drafts.get(c.id) ? drafts.get(c.id)[k] : c[k];
  function change(c, k, v) {
    const d = drafts.get(c.id) || {};
    if (v === c[k]) delete d[k]; else d[k] = v;
    if (Object.keys(d).length) drafts.set(c.id, d); else drafts.delete(c.id);
    bar.classList.toggle("hidden", !drafts.size);
    counter.textContent = `${drafts.size} connection${drafts.size === 1 ? "" : "s"} changed`;
  }
  const matches = c => { const q = filter.value.toLowerCase(); return !q || (c.alias + " " + c.name + " " + c.number + " " + c.description).toLowerCase().includes(q); };

  function row(c) {
    const text = (k, ph) => { const i = inp(k, value(c, k), { placeholder: ph }); i.addEventListener("input", () => change(c, k, i.value)); return i; };
    const vis = el("input", { type: "checkbox", checked: value(c, "enabled"), title: "visible to agents" });
    vis.addEventListener("change", () => change(c, "enabled", vis.checked));
    const canCall = !c.missing && spCfg.speakers.length;
    return el("tr", { class: c.missing ? "gone" : "" },
      el("td", {}, vis),
      el("td", {}, el("div", {}, c.name), el("div", { class: "muted" }, c.source_name + (c.missing ? " · gone" : ""))),
      el("td", {}, text("alias", c.name)),
      el("td", { class: "hide-sm" }, text("description", c.kind === "tmux" ? "what is this session for?" : "e.g. my father")),
      el("td", { class: "hide-sm mono" }, c.number || ""),
      el("td", {}, ["pbx", "whatsapp"].includes(c.kind) ? inboundPicker(c, spCfg, agentsCfg, value, change) : ""),
      el("td", {}, el("div", { class: "row" },
        canCall ? el("button", { class: "small", onclick: () => callDialog(c, spCfg) }, c.kind === "tmux" ? "Connect" : "Call") : "",
        c.source === "manual" || c.missing ? el("button", { class: "small danger", onclick: async () => {
          if (confirm(`Delete ${c.alias || c.name}?`)) { await act(() => api("DELETE", `/api/contacts/${c.id}`)); drafts.delete(c.id); route(); } } }, "Delete") : "")));
  }

  function draw() {
    groupsBox.replaceChildren(...GROUPS.map(([kind, title, src]) => {
      const all = data.contacts.filter(c => c.kind === kind);
      const shown = all.filter(matches);
      const visible = all.filter(c => value(c, "enabled") && !c.missing).length;
      const open = S.open.has(kind) || (filter.value && shown.length > 0);
      const setAll = on => { for (const c of shown) change(c, "enabled", on); draw(); };
      const head = el("div", { class: "row group-head" },
        el("button", { class: "small", onclick: () => { S.open.has(kind) ? S.open.delete(kind) : S.open.add(kind); draw(); } }, open ? "▾ Collapse" : "▸ Expand"),
        el("h2", {}, title), el("span", { class: "chip" }, `${all.length}`), el("span", { class: "muted" }, `${visible} visible to agents · from ${src}`),
        el("span", { class: "spacer" }),
        el("button", { class: "small", disabled: !shown.length, onclick: () => setAll(true) }, "Select all"),
        el("button", { class: "small", disabled: !shown.length, onclick: () => setAll(false) }, "Deselect all"));
      const body = open ? (shown.length ? el("div", { class: "table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Visible", "Name", "Referred name", "Notes for the agent", "Number", "When they call", ""].map((t, i) =>
          el("th", { class: [3, 4].includes(i) ? "hide-sm" : "" }, t)))),
        el("tbody", {}, shown.map(row)))) : el("p", { class: "hint" }, all.length ? "Nothing matches the filter." : emptyHint(kind))) : null;
      return el("div", { class: "card" }, head, kind === "pbx" && open ? addExtension() : null, body);
    }));
  }
  function emptyHint(kind) {
    return { pbx: "Add the extensions telerouter may call.", whatsapp: "Link wa2sip under Integrations.",
      camera: "Link cam2sip under Integrations.", tmux: "Add a machine under Agents & machines; its tmux sessions appear here." }[kind];
  }
  function addExtension() {
    const add = el("form", { class: "row" }, inp("name", "", { placeholder: "Name", required: true }), inp("number", "", { placeholder: "Extension, e.g. 1005", required: true }),
      inp("alias", "", { placeholder: "Referred name (optional)" }), el("button", { type: "submit" }, "Add extension"));
    add.addEventListener("submit", async e => { e.preventDefault(); await act(() => api("POST", "/api/contacts", formData(add)), "Added"); route(); });
    return add;
  }
  saveBtn.addEventListener("click", async () => {
    const changes = [...drafts.entries()].map(([id, d]) => ({ id, ...d }));
    const r = await act(() => api("PUT", "/api/contacts", { changes }), "Saved");
    for (const ch of changes) Object.assign(byId.get(ch.id), ch);
    drafts.clear(); bar.classList.add("hidden"); draw();
    return r;
  });
  discardBtn.addEventListener("click", () => { drafts.clear(); bar.classList.add("hidden"); draw(); });
  filter.addEventListener("input", draw);
  main.replaceChildren(el("h1", {}, "Connections"),
    el("p", { class: "hint" }, "Everything telerouter can connect you to. The referred name is what the agent sees and what you say (\"call dad\", \"connect me to the wa_logger tmux\"). Only ticked connections are visible to agents. Changes are saved together with the button at the bottom. New WhatsApp contacts start hidden until you tick them."),
    el("p", { class: "hint" }, "Contacts for normal calls from your phone's own SIM are kept on the phone, not here: ",
      APP ? el("a", { href: "telerouter-app://assistant" }, "This phone → Phone calls") : "in the Android app, This phone → Phone calls",
      ". Agents can use them only while you talk from that phone."),
    el("div", { class: "row" }, filter), groupsBox, bar);
  draw();
}

function inboundPicker(c, spCfg, agentsCfg, value, change) {
  const policy = sel("inbound", value(c, "inbound"), [["default", "default"], ["agent", "talk to agent"], ["client", "ring speaker"], ["reject", "reject"]]);
  const speaker = sel("inbound_client", value(c, "inbound_client"), [["", "which speaker?"], ...spCfg.speakers.filter(x => x.mic).map(x => [x.id, x.name])]);
  const agent = agentsCfg.agents.length > 1 ? sel("inbound_agent", value(c, "inbound_agent"), [["", "default agent"], ...agentsCfg.agents.map(x => [x.id, x.name])]) : null;
  const sync = () => { speaker.classList.toggle("hidden", policy.value !== "client"); if (agent) agent.classList.toggle("hidden", policy.value !== "agent"); };
  policy.addEventListener("change", () => { change(c, "inbound", policy.value); sync(); });
  speaker.addEventListener("change", () => change(c, "inbound_client", speaker.value));
  if (agent) agent.addEventListener("change", () => change(c, "inbound_agent", agent.value));
  sync();
  return el("div", {}, policy, speaker, agent);
}

function callDialog(c, spCfg) {
  const s = sel("speaker", "", spCfg.speakers.filter(x => x.mic).map(x => [x.id, x.name]));
  const tmux = c.kind === "tmux";
  modal(`${tmux ? "Connect to" : "Call"} ${c.alias || c.name}`, el("div", {}, field("Speaker", s),
    tmux ? el("p", { class: "hint" }, "The speaker then talks to this session (after the wake word) until you say \"back to Jarvis\".") : null),
    close => [el("button", { class: "primary", onclick: async () => {
      await act(() => api("POST", `/api/contacts/${c.id}/call`, { speaker_id: s.value }), tmux ? "Connected" : "Calling…"); close();
    } }, tmux ? "Connect" : "Call")]);
}

// ---------------------------------------------------------------------------------------------- integrations
const SERVICES = [
  ["pbx", "PBX", "Register a SIP extension for phone calls.", "calls"],
  ["sip", "WhatsApp & cameras", "Connect wa2sip and cam2sip bridges.", "voice"],
  ["telegram", "Telegram", "Pair chats and manage messaging bots.", "telegram"],
  ["gmail", "Gmail", "Connect mailboxes and configure Google sign-in.", "gmail"],
  ["classroom", "Google Classroom", "Link classes, assignments and drafts.", "screens"],
  ["external", "External MCP servers", "Share tools from Calendula and other servers.", "integrations"],
];
async function integrations(main, [key]) {
  const service = SERVICES.find(([id]) => id === key);
  const title = el("h1", {}, "Integrations");
  if (!service) {
    main.replaceChildren(title, el("p", { class: "intro" }, "Connect services here. Manage agent permissions in ", el("a", { href: "#/mcp" }, "MCP access"), "."),
      el("div", { class: "catalog" }, SERVICES.map(([id, label, description, symbol]) =>
        el("a", { class: "card", href: "#/integrations/" + id },
          el("div", { class: "row" }, icon(symbol), el("span", { class: "spacer" }), icon("arrow")),
          el("h2", {}, label), el("span", { class: "muted" }, description)))));
    return;
  }
  const body = el("div");
  main.replaceChildren(title, el("div", { class: "crumb" }, el("a", { href: "#/integrations" }, "All integrations"), " / ", service[1]), body);
  if (key === "telegram") return messagesPage(body, true);
  if (key === "external") body.append(externalCard(await api("GET", "/api/external-mcp")));
  else if (key === "gmail") body.append(gmailCard(await api("GET", "/api/gmail")));
  else if (key === "classroom") body.append(classroomCard(await api("GET", "/api/classroom")));
  else return sipSettings(body, key);
}

async function sipSettings(main, key) {

  if (key === "sip") return sipBridges(main);
  const [pbx, st, settings] = await Promise.all([api("GET", "/api/pbx"), api("GET", "/api/status"), api("GET", "/api/settings")]);
  const pf = el("div", { class: "form2" },
    field("PBX host", inp("host", pbx.host, { placeholder: "192.168.1.10" })), field("SIP port (UDP)", num("port", pbx.port)),
    field("Extension", inp("username", pbx.username)), field("Password", pwd("password", pbx.password_set ? "(unchanged)" : "")),
    field("Auth user (if different)", inp("auth_username", pbx.auth_username)), field("Domain (if different)", inp("domain", pbx.domain)),
    field("Caller name", inp("display_name", pbx.display_name)), field("Registration expiry (s)", num("expires", pbx.expires)));
  const pbxCard = el("div", { class: "card" },
    el("div", { class: "row" }, el("h2", {}, "PBX account"), stateDot(st.pbx.state), el("span", { class: "chip" }, st.pbx.state), st.pbx.error ? el("span", { class: "err" }, st.pbx.error) : ""),
    el("p", { class: "hint" }, `telerouter registers one extension (SIP over UDP, local port ${settings.sip_port}) to call extensions and to take calls. On FreePBX enable "Trust RPID/PAI" for nicer caller IDs. Incoming calls are accepted only from the PBX address.`),
    pf, chk("enabled", pbx.enabled, "Enabled"),
    el("div", { class: "row" }, el("button", { class: "primary", onclick: async () => {
      const d = formData(pbxCard); await act(() => api("PUT", "/api/pbx", d), "Saved"); setTimeout(route, 1500);
    } }, "Save"), el("button", { onclick: () => act(() => api("POST", "/api/pbx/register"), "Registering…") }, "Register now")));

  main.replaceChildren(pbxCard);
}

async function sipBridges(main) {
  const integ = await api("GET", "/api/integrations");
  const list = el("div", {}, integ.integrations.map(i => el("div", { class: "card" },
    el("div", { class: "row" }, stateDot(i.last_error ? "error" : i.last_sync ? "ready" : "connecting"), el("h2", {}, i.name || i.kind), el("span", { class: "chip" }, i.kind),
      el("span", { class: "muted mono" }, i.url), el("span", { class: "spacer" }), el("span", { class: "muted" }, `synced ${ago(i.last_sync)}`)),
    i.last_error ? el("p", { class: "err" }, i.last_error) : null,
    el("p", { class: "hint" }, i.tls_fingerprint ? `Pinned certificate sha256 ${i.tls_fingerprint}` : "Certificate checked against public CAs."),
    el("div", { class: "row" },
      el("button", { onclick: async () => { const r = await act(() => api("POST", `/api/integrations/${i.id}/sync`)); toast(`${r.targets} targets, ${r.added} new`); route(); } }, "Sync now"),
      i.kind === "wa2sip" ? chk("inbound", i.inbound, "Ring telerouter for incoming WhatsApp calls") : "",
      el("button", { onclick: () => integrationForm(i) }, "Edit"),
      el("span", { class: "spacer" }),
      el("button", { class: "danger", onclick: async () => { if (confirm("Remove this connection? Its contacts are marked as gone.")) { await act(() => api("DELETE", `/api/integrations/${i.id}`)); route(); } } }, "Remove")))));
  list.querySelectorAll("input[name=inbound]").forEach((cb, n) => cb.addEventListener("change", async () => {
    const i = integ.integrations.filter(x => x.kind === "wa2sip")[n];
    await act(() => api("PUT", `/api/integrations/${i.id}`, { inbound: cb.checked }), "Saved");
  }));
  main.replaceChildren(
    el("div", { class: "card" }, el("h2", {}, "wa2sip and cam2sip"),
      el("p", { class: "hint" }, "Link your wa2sip (WhatsApp calls) and cam2sip (camera intercom) instances. In their web UI open Settings → Integrations, create a telerouter token and paste it here. telerouter then lists their WhatsApp contacts and cameras, calls them directly over SIP (no PBX needed), and wa2sip can ring telerouter for incoming WhatsApp calls."),
      el("button", { class: "primary", onclick: () => integrationForm(null) }, "Add wa2sip / cam2sip")), list);
}

function integrationForm(i) {
  const isNew = !i;
  i = i || { kind: "wa2sip", name: "", url: "https://", token: "", tls_fingerprint: "", tls_cert: "", enabled: true, inbound: true };
  let cert = { pem: i.tls_cert, fingerprint: i.tls_fingerprint };
  const fp = el("div", { class: "hint" }, i.tls_fingerprint ? `Pinned: ${i.tls_fingerprint}` : "Not pinned: fetch and confirm the certificate (self-signed), or leave unpinned for a public certificate.");
  const f = el("div", {},
    el("div", { class: "form2" },
      field("Kind", isNew ? sel("kind", i.kind, [["wa2sip", "wa2sip (WhatsApp)"], ["cam2sip", "cam2sip (cameras)"]]) : el("div", {}, i.kind)),
      field("Name", inp("name", i.name, { placeholder: "e.g. Home WhatsApp" })),
      field("URL (https)", inp("url", i.url, { placeholder: "https://192.168.1.32:8493" })),
      field("Integration token", pwd("token", i.token_set ? "(unchanged)" : "from its Settings → Integrations"))),
    el("div", { class: "row" }, chk("enabled", i.enabled, "Enabled"),
      el("button", { onclick: async () => {
        const url = $("input[name=url]", f).value;
        const r = await act(() => api("POST", "/api/integrations/certificate", { url }));
        if (confirm(`Pin this certificate of ${url}?\n\nsha256 ${r.fingerprint}\n\nCompare it with the fingerprint shown in that app.`)) {
          cert = r; fp.textContent = `Pinned: ${r.fingerprint} (saved when you press Save)`;
        }
      } }, "Fetch & pin certificate")), fp);
  modal(isNew ? "Add connection" : `Edit ${i.name || i.kind}`, f, close => [el("button", { class: "primary", onclick: async () => {
    const d = formData(f);
    d.tls_cert = cert.pem || ""; d.tls_fingerprint = cert.fingerprint || "";
    if (!isNew) delete d.kind;
    await act(() => isNew ? api("POST", "/api/integrations", d) : api("PUT", `/api/integrations/${i.id}`, d), "Saved");
    close(); route();
  } }, "Save")]);
}

// ---------------------------------------------------------------------------------------------- voice & calls
async function voice(main) {
  const [settings, spCfg, ctCfg, clCfg] = await Promise.all([api("GET", "/api/settings"), api("GET", "/api/speakers"),
    api("GET", "/api/contacts").catch(() => ({ contacts: [] })), api("GET", "/api/clients").catch(() => ({ clients: [] }))]);
  let sp = { health: {}, wake_models: [], voices: [] };
  try { sp = await api("GET", "/api/speech"); } catch { }
  const v = settings.voice, c = settings.calls;
  const pbxContacts = (ctCfg.contacts || []).filter(x => x.kind === "pbx" && x.number);
  const wake = el("div", {}, (sp.wake_models.length ? sp.wake_models : v.wake_words.map(n => ({ name: n, phrase: n }))).map(m =>
    chk("ww_" + m.name, v.wake_words.includes(m.name), m.phrase)));
  const voices = sp.voices.length ? sel("tts_voice", v.tts_voice, sp.voices.map(x => [x.name, `${x.name}${x.installed ? "" : " (downloads on first use)"}`])) : inp("tts_voice", v.tts_voice);
  const vf = el("div", {},
    el("h3", {}, "Wake word"), wake, el("p", { class: "hint" }, "openWakeWord models. Custom .tflite models: put them in the wake-models volume and restart the openwakeword container."),
    el("div", { class: "form2" },
      field("Speech language", inp("language", v.language), "Whisper language code (en, tr, de…); empty = detect"),
      field("Voice", voices),
      field("Blip volume %", num("beep_volume", v.beep_volume, { min: 0, max: 100 })),
      field("Wait for speech after the blip (s)", num("listen_timeout", v.listen_timeout, { step: 0.5 })),
      field("Pause that ends a request (ms)", num("end_silence_ms", v.end_silence_ms, { step: 100 }), "Speakers. Whisper already starts at the first pause. If the sentence sounds unfinished, or more speech follows while it works, it waits up to 3 s more and joins it."),
      field("…on phone calls (ms)", num("phone_end_silence_ms", v.phone_end_silence_ms, { step: 100 })),
      field("Longest request (s)", num("max_utterance", v.max_utterance)),
      field("Speech detection threshold", num("vad_threshold", v.vad_threshold, { step: 0.05, min: 0.1, max: 0.95 }))),
    el("p", { class: "hint" }, "Names Whisper often mishears can be listed in WHISPER_PROMPT in the server's .env (restart the whisper container)."),
    el("div", { class: "row" }, chk("follow_up", v.follow_up, "Keep listening after an answer (no wake word for a follow-up)"), chk("thinking_cue", v.thinking_cue, "Soft tick while the agent works"),
      chk("wake_during_calls", v.wake_during_calls, "Wake word works during phone calls (off: a speaker that hears a call saying \"Hey Jarvis\" stays quiet)")),
    el("div", { class: "row" }, el("button", { class: "primary", onclick: async () => {
      const d = formData(vf);
      const ww = Object.keys(d).filter(k => k.startsWith("ww_") && d[k]).map(k => k.slice(3));
      const body = { wake_words: ww }; for (const k of ["language", "tts_voice", "beep_volume", "listen_timeout", "end_silence_ms", "phone_end_silence_ms", "max_utterance", "vad_threshold", "follow_up", "thinking_cue", "wake_during_calls"]) body[k] = d[k];
      await act(() => api("PUT", "/api/settings", { voice: body }), "Saved");
    } }, "Save"), el("button", { onclick: async () => {
      const blob = await act(() => api("POST", "/api/speech/preview", { text: "Hello! This is how I sound." }));
      new Audio(URL.createObjectURL(blob)).play();
    } }, "Preview voice (saved setting)")));
  const cf = el("div", {},
    el("div", { class: "form2" },
      field("Ring timeout (s)", num("ring_timeout", c.ring_timeout)),
      field("Known contacts calling in (policy 'default')", sel("inbound_default", c.inbound_default, [["reject", "reject"], ["agent", "talk to the agent"], ["client", "ring a speaker"]])),
      field("Speaker for 'ring a speaker'", sel("inbound_default_client", c.inbound_default_client, [["", "—"], ...spCfg.speakers.filter(x => x.mic).map(x => [x.id, x.name])])),
      field("Unknown callers", sel("unknown_callers", c.unknown_callers, [["reject", "reject"], ["agent", "talk to the agent (not recommended)"]])),
      field("Agent greeting", inp("agent_greeting", c.agent_greeting)),
      field("PIN before talking to the agent (DTMF)", inp("agent_call_pin", c.agent_call_pin, { placeholder: "none", inputmode: "numeric" })),
      field("Longest call (min)", num("max_call_minutes", c.max_call_minutes))),
    chk("announce_calls", c.announce_calls, "Say \"Calling …\" on the speaker before ringing"),
    chk("confirm_calls", c.confirm_calls, "Agents ask me \"Calling … (number), do you approve?\" and only call after my yes (not needed for my own extension under Ring me first)"),
    el("div", { class: "form2" },
      field("Ring me first", sel("ring_first_contact", c.ring_first_contact,
        [["", "— off —"], ...pbxContacts.map(x => [x.id, `${x.alias || x.name} (${x.number})`])]),
        "A call you ask for rings this extension first, and the person you asked for is dialled and connected when you answer — so \"call mom\" from the phone app is a normal phone call.")),
    chk("ring_first_on_phone", c.ring_first_on_phone, "Ring me first only when I ask from the phone app (home speakers keep the whole call on the speaker)"),
    el("div", {}, el("button", { class: "primary", onclick: async () => { await act(() => api("PUT", "/api/settings", { calls: formData(cf) }), "Saved"); } }, "Save")));
  const q = settings.quiet;
  const qStatus = el("div", { class: "hint" }, "…");
  const sensorBox = el("div", {}, (q.desk_sensors || []).map(id => chk("ds_" + id, true, id)));
  const qf = el("div", {},
    el("div", { class: "row" }, chk("enabled", q.enabled, "Quiet hours on"), chk("block_calls", q.block_calls, "Block calls (unless I'm at my desk)")),
    el("div", { class: "form2" },
      field("From", el("input", { type: "time", name: "start", value: q.start })),
      field("To", el("input", { type: "time", name: "end", value: q.end })),
      field("Time zone", inp("timezone", q.timezone), "e.g. Europe/Istanbul"),
      field("Don't speak answers that take longer than (min)", num("long_task_minutes", q.long_task_minutes, { min: 1 })),
      field("At the desk = motion within (min)", num("desk_hold_minutes", q.desk_hold_minutes, { min: 0 }))),
    el("h3", {}, "Desk sensors (Home Assistant)"),
    el("p", { class: "hint" }, "Motion/occupancy sensors that mean you're at your desk. telerouter uses the Home Assistant connection of your agent (Agents → Edit → Extra MCP servers)."),
    sensorBox,
    el("button", { class: "small", onclick: async () => {
      const r = await act(() => api("GET", "/api/quiet/sensors"));
      const chosen = new Set([...sensorBox.querySelectorAll("input:checked")].map(i => i.name.slice(3)));
      sensorBox.replaceChildren(...r.sensors.map(s => chk("ds_" + s.entity_id, chosen.has(s.entity_id), `${s.name} (${s.entity_id}, ${s.state})`)));
    } }, "Load sensors from Home Assistant"),
    el("div", { class: "row" }, el("button", { class: "primary", onclick: async () => {
      const d = formData(qf);
      const body = { enabled: d.enabled, block_calls: d.block_calls, start: d.start, end: d.end, timezone: d.timezone,
        long_task_minutes: d.long_task_minutes, desk_hold_minutes: d.desk_hold_minutes,
        desk_sensors: Object.keys(d).filter(k => k.startsWith("ds_") && d[k]).map(k => k.slice(3)) };
      await act(() => api("PUT", "/api/settings", { quiet: body }), "Saved"); refreshQ();
    } }, "Save"), qStatus));
  async function refreshQ() {
    try {
      const s = await api("GET", "/api/quiet/status");
      qStatus.textContent = (s.active ? "Quiet hours now. " : "Not quiet hours now. ") +
        (s.at_desk ? `At the desk (${s.desk_reason}). ` : s.desk_reason ? `Not at the desk (${s.desk_reason}). ` : "") +
        (s.calls_allowed ? "Calls ring." : "Calls are blocked.");
    } catch (x) { qStatus.textContent = x.message; }
  }
  refreshQ();
  // Who answers one "Hey Jarvis" that several devices heard: the saved order first, then phones, then the rest
  const platformOf = Object.fromEntries((clCfg.clients || []).map(x => [x.id, (x.platform || "").toLowerCase()]));
  const isPhone = x => (platformOf[x.mic] || "").startsWith("android");
  const listening = spCfg.speakers.filter(x => x.mic);
  const savedOrder = v.wake_order || [];
  const rank = x => { const i = savedOrder.indexOf(x.id); return i >= 0 ? i : savedOrder.length + (isPhone(x) ? 0 : 1); };
  let order = listening.slice().sort((a, b) => rank(a) - rank(b));
  const orderList = el("ol", { class: "wake-order" });
  const drawOrder = () => orderList.replaceChildren(...order.map((x, i) => el("li", {},
    el("span", { class: "wo-n" }, `${i + 1}.`), el("span", { class: "wo-name" }, x.name, isPhone(x) ? el("span", { class: "hint" }, " · phone") : ""),
    el("button", { class: "small", title: "Up", "aria-label": `Move ${x.name} up`, disabled: i === 0,
      onclick: () => { [order[i - 1], order[i]] = [order[i], order[i - 1]]; drawOrder(); } }, "↑"),
    el("button", { class: "small", title: "Down", "aria-label": `Move ${x.name} down`, disabled: i === order.length - 1,
      onclick: () => { [order[i + 1], order[i]] = [order[i], order[i + 1]]; drawOrder(); } }, "↓"))));
  drawOrder();
  const whoCard = el("div", { class: "card" }, el("h2", {}, "Who answers"),
    el("p", { class: "hint" }, "When several devices hear the same \"Hey Jarvis\" (within 4 s), the highest one in this list answers and the others stay quiet. A phone that stands down closes its assistant sheet (app 0.3.3 or newer)."),
    listening.length < 2 ? el("p", { class: "hint" }, "Only one speaker has a microphone.") : orderList,
    el("div", { class: "row" }, el("button", { class: "primary", onclick: async () => {
      await act(() => api("PUT", "/api/settings", { voice: { wake_order: order.map(x => x.id) } }), "Saved");
    } }, "Save order")));
  settingsTabs(main, "Voice & calls", [
    ["Voice",
    el("div", { class: "card" }, el("h2", {}, "Voice"), el("div", { class: "row" }, ["stt", "tts", "wake"].map(k => el("span", {}, stateDot(sp.health[k] ? "ready" : "down"), { stt: "Whisper", tts: "Piper", wake: "openWakeWord" }[k]))), vf)],
    ["Who answers", whoCard],
    ["Quiet hours", el("div", { class: "card" }, el("h2", {}, "Quiet hours"),
      el("p", { class: "hint" }, "During quiet hours speakers still answer quick requests (lights, mail, questions), but an answer that takes longer is not spoken: the agent keeps working silently. Calls are blocked: incoming calls are rejected and agents can't call you or talk through a speaker on their own, unless a desk sensor says you're at your desk. Calls you ask for yourself still work."),
      qf)],
    ["Calls", el("div", { class: "card" }, el("h2", {}, "Calls"), el("p", { class: "hint" }, "Who may reach your agent by phone: set it per contact on the Connections page. Caller IDs can be spoofed on some networks, so use a PIN if the PBX is reachable from outside."), cf)]]);
}

// ---------------------------------------------------------------------------------------------- MCP
async function mcp(main) {
  const [data, contactsD, spD, gd, cd] = await Promise.all([api("GET", "/api/mcp-tokens"), api("GET", "/api/contacts"), api("GET", "/api/speakers"), api("GET", "/api/gmail"), api("GET", "/api/classroom")]);
  const SC = [["contacts", "list contacts"], ["calls", "make calls"], ["speak", "talk on speakers"], ["clients", "list speakers"], ["messaging", "send text messages"], ["memory", "shared memory (notes + agent messages)"], ["sessions", "start agent sessions (Sessions API /v1, for apps like ADM)"]];
  // The same fields for a new token and for editing one (t = the token, or null for a new one).
  const tokenFields = t => {
    const all = l => !t || l.includes("*");
    // An edited token also lists the disabled contacts it holds, so saving does not drop them silently.
    const contacts = contactsD.contacts.filter(c => c.enabled || (t && t.contacts.includes(c.id)));
    return [el("div", { class: "form2" }, field("Name", inp("name", t ? t.name : "", { placeholder: "e.g. claude on my laptop", required: true }))),
      el("div", {}, SC.map(([k, label]) => chk("s_" + k, t ? t.scopes.includes(k) : true, label))),
      field("Contacts it may use", sel("contacts_mode", all(t && t.contacts) ? "*" : "pick", [["*", "all visible contacts"], ["pick", "only these…"]])),
      el("div", { class: "row" }, contacts.map(c => chk("c_" + c.id, !!t && t.contacts.includes(c.id), c.alias || c.name))),
      field("Speakers it may use", sel("clients_mode", all(t && t.clients) ? "*" : "pick", [["*", "all"], ["pick", "only these…"]])),
      el("div", { class: "row" }, spD.speakers.map(c => chk("k_" + c.id, !!t && t.clients.includes(c.id), c.name))),
      gmailFields(gd, t), classroomFields(cd, t)];
  };
  const tokenBody = root => {
    const d = formData(root);
    return { name: d.name, scopes: SC.map(s => s[0]).filter(k => d["s_" + k]),
      contacts: d.contacts_mode === "*" ? ["*"] : Object.keys(d).filter(k => k.startsWith("c_") && d[k]).map(k => k.slice(2)),
      clients: d.clients_mode === "*" ? ["*"] : Object.keys(d).filter(k => k.startsWith("k_") && d[k]).map(k => k.slice(2)),
      gmail: Object.fromEntries(gd.accounts.map(a => [a.id, gd.perms.map(p => p.id).filter(p => d[`g_${a.id}_${p}`])]).filter(([, v]) => v.length)),
      classroom: cd.accounts.filter(a => d[`cr_${a.id}`]).map(a => a.id),
      classroom_draft: cd.accounts.filter(a => d[`cr_${a.id}`] && d[`crd_${a.id}`]).map(a => a.id) };
  };
  const editToken = t => {
    const ef = el("form", {}, ...tokenFields(t),
      el("p", { class: "hint" }, "The token itself stays the same. A connected agent sees added or removed tools after it reconnects."));
    ef.addEventListener("submit", e => e.preventDefault());
    modal(`Edit ${t.name}`, ef, close => [el("button", { class: "primary", onclick: async () => {
      if (!ef.reportValidity()) return;
      await act(() => api("PUT", `/api/mcp-tokens/${t.id}`, tokenBody(ef)), "Saved"); close(); route();
    } }, "Save")]);
  };
  const f = el("form", {}, ...tokenFields(null), el("button", { class: "primary", type: "submit" }, "Create token"));
  f.addEventListener("submit", async e => {
    e.preventDefault();
    const body = tokenBody(f);
    const r = await act(() => api("POST", "/api/mcp-tokens", body));
    const caFile = "~/.config/telerouter/ca.pem";
    modal("Token created", el("div", {}, el("p", {}, "Copy it now: it is shown only once."), copyBox(r.token),
      el("h3", {}, "Claude Code"),
      copyBox(`mkdir -p ~/.config/telerouter && curl -fsSk --pinnedpubkey '${data.spki_pin}' ${location.origin}/ca.pem -o ${caFile}\n` +
        `claude mcp add --transport http telerouter ${data.url} --header "Authorization: Bearer ${r.token}"\n` +
        `# start claude with: NODE_EXTRA_CA_CERTS=${caFile} claude`),
      el("h3", {}, "Any MCP client (Streamable HTTP)"),
      copyBox(JSON.stringify({ mcpServers: { telerouter: { type: "http", url: data.url, headers: { Authorization: `Bearer ${r.token}` } } } }, null, 1)),
      el("p", { class: "hint" }, "telerouter's certificate is self-signed: trust its CA (/ca.pem, sha256 shown above) or put telerouter behind a reverse proxy with a public certificate.")));
    route();
  });
  main.replaceChildren(el("h1", {}, "MCP access"),
    el("div", { class: "card" }, el("h2", {}, "telerouter as an MCP server"),
      el("p", { class: "hint" }, `Any agent can use telerouter's tools (contacts, calls, speakers) at ${data.url} with a token. Agents that telerouter runs itself get their own token automatically.`)),
    el("p", { class: "intro" }, "Manage Gmail, Classroom and external MCP servers in ", el("a", { href: "#/integrations" }, "Integrations"), "."),
    el("div", { class: "card" }, el("h2", {}, "Tokens"), el("div", { class: "table-wrap" },
      el("table", {}, el("tr", {}, ["Name", "Scopes", "Contacts", "Speakers", "Gmail", "Classroom", "Last used", ""].map(t => el("th", {}, t))),
        data.tokens.map(t => el("tr", {}, el("td", {}, t.name, t.agent_id ? el("span", { class: "chip" }, "agent") : ""), el("td", {}, t.scopes.join(", ")),
          el("td", {}, t.contacts.includes("*") ? "all" : `${t.contacts.length}`), el("td", {}, t.clients.includes("*") ? "all" : `${t.clients.length}`),
          el("td", {}, gmailSummary(gd, t)),
          el("td", {}, classroomSummary(cd, t)),
          el("td", {}, ago(t.last_used)),
          el("td", {}, el("div", { class: "row" },
            el("button", { class: "small", onclick: () => editToken(t) }, "Edit"),
            t.agent_id ? null : el("button", { class: "small danger", onclick: async () => { if (confirm(`Revoke ${t.name}?`)) { await act(() => api("DELETE", `/api/mcp-tokens/${t.id}`), "Revoked"); route(); } } }, "Revoke")))))))),
    el("details", { class: "card" }, el("summary", {}, "New token"), f));
}

// External MCP servers: telerouter connects to them and passes their tools on to its tokens ("<name>__<tool>").
function externalCard(extD) {
  const tokName = id => (extD.tokens.find(t => t.id === id) || { name: "(removed token)" }).name;
  const shared = s => s.tokens.includes("*") ? "all tokens" : s.tokens.length ? s.tokens.map(tokName).join(", ") : "no token";
  const rows = extD.servers.map(s => el("tr", {},
    el("td", {}, stateDot(s.status === "off" ? "off" : s.status), " ", el("b", {}, s.name),
      el("div", { class: "hint mono ext-url" }, s.url)),
    el("td", {}, s.status === "error" ? el("span", { class: "err" }, s.error) : s.status === "connected" ?
      `${s.tools.filter(t => !t.hidden).length} of ${s.tools.length} tools` : s.status),
    el("td", {}, shared(s)),
    el("td", {}, el("div", { class: "row" },
      el("button", { class: "small", onclick: () => externalForm(s, extD) }, "Edit"),
      el("button", { class: "small", onclick: async () => { await act(() => api("POST", `/api/external-mcp/${s.id}/refresh`), "Refreshed"); route(); } }, "Refresh"),
      el("button", { class: "small danger", onclick: async () => { if (confirm(`Remove ${s.name}? Agents lose its tools.`)) { await act(() => api("DELETE", `/api/external-mcp/${s.id}`), "Removed"); route(); } } }, "Remove")))));
  return el("div", { class: "card" }, el("h2", {}, "External MCP servers"),
    el("p", { class: "hint" }, "telerouter connects to these servers and passes their tools on to the MCP tokens you choose, as name__tool. Agents that already use telerouter get them without any change; a running agent sees new tools after it reconnects (restart it, or /mcp → reconnect in Claude Code). The server's own token stays in telerouter."),
    extD.servers.length ? el("div", { class: "table-wrap" }, el("table", {},
      el("tr", {}, ["Server", "Tools", "Shared with", ""].map(t => el("th", {}, t))), rows)) : el("p", { class: "muted" }, "None yet."),
    el("button", { class: "primary", onclick: () => externalForm(null, extD) }, "Add external MCP server"));
}

function externalForm(s, extD) {
  const isNew = !s;
  s = s || { name: "", url: "", description: "", enabled: true, tls_ca: "", tokens: ["*"], hidden_tools: [], tools: [], token_set: false };
  let ca = s.tls_ca || "";
  const caNote = el("span", { class: "hint" }, ca ? "Its own certificate is pinned." : "Public certificate (or none pinned).");
  const f = el("form", {},
    el("div", { class: "form2" },
      field("Name (tool prefix)", inp("name", s.name, { placeholder: "e.g. ha", required: true }), "Short: tools are named name__tool"),
      field("URL (Streamable HTTP)", inp("url", s.url, { placeholder: "https://host:port/mcp", required: true })),
      field("Token (sent as Bearer)", pwd("token", s.token_set ? "(unchanged)" : "optional")),
      field("What it is for (told to the agents)", inp("description", s.description, { placeholder: "e.g. lights, switches, sensors" }))),
    el("div", { class: "row" }, chk("enabled", s.enabled, "Enabled"),
      s.token_set ? chk("clear_token", false, "Remove the stored token") : null),
    el("div", { class: "row" }, el("button", { type: "button", class: "small", onclick: async () => {
      const url = f.querySelector("[name=url]").value.trim();
      const r = await act(() => api("POST", "/api/agents/mcp-certificate", { url }));
      if (confirm(`Trust this certificate for ${url}?\n\nSHA-256 ${r.fingerprint}\n\nCompare it with the fingerprint the server shows.`)) {
        ca = r.pem; caNote.textContent = `Pinned: ${r.fingerprint.slice(0, 23)}… (saved when you press Save)`;
      }
    } }, "Fetch & pin its certificate"), ca ? el("button", { type: "button", class: "small", onclick: () => { ca = ""; caNote.textContent = "Pin removed (saved when you press Save)."; } }, "Remove pin") : null, caNote),
    el("h3", {}, "Shared with"),
    field("MCP tokens that get its tools", sel("tokens_mode", s.tokens.includes("*") ? "*" : "pick", [["*", "all tokens (every agent with telerouter's MCP)"], ["pick", "only these…"]])),
    el("div", { class: "row" }, extD.tokens.map(t => chk("t_" + t.id, s.tokens.includes(t.id), t.name + (t.agent ? " (agent)" : "")))),
    s.tools.length ? el("div", {}, el("h3", {}, "Tools passed on"),
      el("p", { class: "hint" }, "Untick a tool to keep it from the agents."),
      el("div", { class: "ext-tools" }, s.tools.map(t => el("div", {}, chk("x_" + t.name, !t.hidden, t.exposed),
        el("div", { class: "hint" }, t.description))))) : null);
  f.addEventListener("submit", e => e.preventDefault());
  modal(isNew ? "Add external MCP server" : `Edit ${s.name}`, f, close => [el("button", { class: "primary", onclick: async () => {
    if (!f.reportValidity()) return;
    const d = formData(f);
    const body = { name: d.name, url: d.url, description: d.description, enabled: d.enabled, tls_ca: ca,
      tokens: d.tokens_mode === "*" ? ["*"] : extD.tokens.filter(t => d["t_" + t.id]).map(t => t.id),
      hidden_tools: s.tools.filter(t => !d["x_" + t.name]).map(t => t.name) };
    if (d.token) body.token = d.token;
    if (d.clear_token) body.clear_token = true;
    const r = await act(() => isNew ? api("POST", "/api/external-mcp", body) : api("PUT", `/api/external-mcp/${s.id}`, body));
    toast(r.status === "connected" ? `Connected: ${r.tools.length} tools` : r.status === "error" ? `Saved, but: ${r.error}` : "Saved", r.status === "error");
    close(); route();
  } }, "Save")]);
}

// Gmail: the owner connects accounts (Google OAuth with their own client); tokens get boxes per account.
function gmailSummary(gd, t) {
  const g = t.gmail || {};
  const parts = gd.accounts.filter(a => (g[a.id] || []).length).map(a => `${a.name || a.email}: ${g[a.id].join(", ")}`);
  return parts.length ? parts.join("; ") : el("span", { class: "muted" }, "none");
}

function gmailFields(gd, t) {
  if (!gd.accounts.length) return null;
  const mine = t && t.gmail ? t.gmail : {};
  return el("div", { class: "gmail-perms" }, el("h3", {}, "Gmail"),
    el("p", { class: "hint" }, "What this token may do in each connected account. Nothing ticked = no Gmail tools."),
    gd.accounts.map(a => el("div", { class: "gmail-acc" }, el("div", {}, el("b", {}, a.email), a.name ? ` (${a.name})` : ""),
      el("div", { class: "row" }, gd.perms.map(p => {
        const can = a.perms.includes(p.id);
        const box = el("input", { type: "checkbox", name: `g_${a.id}_${p.id}`, checked: (mine[a.id] || []).includes(p.id) && can, disabled: !can });
        return el("label", { class: "chk" + (can ? "" : " muted"), title: can ? "" : "Not granted when the account was connected: reconnect it with more access" },
          box, p.label);
      })))));
}

function gmailCard(gd) {
  const ready = gd.client_id && gd.client_secret_set;
  const ipRedirect = /^https:\/\/(\d{1,3}\.){3}\d{1,3}(:|\/)|^https:\/\/\[/.test(gd.effective_redirect_uri);
  const client = el("form", {},
    el("ol", { class: "hint steps" },
      el("li", {}, "In the Google Cloud console (console.cloud.google.com) create a project and enable the Gmail API."),
      el("li", {}, "OAuth consent screen: External, add your Gmail addresses as test users, then press Publish app (in Testing mode Google ends the sign-in after 7 days). Google warns that the app is unverified: that is your own app, continue."),
      el("li", {}, "Credentials → Create credentials → OAuth client ID → Web application. Authorized redirect URI:")),
    copyBox(gd.effective_redirect_uri),
    ipRedirect ? el("p", { class: "err" }, "Google accepts only a domain name here, not an IP address. Open telerouter by its domain name, or enter the redirect URI below (e.g. https://telerouter.example.com/api/gmail/callback, or http://127.0.0.1:1/ with a Desktop app client: you then copy the address the browser ends on back into telerouter).") : null,
    el("div", { class: "form2" },
      field("Client ID", inp("client_id", gd.client_id, { placeholder: "….apps.googleusercontent.com" })),
      field("Client secret", pwd("client_secret", gd.client_secret_set ? "(unchanged)" : "GOCSPX-…")),
      field("Redirect URI (optional)", inp("redirect_uri", gd.redirect_uri, { placeholder: gd.suggested_redirect_uri }), "Empty = this page's address")),
    el("button", { class: "primary", type: "submit" }, "Save client"));
  client.addEventListener("submit", async e => {
    e.preventDefault();
    const d = formData(client);
    const body = { client_id: d.client_id.trim(), redirect_uri: d.redirect_uri.trim() };
    if (d.client_secret) body.client_secret = d.client_secret;
    await act(() => api("PUT", "/api/gmail/client", body), "Saved"); route();
  });
  const connect = async (access, accountId) => {
    if (APP) { toast("Google does not allow its sign-in inside apps: open telerouter in a browser to connect an account.", true); return; }
    const r = await act(() => api("POST", "/api/gmail/connect", { access, account_id: accountId || "" }));
    if (!r.paste) { location.href = r.url; return; }
    window.open(r.url, "_blank", "noopener");
    const f = el("form", {}, el("p", {}, "Sign in with Google in the new tab. The browser then ends on a page that does not load (127.0.0.1): copy that whole address from the address bar and paste it here."),
      field("Address", inp("url", "", { placeholder: "http://127.0.0.1…?state=…&code=…", required: true })));
    f.addEventListener("submit", e => e.preventDefault());
    modal("Connect a Gmail account", f, close => [el("button", { class: "primary", onclick: async () => {
      if (!f.reportValidity()) return;
      const a = await act(() => api("POST", "/api/gmail/finish", { url: formData(f).url }));
      toast(`${a.email} connected`); close(); route();
    } }, "Finish")]);
  };
  const access = sel("access", "full", gd.access_levels.map(a => [a.id, a.label]));
  // the second way: address + Google app password (IMAP + SMTP), no Google Cloud project
  const appPassword = a => {
    const link = (href, t) => el("a", { href, target: "_blank", rel: "noopener" }, t);
    const f = el("form", {},
      el("ol", { class: "hint steps" },
        el("li", {}, "Turn on 2-Step Verification for the Google account: ", link("https://myaccount.google.com/signinoptions/twosv", "myaccount.google.com → Security"), "."),
        el("li", {}, "Create an app password (call it telerouter): ", link("https://myaccount.google.com/apppasswords", "myaccount.google.com/apppasswords"), "."),
        el("li", {}, "Paste the 16 letters here (spaces don't matter). telerouter checks it with Gmail's IMAP and SMTP servers.")),
      el("div", { class: "form2" },
        field("Gmail address", inp("email", a ? a.email : "", { placeholder: "you@gmail.com", required: true, readonly: !!a, autocomplete: "off" })),
        field("App password", el("input", { type: "password", name: "app_password", required: true, autocomplete: "new-password", placeholder: "abcd efgh ijkl mnop" })),
        field("Name (optional, told to the agents)", inp("name", a ? a.name : "", { placeholder: "e.g. home, work" })),
        field("What telerouter may do there", sel("access", a ? a.access : "full", gd.access_levels.map(x => [x.id, x.label])))),
      el("p", { class: "hint" }, "An app password opens the whole mailbox; telerouter keeps it write-only and only does what you allow here and per token. Work or school accounts may have app passwords turned off by their admin. Changing your Google password revokes it."));
    f.addEventListener("submit", e => e.preventDefault());
    modal(a ? `Reconnect ${a.email}` : "Connect with an app password", f, close => [el("button", { class: "primary", onclick: async ev => {
      if (!f.reportValidity()) return;
      const d = formData(f);
      ev.target.disabled = true;
      try {
        const r = await act(() => api("POST", "/api/gmail/app-password", { email: d.email, app_password: d.app_password, name: d.name, access: d.access, account_id: a ? a.id : "" }));
        toast(`${r.email} connected`); close(); route();
      } catch { ev.target.disabled = false; }
    } }, "Connect")]);
  };
  const rows = gd.accounts.map(a => el("tr", {},
    el("td", {}, stateDot(a.connected ? "connected" : "error"), " ", el("b", {}, a.email), a.name ? el("div", { class: "hint" }, a.name) : null),
    el("td", {}, a.kind === "app_password" ? "app password" : "Google sign-in"),
    el("td", {}, a.access_label),
    el("td", {}, a.error ? el("span", { class: "err" }, a.error) : "connected"),
    el("td", {}, ago(a.last_used)),
    el("td", {}, el("div", { class: "row" },
      el("button", { class: "small", onclick: async () => { const r = await act(() => api("POST", `/api/gmail/accounts/${a.id}/check`)); toast(`${r.email}: works (${r.messages_total} messages)`); } }, "Check"),
      el("button", { class: "small", onclick: async () => { const n = prompt("Name for this account (e.g. work, home), told to the agents:", a.name || ""); if (n !== null) { await act(() => api("PUT", `/api/gmail/accounts/${a.id}`, { name: n }), "Saved"); route(); } } }, "Rename"),
      el("button", { class: "small", onclick: () => a.kind === "app_password" ? appPassword(a) : connect(access.value, a.id) }, "Reconnect"),
      el("button", { class: "small danger", onclick: async () => {
        const what = a.kind === "app_password" ? "telerouter forgets the app password (also delete it at myaccount.google.com/apppasswords)" : "telerouter forgets the sign-in and asks Google to revoke it";
        if (confirm(`Remove ${a.email}? ${what}; agents lose access.`)) { await act(() => api("DELETE", `/api/gmail/accounts/${a.id}`), "Removed"); route(); }
      } }, "Remove")))));
  return el("div", { class: "card" }, el("h2", {}, "Gmail"),
    el("p", { class: "hint" }, "Connect Gmail accounts; agents then use them through telerouter's gmail_* tools (search, read, drafts, send, labels, trash). Which agent may do what in which account is set per token: Tokens → Edit → Gmail. The password or Google sign-in stays in telerouter."),
    gd.accounts.length ? el("div", { class: "table-wrap" }, el("table", {},
      el("tr", {}, ["Account", "Connected with", "Access", "Status", "Last used", ""].map(t => el("th", {}, t))), rows)) : el("p", { class: "muted" }, "No account connected yet."),
    el("div", { class: "row gmail-connect" }, el("button", { class: "primary", onclick: () => appPassword(null) }, "Connect with an app password"),
      el("span", { class: "hint" }, "Simplest: a Google app password, no Google Cloud project.")),
    el("details", { open: !!ready && !gd.accounts.length }, el("summary", {}, "Or connect with Google sign-in (needs your own Google Cloud OAuth client)"),
      el("h3", {}, ready ? "Google OAuth client (set)" : "Set up your Google OAuth client"), client,
      ready ? el("div", { class: "row" }, field("Access telerouter asks Google for", access),
        el("button", { class: "primary", onclick: () => connect(access.value, "") }, "Connect with Google sign-in")) : null,
      APP ? el("p", { class: "hint" }, "Google sign-in needs a browser (Google blocks it inside apps); app passwords work here too.") : null));
}

// Google Classroom (read-only): accounts connected with Google sign-in (Gmail's OAuth client); tokens get one box per account.
function classroomSummary(cd, t) {
  const ids = t.classroom || [];
  const parts = cd.accounts.filter(a => ids.includes(a.id)).map(a => (a.name || a.email) + ((t.classroom_draft || []).includes(a.id) ? " + drafts" : ""));
  return parts.length ? parts.join(", ") : el("span", { class: "muted" }, "none");
}

function classroomFields(cd, t) {
  if (!cd.accounts.length) return null;
  const mine = t && t.classroom ? t.classroom : [];
  const drafts = t && t.classroom_draft ? t.classroom_draft : [];
  const web = cd.accounts.filter(a => a.kind === "browser");
  return el("div", { class: "gmail-perms" }, el("h3", {}, "Classroom"),
    el("p", { class: "hint" }, "Which Classroom accounts this token may read (courses, assignments and due dates, submissions, announcements)."),
    el("div", { class: "row" }, cd.accounts.map(a => chk(`cr_${a.id}`, mine.includes(a.id), a.name ? `${a.name} (${a.email})` : a.email))),
    web.length ? el("p", { class: "hint" }, "Attach drafts: the agent may add files to an assignment's \"Your work\" (needs the account ticked above). It can't turn anything in; you do that yourself. Teachers may see drafts.") : null,
    web.length ? el("div", { class: "row" }, web.map(a => chk(`crd_${a.id}`, drafts.includes(a.id), `Attach drafts: ${a.name || a.email}`))) : null);
}

// The built-in Google browser's live screen (telerouter-browser container): a picture refreshed a few times a second;
// clicks, wheel and keys go back as CDP input. Used to sign in to Google for Classroom (no OAuth client needed).
function browserScreen(onDone) {
  const img = el("img", { class: "browser-screen", alt: "browser screen", tabindex: "0", draggable: "false" });
  const where = el("div", { class: "hint browser-url" }, "starting…");
  let busy = false, stopped = false;
  const refresh = () => { if (!stopped && document.body.contains(img)) img.src = `/api/browser/screen?t=${Date.now()}`; };
  img.addEventListener("load", () => setTimeout(refresh, 400));
  img.addEventListener("error", () => { where.textContent = "The browser does not answer (is the telerouter-browser container running?)"; setTimeout(refresh, 3000); });
  const send = async (body, quiet) => {
    if (busy && quiet) return;
    busy = true;
    try { await api("POST", "/api/browser/input", body); } catch (e) { toast(e.message, true); } finally { busy = false; }
    setTimeout(state, 800);
  };
  const state = async () => { try { const s = await api("GET", "/api/browser"); where.textContent = s.available ? s.url : s.reason; } catch { /* shown by the picture */ } };
  const pos = e => { const r = img.getBoundingClientRect(); return { x: Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), y: Math.min(1, Math.max(0, (e.clientY - r.top) / r.height)) }; };
  img.addEventListener("click", e => { img.focus(); send({ type: "click", ...pos(e) }); });
  img.addEventListener("wheel", e => { e.preventDefault(); send({ type: "scroll", ...pos(e), dy: e.deltaY }, true); }, { passive: false });
  const SPECIAL = { Enter: 1, Tab: 1, Backspace: 1, Escape: 1, Delete: 1, ArrowUp: 1, ArrowDown: 1, ArrowLeft: 1, ArrowRight: 1 };
  img.addEventListener("keydown", e => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (SPECIAL[e.key]) { e.preventDefault(); send({ type: "key", key: e.key }); }
    else if (e.key.length === 1) { e.preventDefault(); send({ type: "text", text: e.key }); }
  });
  const text = el("input", { type: "password", placeholder: "type here, then Send (password fields stay hidden)", autocomplete: "off" });
  const show = el("label", { class: "chk" }, el("input", { type: "checkbox", onchange: e => { text.type = e.target.checked ? "text" : "password"; } }), "show");
  const typeIt = () => { if (text.value) { send({ type: "text", text: text.value }); text.value = ""; } };
  text.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); typeIt(); setTimeout(() => send({ type: "key", key: "Enter" }), 300); } });
  const key = (k, label) => el("button", { class: "small", type: "button", onclick: () => send({ type: "key", key: k }) }, label || k);
  const go = (p, label) => el("button", { class: "small", type: "button", onclick: () => send({ type: "go", place: p }) }, label);
  const body = el("div", { class: "browser-box" },
    el("div", { class: "row" }, go("signin", "Google sign-in"), go("classroom", "Classroom"), go("back", "← Back"), go("reload", "Reload")),
    where, img,
    el("div", { class: "row browser-type" }, text, show, el("button", { class: "small primary", type: "button", onclick: typeIt }, "Send"),
      el("span", { class: "hint" }, "Enter in this box sends the text and Enter.")),
    el("div", { class: "row" }, key("Enter"), key("Tab"), key("Backspace", "⌫"), key("Escape", "Esc"), key("ArrowUp", "↑"), key("ArrowDown", "↓")),
    el("p", { class: "hint" }, "Click or tap the picture to click in the browser; on a computer you can also click it and type. Sign in with the school account (2-step codes too), wait until Classroom shows your classes, then press Done."));
  const close = modal("Built-in browser", body, c => [el("button", { class: "primary", onclick: async ev => {
    ev.target.disabled = true;
    try { await onDone(); stopped = true; c(); } catch { ev.target.disabled = false; }
  } }, "Done: connect")]);
  state(); refresh();
  return close;
}

function classroomCard(cd) {
  const browserConnect = () => browserScreen(async () => {
    const a = await act(() => api("POST", "/api/classroom/browser-connect"));
    toast(`${a.email} connected`); route();
  });
  const connect = async accountId => {
    if (APP) { toast("Google does not allow its sign-in inside apps: open telerouter in a browser to connect an account.", true); return; }
    const r = await act(() => api("POST", "/api/classroom/connect", { account_id: accountId || "" }));
    if (!r.paste) { location.href = r.url; return; }
    window.open(r.url, "_blank", "noopener");
    const f = el("form", {}, el("p", {}, "Sign in with Google in the new tab. The browser then ends on a page that does not load (127.0.0.1): copy that whole address from the address bar and paste it here."),
      field("Address", inp("url", "", { placeholder: "http://127.0.0.1…?state=…&code=…", required: true })));
    f.addEventListener("submit", e => e.preventDefault());
    modal("Connect a Classroom account", f, close => [el("button", { class: "primary", onclick: async () => {
      if (!f.reportValidity()) return;
      const a = await act(() => api("POST", "/api/gmail/finish", { url: formData(f).url }));
      toast(`${a.email} connected`); close(); route();
    } }, "Finish")]);
  };
  const rows = cd.accounts.map(a => el("tr", {},
    el("td", {}, stateDot(a.connected ? "connected" : "error"), " ", el("b", {}, a.email), a.name ? el("div", { class: "hint" }, a.name) : null),
    el("td", {}, a.kind === "browser" ? "built-in browser" : "Google sign-in"),
    el("td", {}, a.error ? el("span", { class: "err" }, a.error) : "connected"),
    el("td", {}, ago(a.last_used)),
    el("td", {}, el("div", { class: "row" },
      el("button", { class: "small", onclick: async () => { const r = await act(() => api("POST", `/api/classroom/accounts/${a.id}/check`)); toast(`${r.email}: works (${r.courses} active classes)`); } }, "Check"),
      el("button", { class: "small", onclick: async () => { const n = prompt("Name for this account (e.g. school), told to the agents:", a.name || ""); if (n !== null) { await act(() => api("PUT", `/api/classroom/accounts/${a.id}`, { name: n }), "Saved"); route(); } } }, "Rename"),
      el("button", { class: "small", onclick: () => a.kind === "browser" ? browserConnect() : connect(a.id) }, a.kind === "browser" ? "Open browser" : "Reconnect"),
      el("button", { class: "small danger", onclick: async () => {
        const what = a.kind === "browser" ? "the built-in browser signs out of Google" : "telerouter forgets the sign-in and asks Google to revoke it";
        if (confirm(`Remove ${a.email}? ${what}; agents lose access.`)) { await act(() => api("DELETE", `/api/classroom/accounts/${a.id}`), "Removed"); route(); }
      } }, "Remove")))));
  return el("div", { class: "card" }, el("h2", {}, "Google Classroom"),
    el("p", { class: "hint" }, "Connect Classroom accounts (e.g. a school account); agents then read classes, assignments with due dates and whether they were turned in, announcements and materials through telerouter's classroom_* tools. Read-only. Which agent may read which account: Tokens → Edit → Classroom."),
    cd.accounts.length ? el("div", { class: "table-wrap" }, el("table", {},
      el("tr", {}, ["Account", "Connected with", "Status", "Last used", ""].map(t => el("th", {}, t))), rows)) : el("p", { class: "muted" }, "No account connected yet."),
    el("div", { class: "row gmail-connect" },
      cd.browser_ready ? el("button", { class: "primary", onclick: browserConnect }, "Sign in with the built-in browser")
        : el("span", { class: "hint" }, "The built-in browser is not running: start the telerouter-browser container (COMPOSE_PROFILES=browser, see the README)."),
      el("span", { class: "hint" }, "Simplest: sign in to Google once on telerouter's own browser, no Google Cloud project.")),
    el("details", {}, el("summary", {}, "Or connect with Google sign-in (needs your own Google Cloud OAuth client)"),
      cd.client_ready
        ? el("div", { class: "row gmail-connect" }, el("button", { class: "primary", onclick: () => connect("") }, "Connect with Google sign-in"))
        : el("p", { class: "hint" }, "Set up your Google OAuth client first (Integrations → Gmail → \"Or connect with Google sign-in\"), then come back here."),
      el("ol", { class: "hint steps" },
        el("li", {}, "In the same Google Cloud project as the OAuth client, enable the Google Classroom API (APIs & Services → Library)."),
        el("li", {}, "OAuth consent screen → Data access: the Classroom scopes are added automatically when you sign in; Google shows an \"unverified app\" warning for your own app: continue."),
        el("li", {}, "School accounts: the school's Google Workspace admin decides whether third-party apps may use Classroom. Students marked under 18 can't sign in to unconfigured apps; the admin must trust the OAuth client ID shown on the Gmail card.")),
      el("p", { class: "hint" }, "The built-in browser needs none of this: it reads the Classroom website like you do.")),
    el("details", {}, el("summary", {}, "Connect an app (e.g. Calendula) to Classroom"),
      el("p", { class: "hint" }, "Apps read assignments and whether they were turned in through telerouter's Classroom API (/v1/classroom). Give the app: this address as your network reaches it, a token (Tokens → New token, no boxes; then Edit → Classroom: tick the account) and this CA fingerprint:"),
      copyBox(cd.ca_sha256 || "")),
    APP ? el("p", { class: "hint" }, "Google sign-in needs a browser (Google blocks it inside apps).") : null);
}

// ---------------------------------------------------------------------------------------------- tmux
// Every tmux session on the connected machines. The pane is read as text (`capture-pane`) and typed
// into with send-keys / a pasted buffer, so the browser draws the terminal itself: no VNC, no stream.
// Sharp at any zoom, a few KB per refresh, and you can select and copy the text.
const KIND_LABEL = { claude: "Claude Code", hermes: "Hermes", codex: "Codex", antigravity: "Antigravity", agy: "Antigravity", opencode: "OpenCode",
  aider: "Aider", gemini: "Gemini CLI", "cursor-agent": "Cursor agent", shell: "shell", other: "", "agent-session": "agent session" };
const TERM16 = ["#484f58", "#ff7b72", "#3fb950", "#d29922", "#79c0ff", "#d2a8ff", "#39c5cf", "#b1bac4",
  "#6e7681", "#ffa198", "#56d364", "#e3b341", "#a5d6ff", "#e2c5ff", "#76e3ea", "#f0f6fc"];

function xterm256(n) {
  if (!Number.isFinite(n) || n < 0) return null;
  if (n < 16) return TERM16[n];
  if (n < 232) {
    const steps = [0, 95, 135, 175, 215, 255], i = n - 16;
    return `rgb(${steps[Math.floor(i / 36)]},${steps[Math.floor(i / 6) % 6]},${steps[i % 6]})`;
  }
  const v = 8 + (n - 232) * 10;
  return `rgb(${v},${v},${v})`;
}

function sgr(st, params) {
  const p = (params === "" ? "0" : params).split(";").map(x => (x === "" ? 0 : Number(x)));
  for (let i = 0; i < p.length; i++) {
    const n = p[i];
    if (!Number.isFinite(n)) continue;
    if (n === 0) Object.assign(st, { fg: null, bg: null, bold: false, dim: false, italic: false, underline: false, reverse: false });
    else if (n === 1) st.bold = true;
    else if (n === 2) st.dim = true;
    else if (n === 3) st.italic = true;
    else if (n === 4) st.underline = true;
    else if (n === 7) st.reverse = true;
    else if (n === 22) { st.bold = false; st.dim = false; }
    else if (n === 23) st.italic = false;
    else if (n === 24) st.underline = false;
    else if (n === 27) st.reverse = false;
    else if (n >= 30 && n <= 37) st.fg = TERM16[n - 30];
    else if (n === 39) st.fg = null;
    else if (n >= 40 && n <= 47) st.bg = TERM16[n - 40];
    else if (n === 49) st.bg = null;
    else if (n >= 90 && n <= 97) st.fg = TERM16[n - 90 + 8];
    else if (n >= 100 && n <= 107) st.bg = TERM16[n - 100 + 8];
    else if (n === 38 || n === 48) {
      const key = n === 38 ? "fg" : "bg";
      if (p[i + 1] === 5) { const c = xterm256(p[i + 2]); if (c) st[key] = c; i += 2; }
      else if (p[i + 1] === 2) { st[key] = `rgb(${p[i + 2] || 0},${p[i + 3] || 0},${p[i + 4] || 0})`; i += 4; }
      else i += 1;
    }
  }
}

// a captured pane -> [[{t, fg, bg, bold, ...}]] (one array per line)
function termLines(text) {
  const lines = [];
  let line = [], buf = "", st = { fg: null, bg: null, bold: false, dim: false, italic: false, underline: false, reverse: false };
  const flush = () => { if (buf) { line.push({ t: buf, ...st }); buf = ""; } };
  const push = () => { flush(); lines.push(line); line = []; };
  const s = String(text || "").replace(/\r\n?/g, "\n");
  let i = 0;
  while (i < s.length) {
    const ch = s[i];
    if (ch === "\x1b") {
      const m = /^\x1b\[([0-9;?]*)([@-~])/.exec(s.slice(i, i + 64));
      if (m) { flush(); if (m[2] === "m") sgr(st, m[1]); i += m[0].length; continue; }
      if (s[i + 1] === "]" || s[i + 1] === "P") {              // OSC / DCS: drop up to BEL or ST
        const end = /^[\s\S]*?(?:\x07|\x1b\\)/.exec(s.slice(i));
        flush(); i += end ? end[0].length : 1; continue;
      }
      flush(); i += 1; continue;
    }
    if (ch === "\n") { push(); i++; continue; }
    buf += ch; i++;
  }
  push();
  for (const ln of lines) {                                   // drop padding, keep coloured bars
    while (ln.length && !/\S/.test(ln[ln.length - 1].t) && !ln[ln.length - 1].bg) {
      const last = ln[ln.length - 1];
      last.t = last.t.replace(/\s+$/, "");
      if (last.t) break;
      ln.pop();
    }
    const tail = ln[ln.length - 1];
    if (tail && !tail.bg) tail.t = tail.t.replace(/\s+$/, "");
  }
  return lines;
}

function termSpan(run) {
  const s = el("span", {}, run.t);
  if (run.fg) s.style.color = run.fg;
  if (run.bg) s.style.backgroundColor = run.bg;
  if (run.bold) s.style.fontWeight = "650";
  if (run.dim) s.style.opacity = "0.72";
  if (run.italic) s.style.fontStyle = "italic";
  if (run.underline) s.style.textDecoration = "underline";
  if (run.reverse) { s.style.color = run.bg || "#0d1117"; s.style.backgroundColor = run.fg || "#c9d1d9"; }
  return s;
}

function termNodes(text) {
  return termLines(text).map(ln => {
    const row = el("div", { class: "term-line" });
    if (!ln.length) { row.append("\u00a0"); return row; }
    for (const run of ln) row.append(termSpan(run));
    return row;
  });
}

async function tmuxPage(main, rest) {
  if (rest && rest.length >= 2) return tmuxTerminal(main, rest[0], decodeURIComponent(rest.slice(1).join("/")));
  const box = el("div");
  const head = el("div", { class: "row" },
    el("h1", { class: "term-title hide-sm" }, "tmux sessions"), el("span", { class: "spacer" }),
    el("button", { onclick: () => load() }, "Refresh"),
    el("button", { class: "primary", onclick: () => newSession() }, "New session"));
  main.replaceChildren(head,
    el("p", { class: "hint" }, "Every tmux session on the machines telerouter can reach, including the agents' own. " +
      "Open one to see its screen as text and type into it from the browser (no VNC, no video: the pane's text is read and sent). " +
      "Sessions you start here are ordinary tmux sessions, so you can also attach to them over SSH."),
    box);
  let data = { machines: [] };
  async function load() {
    data = await api("GET", "/api/tmux");
    draw();
  }
  function newSession() {
    if (!data.machines.length) { toast("Add a machine under Agents & machines first", true); return; }
    const f = el("div", {},
      el("div", { class: "form2" },
        field("Machine", sel("mid", data.machines[0].id, data.machines.map(m => [m.id, `${m.name} (${m.username}@${m.host})`]))),
        field("Name", inp("name", "", { placeholder: "e.g. pokerbot", required: true })),
        field("Folder", inp("folder", "~"), "Created if missing. ~ is the SSH user's home."),
        field("What runs in it", sel("run", "agent", [["agent", "The machine's agent (as configured)"], ["claude", "Claude Code"],
          ["hermes", "Hermes"], ["antigravity", "Antigravity"], ["shell", "Just a shell"]]))),
      el("p", { class: "hint" }, "An agent session is started with the machine's new-session settings (model and permission mode, " +
        "under Agents & machines) and its start-up dialog is answered for you. You land in the terminal right away."));
    modal("New tmux session", f, close => [el("button", { class: "primary", onclick: async () => {
      const d = formData(f);
      const r = await act(() => api("POST", `/api/tmux/${encodeURIComponent(d.mid)}`,
        { name: d.name, folder: d.folder, run: d.run }), "Session started");
      close();
      location.hash = `#/tmux/${d.mid}/${encodeURIComponent(r.session.name)}`;
    } }, "Start")]);
  }
  function row(m, s) {
    const what = s.agent ? `${s.agent.name} · ${KIND_LABEL[s.agent.kind] || s.agent.kind}`
      : (s.agents.length ? s.agents.join(", ") : KIND_LABEL[s.kind] || "");
    return el("tr", {},
      el("td", {}, el("b", { class: "mono" }, s.name),
        s.attached ? el("span", { class: "chip" }, "attached") : "",
        s.agent ? el("span", { class: "chip ok" }, "agent") : "",
        s.task ? el("span", { class: "chip warn", title: `used by the scheduled task "${s.task.name}"` }, "scheduled") : ""),
      el("td", {}, what ? el("span", {}, what) : el("span", { class: "muted" }, "—"),
        s.task ? el("div", { class: "muted" }, `scheduled task “${s.task.name}”` +
          (s.task.target === "new_session" ? " (one session per run)" : " (its own session)")) : "",
        el("div", { class: "muted" }, `${s.windows} window${s.windows === 1 ? "" : "s"} · ${s.width}×${s.height}` +
          (s.command ? ` · ${s.command}` : ""))),
      el("td", { class: "muted mono hide-sm" }, s.path),
      el("td", { class: "muted hide-sm" }, ago(s.activity)),
      el("td", {}, el("div", { class: "row" },
        el("a", { class: "button small", href: `#/tmux/${encodeURIComponent(m.id)}/${encodeURIComponent(s.name)}` }, "Open"),
        s.kind === "agent-session" || s.agent ? "" : el("button", { class: "small danger", onclick: async () => {
          if (!confirm(`Close the tmux session ${s.name} on ${m.name}? Whatever runs in it stops.`)) return;
          await act(() => api("DELETE", `/api/tmux/${encodeURIComponent(m.id)}/${encodeURIComponent(s.name)}`), "Session closed");
          load();
        } }, "Kill"))));
  }
  function draw() {
    box.replaceChildren(...(data.machines.length ? data.machines.map(m => el("div", { class: "card" },
      el("div", { class: "row" }, stateDot(m.state), el("h2", {}, m.name),
        el("span", { class: "chip" }, m.state), el("span", { class: "muted mono" }, `${m.username}@${m.host}`),
        el("span", { class: "muted" }, `${m.sessions.length} session${m.sessions.length === 1 ? "" : "s"}`)),
      m.error ? el("p", { class: "err" }, m.error) : "",
      m.sessions.length ? el("div", { class: "table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Session", "What runs in it", "Folder", "Last activity", ""].map((t, i) =>
          el("th", { class: i >= 2 && i <= 3 ? "hide-sm" : "" }, t)))),
        el("tbody", {}, m.sessions.map(s => row(m, s)))))
        : el("p", { class: "hint" }, m.state === "ready" ? "No tmux session on this machine." : "Waiting for the machine…")))
      : [el("div", { class: "card" }, el("p", { class: "hint" }, "No machine yet. ",
        el("a", { href: "#/agents" }, "Add the host telerouter reaches over SSH")))]));
  }
  await load();
  poll(main, load, 5000);
}

async function tmuxTerminal(main, mid, name) {
  const apiBase = `/api/tmux/${encodeURIComponent(mid)}/${encodeURIComponent(name)}`;
  const machine = el("span", { class: "muted mono" }, "");
  const status = el("span", { class: "term-status" }, "connecting…");
  const pre = el("pre", { class: "term", tabindex: "0" }, "…");
  const input = el("textarea", { rows: 2, placeholder: "Type to the session. Enter sends, Shift+Enter is a new line." });
  let hash = "", hist = 0, dead = false;

  async function tick(force) {
    if (dead || (document.hidden && !force)) return;
    try {
      const d = await api("GET", `${apiBase}?history=${hist}&hash=${force ? "" : hash}`);
      if (d.same) { status.textContent = "live"; return; }
      hash = d.hash;
      const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
      pre.replaceChildren(...termNodes(d.screen || ""));
      if (atEnd) pre.scrollTop = pre.scrollHeight;
      status.textContent = hist ? `scrollback (last ${hist} lines)` : "live";
    } catch (e) {
      dead = true;
      status.textContent = e.message;
      pre.replaceChildren(el("div", { class: "err" }, e.message));
    }
  }
  async function send(body, ok) {
    try {
      await api("POST", `${apiBase}/send`, body);
      await tick(true);
      status.textContent = ok || "sent";
    } catch (e) { status.textContent = e.message; }
  }
  function key(label, keysym) {
    return el("button", { class: "small", onclick: () => send({ key: keysym }, `sent ${label}`) }, label);
  }
  input.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submit(); }
  });
  async function submit() {
    const text = input.value;
    if (!text.trim() && !text.includes("\n")) { await send({ key: "Enter" }, "sent Enter"); return; }
    input.value = "";
    input.style.height = "";
    await send({ text, enter: true }, "sent");
    input.focus();
  }
  const back = el("a", { class: "button small", href: "#/tmux" }, "← All sessions");
  const histBtn = el("button", { class: "small", onclick: async () => {
    hist = hist ? 0 : 300; hash = ""; await tick(true);
    histBtn.textContent = hist ? "Live view" : "Scrollback";
  } }, "Scrollback");
  main.replaceChildren(
    el("div", { class: "row" }, back, el("h1", { class: "term-title mono" }, name), machine, status, el("span", { class: "spacer" }),
      histBtn, el("button", { class: "small", onclick: () => tick(true) }, "Refresh")),
    pre,
    el("div", { class: "term-keys" },
      el("button", { class: "small primary", onclick: submit }, "Send ↵"),
      key("Esc", "Escape"), key("Tab", "Tab"), key("↑", "Up"), key("↓", "Down"), key("←", "Left"), key("→", "Right"),
      key("Ctrl-C", "C-c"), key("Ctrl-D", "C-d"), key("Ctrl-U", "C-u"), key("Ctrl-Z", "C-z"), key("Ctrl-L", "C-l"), key("Space", "Space")),
    el("div", { class: "term-input" }, input),
    el("p", { class: "hint" }, "The pane is read as text every second and what you type is pasted into it: agents, menus and " +
      "shells all work, and nothing is streamed as video. Shift+Enter keeps a line from being sent, so you can answer a " +
      "multi-line prompt in one go."));
  machine.textContent = mid;
  api("GET", "/api/tmux").then(d => {
    const m = (d.machines || []).find(x => x.id === mid);
    if (m) machine.textContent = `${m.name} · ${m.username}@${m.host}`;
  }).catch(() => {});
  await tick(true);
  input.focus();
  poll(main, () => tick(false), 1000);
}

// ---------------------------------------------------------------------------------------------- history / logs / account
async function historyPage(main) {
  const d = await api("GET", "/api/history");
  main.replaceChildren(el("h1", {}, "History"), el("div", { class: "card" },
    d.history.length ? el("table", {}, el("tr", {}, ["When", "Call", "Mode", "Result", "Duration"].map(t => el("th", {}, t))),
      d.history.map(h => el("tr", {}, el("td", {}, when(h.started || h.at)), el("td", {}, h.direction === "in" ? "← " : "→ ", h.label || ""),
        el("td", {}, h.mode || ""), el("td", {}, h.result || ""), el("td", {}, h.duration ? `${h.duration} s` : ""))))
      : el("p", { class: "hint" }, "Nothing yet.")));
}

async function logs(main) {
  const box = el("div", { class: "logs" });
  let after = 0;
  main.replaceChildren(el("h1", {}, "Logs"), el("div", { class: "card" }, box));
  async function more() {
    const d = await api("GET", `/api/logs?after=${after}`);
    const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
    for (const r of d.records) {
      after = r.seq;
      box.append(el("div", { class: r.level }, `${new Date(r.ts * 1000).toLocaleTimeString()} ${r.level.padEnd(7)} ${r.logger}: ${r.msg}`));
    }
    while (box.childElementCount > 2000) box.firstChild.remove();
    if (atEnd) box.scrollTop = box.scrollHeight;
  }
  await more();
  poll(main, more, 2000);
}

async function account(main) {
  const [acc, ssoD] = await Promise.all([api("GET", "/api/account"), api("GET", "/api/account/sso")]);
  const uf = el("form", {}, el("div", { class: "form2" },
    field("Sign-in username", inp("username", acc.username, { autocomplete: "username", required: true,
      maxlength: 64, pattern: "[A-Za-z0-9._@\\-]+", autocapitalize: "none", spellcheck: "false" })),
    field("Current password", el("input", { type: "password", name: "current", autocomplete: "current-password", required: true }))),
    el("p", { class: "hint" }, "Use letters A–Z, numbers, dots, underscores, @ or hyphens. Changing your username signs out other sessions."),
    el("button", { class: "primary", type: "submit" }, "Change username"));
  uf.addEventListener("submit", async e => {
    e.preventDefault();
    await act(() => api("POST", "/api/account/username", formData(uf)), "Username changed");
    await boot();
  });
  const pf = el("form", {}, el("div", { class: "form2" },
    field("Current password", el("input", { type: "password", name: "current", autocomplete: "current-password" })),
    field("New password (12+ characters)", pwd("new"))), el("button", { class: "primary", type: "submit" }, "Change password"));
  pf.addEventListener("submit", async e => { e.preventDefault(); await act(() => api("POST", "/api/account/password", formData(pf)), "Password changed; other sessions were logged out"); pf.reset(); boot(); });
  const tf = el("div");
  if (acc.totp_enabled) {
    const p = el("input", { type: "password", name: "password", autocomplete: "current-password" });
    tf.append(el("p", { class: "okc" }, "Two-factor login is on."), field("Password to turn it off", p),
      el("button", { class: "danger", onclick: async () => { await act(() => api("POST", "/api/account/totp/disable", { username: acc.username, password: p.value }), "2FA off"); route(); } }, "Turn off"));
  } else {
    tf.append(el("p", { class: "hint" }, "Protect the admin login with a code from an authenticator app (TOTP)."),
      el("button", { class: "primary", onclick: async () => {
        const r = await act(() => api("POST", "/api/account/totp/setup"));
        const code = inp("code", "", { inputmode: "numeric", placeholder: "123456" });
        tf.replaceChildren(r.qr ? el("img", { src: r.qr, alt: "QR code", width: 180, height: 180 }) : "", el("p", { class: "hint" }, "Scan it, or enter this key: "), copyBox(r.secret),
          field("Code from the app", code), el("button", { class: "primary", onclick: async () => { await act(() => api("POST", "/api/account/totp/enable", { code: code.value }), "2FA on"); route(); } }, "Turn on"));
      } }, "Set up 2FA"));
  }
  main.replaceChildren(el("h1", {}, "Account"),
    el("div", { class: "card" }, el("h2", {}, "Admin username"), uf),
    el("div", { class: "card" }, el("h2", {}, "Password"), pf),
    el("div", { class: "card" }, el("h2", {}, "Two-factor login"), tf),
    el("div", { class: "card" }, el("h2", {}, "Single sign-on (Authentik or another OpenID Connect provider)"), ssoForm(ssoD)),
    el("div", { class: "card" }, el("button", { onclick: async () => { await api("POST", "/api/logout"); noAuto(true); boot(); } }, "Log out")));
}

boot();
