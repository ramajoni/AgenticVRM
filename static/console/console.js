// Virtual RM console: the operator UI for the agentic Virtual RM.
// Vanilla ES modules, hash routing, polling for live data. All text is set with textContent.
import { A2UIRenderer } from "/static/a2ui-renderer.js";

// ---------------------------------------------------------------- utilities
const $ = (sel, root = document) => root.querySelector(sel);
const store = {
  get(k) { try { return sessionStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { sessionStorage.setItem(k, v); } catch { /* storage blocked */ } },
  del(k) { try { sessionStorage.removeItem(k); } catch { /* storage blocked */ } },
  getLocal(k) { try { return localStorage.getItem(k); } catch { return null; } },
  setLocal(k, v) { try { localStorage.setItem(k, v); } catch { /* storage blocked */ } },
};

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "html") throw new Error("no raw HTML");
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c != null && c !== false) el.append(c instanceof Node ? c : String(c));
  return el;
}

const ICONS = {
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  flag: "M4 21V4m0 0h12l-2 4 2 4H4",
  list: "M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01",
  pulse: "M3 12h4l3-8 4 16 3-8h4",
  sliders: "M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6",
  whatsapp: "M20 12a8 8 0 0 1-11.8 7L4 20l1.1-4A8 8 0 1 1 20 12z",
  telegram: "M21 4 3 11l6 2 2 6 3-4 5 4z",
  email: "M3 6h18v12H3zM3 6l9 7 9-7",
  chat: "M4 5h16v11H8l-4 4z",
  file: "M14 3H6v18h12V7zM14 3v4h4",
  bell: "M6 8a6 6 0 1 1 12 0c0 7 3 8 3 8H3s3-1 3-8M10 20a2 2 0 0 0 4 0",
  alert: "M12 3 2 21h20zM12 10v4M12 17h.01",
  check: "M5 12l5 5L20 7",
  form: "M5 3h14v18H5zM8 8h8M8 12h8M8 16h5",
  user: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21a8 8 0 0 1 16 0",
  shield: "M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z",
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("fill", "none"); svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2"); svg.setAttribute("stroke-linecap", "round"); svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", ICONS[name] || ICONS.chat);
  svg.append(p);
  return svg;
}

const CHANNELS = { wa: ["WhatsApp", "whatsapp"], tg: ["Telegram", "telegram"], em: ["Email", "email"], wc: ["Web chat", "chat"],
                   ag: ["Bot (agent API)", "chat"],
                   sim: ["Simulator", "chat"], direct: ["Direct", "chat"], pending: ["Waiting for customer", "chat"] };
const chan = (c) => { const [label, ic] = CHANNELS[c] || [c, "chat"]; return h("span", { class: "chan" }, icon(ic), label); };
const STAGE_LABEL = { new: "New", collecting: "Collecting", needs_rm: "Needs you", ready: "Ready", delivering: "Delivering",
  delivered: "Delivered", complete: "Moved to credit", closed: "Closed" };
const DELIVERY_LABEL = { not_started: "Not started", pending: "Sending (will retry)", unknown: "Checking with the destination",
  acknowledged: "Acknowledged", failed: "Failed" };
const DOC_LABEL = { accepted: "Accepted", rejected: "Rejected", flagged: "Flagged", partial: "Partial", pending: "Pending" };
const pill = (cls, text) => h("span", { class: `pill ${cls}` }, text);
const stagePill = (s) => pill(s, STAGE_LABEL[s] || s);

function ago(iso) {
  if (!iso) return "";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}
const time = (iso) => new Date(iso).toLocaleString([], { hour: "2-digit", minute: "2-digit", day: "numeric", month: "short" });

function reasonTag(r) {
  const m = r.match(/^(Eligibility|Mismatch):/);
  if (m) return m[1];
  if (/name on/i.test(r)) return "Identity";
  if (/no response/i.test(r)) return "Unresponsive";
  if (/failed attempts/i.test(r)) return "Documents";
  if (/rbi|genuine|trust|fraud|scam/i.test(r)) return "Trust";
  if (/rival|offer|competit|other bank/i.test(r)) return "Competition";
  if (/upset|complain|dispute/i.test(r)) return "Complaint";
  return "Customer";
}

// ---------------------------------------------------------------- API
async function api(path, opts = {}) {
  const res = await fetch(`/api${path}`, {
    ...opts, headers: { "X-Console": "1", "Content-Type": "application/json", ...(opts.headers || {}) },
  });
  if (res.status === 401) { signOut(); throw new Error("unauthorised"); }
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

// ---------------------------------------------------------------- shell
let timer = null;
let overviewCache = null;

let me = null;  // the signed-in user: {username, name, role}

async function signOut() {
  try { await fetch("/api/session/logout", { method: "POST", headers: { "X-Console": "1" } }); } catch {}
  me = null;
  $("#shell").hidden = true;
  $("#login").hidden = false;
  $("#setup-form").hidden = true;
  $("#login-form").hidden = false;
  $("#password").value = "";
  clearInterval(timer);
}

async function enter(user) {
  me = user;
  $("#me").textContent = `${user.name} · ${user.username}${user.role === "admin" ? " (admin)" : ""}`;
  overviewCache = await api("/overview");
  $("#login").hidden = true;
  $("#shell").hidden = false;
  route();
}

async function postSession(path, body, errorEl) {
  errorEl.textContent = "";
  const res = await fetch(`/api/session/${path}`, { method: "POST", body: JSON.stringify(body),
    headers: { "X-Console": "1", "Content-Type": "application/json" } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    errorEl.textContent = typeof data.detail === "string" ? data.detail : "That did not work. Check the fields and try again.";
    return null;
  }
  return data.user;
}

async function signIn(username, password) {
  const user = await postSession("login", { username, password }, $("#login-error"));
  if (user) await enter(user);
}

function updateChrome(o) {
  $("#client-name").textContent = `${o.client} · Virtual RM console`;
  $("#nav-needs").textContent = o.stages.needs_rm || "";
  const names = o.active_channels.map((c) => (CHANNELS[c] || [c])[0]);
  $("#agent-status").replaceChildren(
    h("div", { class: "live" }, h("span", { class: "dot" }), "Virtual RM online"),
    h("div", {}, names.length ? `Channels: ${names.join(", ")}` : "No channels connected"),
    h("div", {}, `${o.last_24h.agent_messages + o.last_24h.nudges} messages sent today`),
  );
}

function setActiveNav(view) {
  for (const a of document.querySelectorAll("#nav a")) a.classList.toggle("active", a.dataset.view === view);
}

// Live views refresh every 5 seconds, quietly: the page is drawn off-screen and swapped in only when something
// changed, keeping the reader's place (scroll positions, open sections, typed text). Nothing is redrawn while the RM
// is typing, clicking or selecting text, or while the New case form is open. An action redraws its page in place.
let pointerDown = false;
addEventListener("pointerdown", () => { pointerDown = true; }, true);
for (const ev of ["pointerup", "pointercancel"]) addEventListener(ev, () => { pointerDown = false; }, true);
const isTyping = () => ["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement?.tagName);
const userBusy = () => isTyping() || pointerDown || String(getSelection() || "").trim() !== ""
  || !!document.querySelector(".btn.armed");
let shownHash = null;

async function route() {
  clearInterval(timer);
  const hash = location.hash;
  const inPlace = hash === shownHash;  // the same page again (after an action): keep the reader's place
  shownHash = hash;
  const [view = "overview", ...rest] = hash.replace(/^#\/?/, "").split("/");
  const arg = rest.map(decodeURIComponent).join("/");
  setActiveNav(view);
  const target = $("#view");
  target.classList.toggle("fit", view === "inbox" || (view === "cases" && !!arg));  // a case fills the window
  const views = { overview: viewOverview, inbox: viewInbox, cases: viewCases, activity: viewActivity, config: viewConfig };
  const render = views[view] || viewOverview;
  const run = async (quiet) => {
    try {
      overviewCache = await api("/overview");
      updateChrome(overviewCache);
      if (!quiet) { await render(target, arg); target.scrollTop = 0; scrollTo(0, 0); return; }
      const next = document.createElement("div");
      await render(next, arg);
      if (location.hash === hash) redraw(target, next);
    } catch (e) {  // a refresh that fails leaves the page as it is; the next one tries again
      if (e.message !== "unauthorised" && !quiet) target.replaceChildren(h("div", { class: "empty" }, `Could not load: ${e.message}`));
    }
  };
  await run(inPlace);
  if (view === "config") return;  // configuration does not change underneath the user
  timer = setInterval(() => {
    if (document.hidden || userBusy() || (view === "cases" && !arg && newCaseOpen)) return;
    run(true);
  }, 5000);
}

const SCROLLERS = ".timeline, .table-wrap, .cp-log, pre, .list-col, .facts-col";
function pairs(a, b, sel, fn) {
  const xs = a.querySelectorAll(sel), ys = b.querySelectorAll(sel);
  if (xs.length === ys.length) xs.forEach((x, i) => { if (x.tagName === ys[i].tagName) fn(x, ys[i]); });
}
// Swap in a freshly drawn page only if it differs, keeping scroll positions, open sections and typed text.
function redraw(target, next) {
  pairs(target, next, "details", (a, b) => { b.open = a.open; });
  if (next.innerHTML === target.innerHTML) return;
  pairs(target, next, "input, textarea, select", (a, b) => {
    if (a.type === "checkbox" || a.type === "radio") { if (a.checked !== a.defaultChecked) b.checked = a.checked; }
    else if (a.tagName === "SELECT" ? [...a.options].some((o) => o.selected !== o.defaultSelected) : a.value !== a.defaultValue) b.value = a.value;
  });
  const places = [...target.querySelectorAll(SCROLLERS)].map((el) => ({ top: el.scrollTop, left: el.scrollLeft,
    end: el.scrollHeight - el.scrollTop - el.clientHeight < 24 }));
  const x = scrollX, y = scrollY, inner = target.scrollTop;  // the window, or the content area that scrolls instead
  target.replaceChildren(...next.childNodes);
  target.scrollTop = inner;
  [...target.querySelectorAll(SCROLLERS)].forEach((el, i) => {
    const p = places[i];
    if (!p) { if (el.matches(".timeline")) el.scrollTop = el.scrollHeight; return; }
    el.scrollTop = p.end && el.matches(".timeline, .cp-log") ? el.scrollHeight : p.top;  // at the end: follow new messages
    el.scrollLeft = p.left;
  });
  scrollTo(x, y);
}

// Notices instead of pop-ups: confirmations fade after a few seconds, problems stay a little longer.
function notify(text, kind = "ok") {
  let box = $("#toasts");
  if (!box) { box = h("div", { id: "toasts", role: "status", "aria-live": "polite" }); document.body.append(box); }
  const t = h("div", { class: `toast ${kind}` }, text);
  box.append(t);
  setTimeout(() => t.remove(), kind === "error" ? 9000 : 4500);
}

// ---------------------------------------------------------------- overview
async function viewOverview(root) {
  const o = overviewCache;
  const open = (o.stages.new || 0) + (o.stages.collecting || 0);
  const a = o.last_24h;
  const max = Math.max(1, ...o.funnel.map((f) => f.count));
  const chMax = Math.max(1, ...Object.values(o.channels));
  root.replaceChildren(
    h("div", { class: "view-head" },
      h("div", {}, h("h1", {}, `Good ${greeting()}, ${me ? me.name.split(" ")[0] : o.rm_name}`),
        h("div", { class: "muted" }, `${a.handoffs_to_credit} moved to credit and ${a.escalations} escalated in the last 24 hours.`)),
      h("div", { class: "filters" },
        o.stages.needs_rm ? h("a", { class: "btn primary", href: "#/inbox" },
          `Review ${o.stages.needs_rm} case${o.stages.needs_rm === 1 ? "" : "s"} that need you`) : null,
        h("button", { class: o.stages.needs_rm ? "btn" : "btn primary", type: "button",
          onclick: () => { newCaseOpen = true; location.hash = "#/cases"; } }, "+ New case"))),
    h("div", { class: "grid kpis" },
      kpi("Open cases", open, "Virtual RM is working these"),
      kpi("Needs you", o.stages.needs_rm || 0, "Escalated with context", "alert"),
      kpi("Moved to credit", o.stages.complete || 0, "Documents complete and valid", "good"),
      kpi("Median time to complete", o.median_hours_to_complete == null ? "—" : o.median_hours_to_complete < 1
        ? `${Math.max(1, Math.round(o.median_hours_to_complete * 60))} min` : `${o.median_hours_to_complete} h`, "Start to all documents in")),
    h("div", { class: "panel", style: "margin-top:16px" },
      h("h2", {}, "What the Virtual RM did in the last 24 hours"),
      h("div", { class: "stat-row" },
        stat(a.messages_in, "customer messages handled"), stat(a.agent_messages, "replies sent"),
        stat(a.documents_accepted, "documents accepted"), stat(a.documents_rejected, "sent back with a reason"),
        stat(a.documents_partial, "partial (more months needed)"), stat(a.nudges, "nudges sent"),
        stat(a.escalations, "escalations to RM"))),
    h("div", { class: "grid two", style: "margin-top:16px" },
      h("div", { class: "panel" }, h("h2", {}, "Application funnel"),
        h("div", { class: "bars" }, o.funnel.map((f) => bar(f.label, f.count, max)))),
      h("div", { class: "panel" }, h("h2", {}, "Cases by channel"),
        Object.keys(o.channels).length
          ? h("div", { class: "bars" }, Object.entries(o.channels).map(([c, n]) => bar((CHANNELS[c] || [c])[0], n, chMax)))
          : h("div", { class: "empty" }, "No cases yet."),
        h("h2", { style: "margin-top:18px" }, "Needs you first"),
        o.needs_you.length ? h("div", { class: "case-list" }, o.needs_you.map((c) => caseItem(c, "#/inbox/"))) :
          h("div", { class: "empty" }, "Nothing waiting. The Virtual RM has it covered."))),
  );
}
const greeting = () => { const hr = new Date().getHours(); return hr < 12 ? "morning" : hr < 17 ? "afternoon" : "evening"; };
const kpi = (label, value, hint, cls = "") => h("div", { class: `panel kpi ${cls}` },
  h("div", { class: "label" }, label), h("div", { class: "value" }, value), h("div", { class: "hint" }, hint));
const stat = (v, l) => h("div", { class: "stat" }, h("div", { class: "v" }, v), h("div", { class: "l" }, l));
const bar = (label, n, max) => h("div", { class: "bar-row" }, h("span", {}, label),
  h("div", { class: "bar-track" }, h("div", { class: "bar-fill", style: `width:${(n / max) * 100}%` })), h("span", { class: "n" }, n));

function caseItem(c, base, active = false) {
  return h("a", { class: `case-item${active ? " active" : ""}`, href: base + encodeURIComponent(c.id) },
    h("span", { class: "name" }, c.name), h("span", { class: "muted small" }, ago(c.last_customer_at)),
    h("span", { class: "meta" }, chan(c.channel), c.product ? h("span", { class: "muted small" }, c.product) : null,
      c.rm_reasons.length ? pill("needs_rm", reasonTag(c.rm_reasons[0])) : stagePill(c.stage)),
    c.rm_reasons.length ? h("span", { class: "why", title: c.rm_reasons[0] }, c.rm_reasons[0]) : null);
}

// ---------------------------------------------------------------- inbox (needs you)
async function viewInbox(root, id) {
  const list = (await api("/cases?stage=needs_rm"))
    .sort((a, b) => new Date(a.last_customer_at) - new Date(b.last_customer_at));
  const selected = id || list[0]?.id;
  const left = h("div", { class: "panel list-col" },
    list.length ? h("div", { class: "case-list" }, list.map((c) => caseItem(c, "#/inbox/", c.id === selected)))
      : h("div", { class: "empty" }, "Nothing needs you right now."));
  const right = h("div", { class: "fill" });
  root.replaceChildren(
    h("div", { class: "view-head" }, h("div", {}, h("h1", {}, "Needs you"),
      h("div", { class: "muted" }, "Cases the Virtual RM escalated, oldest first. Each one says why."))),
    h("div", { class: "split" }, left, right));
  if (selected) await renderCase(right, selected, "#/inbox/");
  else right.append(h("div", { class: "panel empty" }, "Easy cases are moving on their own."));
}

// ---------------------------------------------------------------- cases
const caseFilters = { stage: "", channel: "", q: "" };
// ---------------------------------------------------------------- new case (the RM adds a customer)
function newCasePanel() {
  const panel = h("div", { class: "panel", style: "margin-bottom:16px" });
  const field = (label, input) => h("label", { class: "small", style: "display:flex;flex-direction:column;gap:4px;min-width:180px;flex:1" }, label, input);
  const copy = (text) => h("button", { class: "btn small", type: "button", onclick: async (e) => {
    try { await navigator.clipboard.writeText(text); e.target.textContent = "Copied"; } catch (err) { prompt("Copy the link:", text); }
  } }, "Copy");
  (async () => {
    const cfg = await api("/config");
    const products = Object.entries(cfg.products);
    const name = h("input", { required: true, placeholder: "As on PAN", "aria-label": "Customer name" });
    const phone = h("input", { type: "tel", placeholder: "10-digit mobile", "aria-label": "Mobile" });
    const email = h("input", { type: "email", placeholder: "Welcome and chat link go here", "aria-label": "Email" });
    const loan = h("input", { placeholder: "e.g. SBI-LN-2026-004817", "aria-label": "Loan application number" });
    const product = h("select", { "aria-label": "Product" }, products.map(([pid, p]) => h("option", { value: pid }, p.name)));
    const facts = h("div", { class: "filters", style: "gap:12px;flex-wrap:wrap" });
    const drawFacts = () => facts.replaceChildren(...cfg.products[product.value].applicant_fields.map((a) =>
      field(a.question, h("select", { "data-fact": a.id }, h("option", { value: "" }, "Ask in the chat"),
        Object.entries(a.options).map(([v, l]) => h("option", { value: v }, l))))));
    product.onchange = drawFacts; drawFacts();
    const result = h("div", { style: "margin-top:14px" });
    const create = h("button", { class: "btn primary", type: "submit" }, "Create case");
    const form = h("form", { onsubmit: async (e) => {
      e.preventDefault();
      if (!name.value.trim()) { name.focus(); return; }
      create.disabled = true; result.replaceChildren(h("span", { class: "muted" }, "Creating…"));
      const profile = Object.fromEntries([...facts.querySelectorAll("select")].filter((s) => s.value).map((s) => [s.dataset.fact, s.value]));
      try {
        const c = await api("/cases", { method: "POST", body: JSON.stringify({ name: name.value, phone: phone.value || null,
          email: email.value || null, application_no: loan.value || null, product_id: product.value, profile }) });
        const mail = c.email_result;
        result.replaceChildren(h("div", { class: "req" },
          h("div", { style: "font-weight:600;margin-bottom:6px" }, c.created ? `Case ${c.urid} created for ${c.name}`
            : `Loan ${c.application_no} already has an open case: ${c.urid}`),
          c.links.web ? h("div", { class: "filters", style: "gap:8px;margin:4px 0" }, h("span", { class: "small muted" }, "Chat link"),
            h("a", { href: c.links.web, target: "_blank", rel: "noopener", class: "mono small", style: "word-break:break-all" }, c.links.web),
            copy(c.links.web)) : null,
          c.links.telegram ? h("div", { class: "filters", style: "gap:8px;margin:4px 0" }, h("span", { class: "small muted" }, "Telegram"),
            h("a", { href: c.links.telegram, target: "_blank", rel: "noopener", class: "mono small", style: "word-break:break-all" }, c.links.telegram),
            copy(c.links.telegram)) : null,
          h("div", { class: "small", style: `margin-top:6px;color:${mail && !mail.sent ? "var(--danger, #b42318)" : "inherit"}` },
            "Email: ", !c.created ? "nothing was sent again." : mail ? (mail.sent ? `welcome and chat link sent to ${c.email}.` : mail.detail)
              : c.email ? "not switched on; share the link yourself." : "no email address."),
          ...(c.created ? Object.entries(c.outreach || {}).filter(([k]) => k !== "email").map(([k, r]) =>
            h("div", { class: "small", style: "margin-top:4px" }, `${{ telegram: "Telegram", whatsapp: "WhatsApp", sms: "SMS" }[k] || k}: `,
              r.sent ? `✓ ${r.detail}` : r.detail)) : []),
          h("div", { style: "margin-top:8px" }, h("a", { href: `#/cases/${encodeURIComponent(c.id)}` }, "Open the case →"))));
        if (c.created) { name.value = phone.value = email.value = loan.value = ""; }
      } catch (err) {
        const m = (err.message || "").match(/"detail":"([^"]+)"/);
        result.replaceChildren(h("div", { class: "small", style: "color:var(--danger, #b42318)" }, m ? m[1] : err.message));
      } finally { create.disabled = false; }
    } },
      h("div", { class: "filters", style: "gap:12px;flex-wrap:wrap;align-items:flex-end" },
        field("Customer name *", name), field("Mobile", phone), field("Email", email), field("Loan application no.", loan),
        field("Product", product)),
      h("div", { style: "margin-top:12px" }, facts),
      h("div", { class: "filters", style: "margin-top:12px;justify-content:space-between" },
        h("span", { class: "small muted" }, "One case per loan number: the same number again opens the existing case."), create));
    panel.replaceChildren(h("h2", { style: "margin-top:0" }, "New case"), form, result);
    name.focus();
  })().catch((err) => panel.replaceChildren(h("div", { class: "small" }, `Could not load the products: ${err.message}`)));
  return panel;
}
let newCaseOpen = false;

async function viewCases(root, id) {
  if (id) {
    const wrap = h("div", { class: "fill" });
    root.replaceChildren(h("div", { class: "view-head back" }, h("a", { href: "#/cases" }, "← All cases")), wrap);
    return renderCase(wrap, id, "#/cases/");
  }
  const params = new URLSearchParams(Object.entries(caseFilters).filter(([, v]) => v));
  const list = await api(`/cases?${params}`);
  const chips = [["", "All"], ["new", "New"], ["collecting", "Collecting"], ["needs_rm", "Needs you"], ["ready", "Ready"], ["delivered", "Delivered"], ["complete", "Moved to credit"], ["closed", "Closed"]]
    .map(([v, l]) => h("button", { class: "chip", type: "button", "aria-pressed": String(caseFilters.stage === v),
      onclick: () => { caseFilters.stage = v; route(); } }, l));
  const search = h("input", { type: "search", placeholder: "Search name or ID", value: caseFilters.q, "aria-label": "Search cases",
    onchange: (e) => { caseFilters.q = e.target.value; route(); } });
  const channel = h("select", { "aria-label": "Channel", onchange: (e) => { caseFilters.channel = e.target.value; route(); } },
    h("option", { value: "" }, "All channels"),
    ...Object.entries(CHANNELS).slice(0, 3).map(([v, [l]]) => h("option", { value: v, selected: caseFilters.channel === v }, l)));
  root.replaceChildren(
    h("div", { class: "view-head" }, h("div", {}, h("h1", {}, "Cases"), h("div", { class: "muted" }, `${list.length} case(s)`)),
      h("div", { class: "filters" }, search, channel,
        h("button", { class: "btn primary", type: "button", "aria-expanded": String(newCaseOpen),
          onclick: () => { newCaseOpen = !newCaseOpen; route(); } }, newCaseOpen ? "Close" : "+ New case"))),
    newCaseOpen ? newCasePanel() : null,
    h("div", { class: "filters", style: "margin-bottom:12px" }, chips),
    h("div", { class: "panel", style: "padding:0" }, list.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Customer", "Channel", "Product", "Stage", "Documents", "Form", "Nudges", "Last activity"].map((t) => h("th", {}, t)))),
      h("tbody", {}, list.map((c) => h("tr", { onclick: () => { location.hash = `#/cases/${encodeURIComponent(c.id)}`; } },
        h("td", {}, h("div", { style: "font-weight:600" }, c.name), h("div", { class: "muted small mono" },
          [c.application_no, c.urid].filter(Boolean).join(" · ") || c.id)),
        h("td", {}, chan(c.channel)), h("td", {}, c.product || h("span", { class: "muted" }, "—")),
        h("td", {}, stagePill(c.stage), c.live_with ? h("span", { class: "pill live", title: `${c.live_with} is chatting live` }, "Live") : null),
        h("td", {}, c.documents_total ? h("div", { class: "progress" }, h("div", { class: "bar-track" },
          h("div", { class: "bar-fill", style: `width:${(c.documents_done / c.documents_total) * 100}%` })),
          h("span", { class: "small" }, `${c.documents_done}/${c.documents_total}`)) : h("span", { class: "muted" }, "—")),
        h("td", {}, c.form === "not_required" ? h("span", { class: "muted" }, "—") : pill(c.form, c.form === "submitted" ? "Submitted" : "Pending")),
        h("td", {}, c.nudges || h("span", { class: "muted" }, "0")),
        h("td", { class: "muted small" }, ago(c.last_customer_at)))))))
      : h("div", { class: "empty" }, "No cases match.")));
}

// ---------------------------------------------------------------- case detail
// URID, applicant facts, consent, the customer's link and delivery state for one case
function caseFacts(c) {
  const rows = [["Reference (URID)", c.urid]];
  if (c.application_no) rows.push(["Loan application", c.application_no]);
  if (c.email) rows.push(["Email", c.email]);
  if ((c.channels || []).length > 1) rows.push(["Channels", c.channels.map((k) => (CHANNELS[k] || [k])[0]).join(", ")]);
  for (const [k, v] of c.applicant_view || []) rows.push([k, v]);
  if (c.consent_at) rows.push(["Consent", `given ${time(c.consent_at)}`]);
  if (c.opted_out) rows.push(["Contact", "opted out"]);
  if (c.delivery && c.delivery.status !== "not_started") {
    rows.push(["Delivery", DELIVERY_LABEL[c.delivery.status] || c.delivery.status]);
    if (c.delivery.ack_id) rows.push(["Acknowledgement", c.delivery.ack_id]);
    if (c.delivery.last_error && c.delivery.status !== "acknowledged") rows.push(["Last error", c.delivery.last_error]);
  }
  if (c.config_version) rows.push(["Rules version", c.config_version]);
  const link = c.link ? h("div", { class: "linkrow" },
    h("div", { class: "small muted" }, "Customer's chat link · the same every time, on any device"),
    h("div", { class: "linkline" },
      h("a", { href: c.link, target: "_blank", rel: "noopener", class: "mono", title: c.link }, c.link),
      copyButton(c.link, "Link copied"))) : null;
  return h("div", { style: "margin-bottom:16px" }, h("h3", {}, "Case"),
    h("dl", { class: "kv" }, rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])), link);
}

const listWords = (xs) => xs.length < 2 ? (xs[0] || "") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`;

function copyButton(text, done = "Copied") {
  return h("button", { class: "btn small ghost", type: "button", title: "Copy", onclick: async () => {
    try { await navigator.clipboard.writeText(text); notify(done); } catch { prompt("Copy:", text); }
  } }, "Copy");
}

// System events in plain words; the original text stays in the tooltip.
function plainEvent(text) {
  const m = text.match(/^Could not email the (.+?) to (\S+?): (\d{3}) ([\s\S]*)$/);
  if (m) {
    const why = /not verified/i.test(m[4]) ? "the sender address is not verified in Amazon SES yet"
      : `the mail server refused it (${m[3]})`;
    return `Email not sent (${m[1]} to ${m[2]}): ${why}.`;
  }
  return text;
}
const PROBLEM = /^(Email not sent|Could not|Not delivered)|\bfailed\b|\brefused\b/i;
const clock = (iso) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
function dayLabel(iso) {
  const d = new Date(iso), today = new Date(), yesterday = new Date(Date.now() - 864e5);
  if (d.toDateString() === today.toDateString()) return "Today";
  if (d.toDateString() === yesterday.toDateString()) return "Yesterday";
  return d.toLocaleDateString([], { day: "numeric", month: "short", year: "numeric" });
}

function timelineView(c) {
  const items = [];
  let day = "", last = null;  // last: the previous system line, so a repeat is counted instead of shown again
  for (const e of c.timeline) {
    const label = dayLabel(e.created_at);
    if (label !== day) { items.push(h("div", { class: "day" }, label)); day = label; last = null; }
    if (e.direction === "system") {
      const text = plainEvent(e.text);
      if (last && last.dataset.text === text) {
        last.dataset.n = String(Number(last.dataset.n) + 1);
        $(".count", last).textContent = `×${last.dataset.n}`;
        continue;
      }
      last = h("div", { class: `sys ${e.kind}${PROBLEM.test(text) ? " problem" : ""}`, "data-text": text, "data-n": "1",
                        title: text === e.text ? null : e.text },
        h("span", { class: "t" }, clock(e.created_at)), h("span", { class: "x" }, text), h("span", { class: "count" }));
      items.push(last);
      continue;
    }
    last = null;
    let text = e.text, who;
    if (e.direction === "in") who = c.name + (e.kind === "bot" ? " · via a bot" : "") + (e.kind === "call" ? " · on the call" : "");
    else if (e.kind === "rm") {  // stored as "Name: message" so the customer sees who wrote; the name shows once here
      const m = text.match(/^([^:\n]{1,60}): ([\s\S]*)$/);
      who = m ? `${m[1]} · RM` : "RM";
      if (m) text = m[2];
    } else who = (e.kind === "nudge" ? "Virtual RM · reminder" : "Virtual RM") + (e.kind === "call" ? " · on the call" : "");
    const mark = { file: "📎 ", form: "📝 ", call: "📞 " }[e.kind] || "";
    items.push(h("div", { class: `msg ${e.direction}${e.kind === "rm" ? " rm" : ""}` },
      h("div", { class: "who" }, h("span", {}, who), h("span", { class: "t" }, clock(e.created_at))), mark + text));
  }
  return h("div", { class: "timeline" }, items.length ? items : h("div", { class: "empty" }, "No messages yet."));
}

async function renderCase(root, id, base) {
  const c = await api(`/cases/${encodeURIComponent(id)}`);
  const channelName = (CHANNELS[c.channel] || [c.channel])[0];
  const first = (c.name || "the customer").split(" ")[0];
  const path = (p) => `/cases/${encodeURIComponent(id)}/${p}`;
  // One way to run a case action: the button waits, success and failure show as a notice, the page redraws in place.
  // `confirm`: the first click turns the button into "Click again to …" for a few seconds; only the second acts.
  const action = (label, run, { cls = "", done = null, title = null, disabled = false, confirm: ask = null } = {}) =>
    h("button", { class: `btn small ${cls}`, type: "button", title, disabled, onclick: async (e) => {
      const btn = e.currentTarget;
      if (ask && !btn.classList.contains("armed")) {
        btn.classList.add("armed"); btn.textContent = ask;
        btn._disarm = setTimeout(() => { btn.classList.remove("armed"); btn.textContent = label; }, 6000);
        return;
      }
      clearTimeout(btn._disarm); btn.classList.remove("armed");
      btn.disabled = true;
      try {
        if ((await run()) === false) { btn.disabled = false; return; }  // cancelled
        if (done) notify(typeof done === "function" ? done() : done);
        route();
      } catch (err) { notify(detailOf(err, "That did not work."), "error"); btn.disabled = false; }
    } }, label);
  const post = (p, body) => api(path(p), { method: "POST", ...(body ? { body: JSON.stringify(body) } : {}) });
  const resolve = (act, label, cls = "") => action(label, () => post("resolve", { action: act, note: "" }),
    { cls, confirm: act === "close" ? "Click again to close" : null });

  // ---- actions: the main one first, then the others, then closing
  const live = c.live_with;
  const main = [], more = [];
  if (c.can_deliver) main.push(action(c.stage === "needs_rm" ? "Approve & deliver" : "Deliver", () => post("deliver"),
    { cls: "primary", done: "Sent to the receiving system.",
      confirm: c.stage === "needs_rm" ? "Click again to approve" : null,
      title: c.stage === "needs_rm" ? "Your approval of the points to review is recorded on the case." : null }));
  if (c.delivery === null && !["complete", "closed"].includes(c.stage)) main.push(resolve("move_to_credit", "Move to credit", "primary"));
  if (live) main.push(action("Hand back to Virtual RM", () => post("handback"), { cls: "primary" }));
  if (c.can_call) {
    const [start, end] = c.call_hours || [9, 20];
    const hh = (n) => `${String(n).padStart(2, "0")}:00`;
    more.push(c.call_now_ok
      ? action(c.call_pending ? "📞 Call again" : "📞 Call now", () => post("call"),
               { done: "Call placed. The customer's phone should ring now.",
                 title: c.call_pending ? "A call was placed; waiting for its result" : null })
      : h("button", { class: "btn small off", type: "button", disabled: true,
                      title: `Calls are allowed between ${hh(start)} and ${hh(end)}` }, `📞 Calls ${hh(start)}–${hh(end)}`));
  }
  if (c.can_email) more.push(action("✉️ Email the link", () => post("email-link"),
    { done: `Welcome and chat link emailed to ${c.email}.`, title: `Email the welcome and chat link to ${c.email}` }));
  if (!live && c.bound && !c.opted_out && !["closed", "delivered"].includes(c.stage)) more.push(action("💬 Take over chat", () => post("takeover")));
  if (!live && c.stage === "needs_rm") more.push(resolve("return_to_collecting", "Hand back to Virtual RM"));
  const close = c.stage !== "closed" ? resolve("close", "Close case", "danger") : null;

  // ---- what needs attention
  const reasons = c.rm_reasons.length ? h("div", { class: "reasons" },
    c.rm_reasons.map((r) => h("div", { class: "reason" }, h("span", { class: "tag" }, reasonTag(r)), h("span", {}, r)))) : null;
  const liveBanner = live ? h("div", { class: "live-banner" }, h("strong", {}, `Live chat · ${live}`),
    h("span", {}, ` is talking with ${c.name} directly. The Virtual RM is paused (it still checks documents).`))
    : null;
  const brief = c.brief ? h("details", { class: "brief", open: c.stage === "needs_rm" || !!live },
    h("summary", {}, "Handoff brief"), h("pre", {}, c.brief)) : null;

  // ---- documents and application form
  const reqs = c.requirements.length ? c.requirements.map((r) => h("div", { class: "req" },
    h("div", { class: "req-top" }, h("span", { class: "req-name" }, r.name), pill(r.status, DOC_LABEL[r.status] || r.status)),
    r.reasons.length ? h("div", { class: "small muted", style: "margin-top:4px" }, r.reasons.join(" ")) : null,
    r.attempts > 1 ? h("div", { class: "small muted" }, `${r.attempts} attempts`) : null,
    Object.keys(r.extracted).length ? h("details", {}, h("summary", {}, "What the Virtual RM read"),
      h("dl", { class: "kv", style: "margin-top:6px" }, Object.entries(r.extracted).flatMap(([k, v]) =>
        [h("dt", {}, k.replaceAll("_", " ")), h("dd", {}, Array.isArray(v) ? v.join(", ") : String(v))]))) : null))
    : [h("div", { class: "muted" }, "Product not chosen yet.")];
  const show = (v) => typeof v === "boolean" ? (v ? "Yes" : "No") : typeof v === "number" ? v.toLocaleString("en-IN") : String(v);
  const form = (c.form_status || []).length ? h("dl", { class: "kv" }, c.form_status.flatMap((f) => [h("dt", {}, f.label),
    h("dd", {}, f.source ? show(f.value) : h("span", { class: "muted" },
      f.from_document ? `Will be read from the ${f.from_document}` : "Not answered yet"),
      f.source === "known" ? h("span", { class: "muted small" }, " · from records") : null)]))
    : h("div", { class: "muted" }, "No application questions for this case.");

  // ---- conversation and reply box (Enter sends, Shift+Enter starts a new line)
  const by = listWords((c.also_by || []).map((k) => ({ whatsapp: "WhatsApp", sms: "SMS", email: "email" })[k] || k));
  const box = h("textarea", { rows: "2", "aria-label": "Reply to customer", placeholder: live
    ? `Write to ${first} directly. The Virtual RM is paused.`
    : !c.bound ? `${first} hasn't opened their link yet. Your message ${by ? `goes by ${by} and ` : ""}waits in their chat.`
    : `Message ${first} on ${channelName}${by ? ` (also by ${by})` : ""}. The Virtual RM keeps handling the chat.` });
  const send = h("button", { class: "btn primary", type: "button", disabled: true, onclick: async () => {
    const text = box.value.trim();
    if (!text) return;
    send.disabled = true;
    try { await post("message", { text }); box.value = ""; route(); }
    catch (err) { notify(detailOf(err, "The message was not sent."), "error"); send.disabled = false; }
  } }, "Send");
  box.addEventListener("input", () => { send.disabled = !box.value.trim(); });
  box.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send.click(); }
  });

  const status = c.bound ? stagePill(c.stage) : pill("new", "Link not opened yet");
  root.replaceChildren(h("div", { class: "panel case-panel" },
    h("div", { class: "detail-head" },
      h("div", { class: "who-block" }, h("div", { class: "title" }, c.name),
        h("div", { class: "status-line" }, status, c.bound ? chan(c.channel) : null,
          c.product ? h("span", { class: "muted small" }, c.product) : null,
          c.opted_out ? pill("needs_rm", "Opted out") : null,
          h("span", { class: "muted small mono" }, c.urid || c.id), c.urid ? copyButton(c.urid, "Reference copied") : null),
        c.waiting_for ? h("div", { class: "small", style: "margin-top:6px" }, h("span", { class: "muted" }, "Waiting for: "),
          h("strong", {}, c.waiting_for)) : null),
      h("div", { class: "actions" }, ...main, ...more, close && (main.length || more.length) ? h("span", { class: "sep" }) : null, close)),
    liveBanner, reasons,
    h("div", { class: "detail-grid" },
      h("div", { class: "facts-col" }, brief, caseFacts(c), h("h3", {}, `Documents · ${c.documents_done}/${c.documents_total}`),
        reqs, h("h3", { style: "margin-top:18px" }, "Application form"), form),
      h("div", { class: "talk-col" }, h("h3", {}, "Conversation"), timelineView(c),
        h("div", { class: "composer" }, box, send),
        h("div", { class: "composer-hint" }, "Enter to send · Shift+Enter for a new line")))));
  const tl = $(".timeline", root); tl.scrollTop = tl.scrollHeight;  // first view: the latest messages
}

// ---------------------------------------------------------------- activity
let lastSeenEvent = 0;
async function viewActivity(root) {
  const rows = await api("/activity?limit=80");
  const prev = lastSeenEvent;
  lastSeenEvent = rows[0]?.id || lastSeenEvent;
  const describe = (e) => {
    if (e.kind === "validation") {
      const ok = /: (accepted|flagged)/.test(e.text);
      return [ok ? "validation-ok" : "file", ok ? "check" : "file", `Checked a document: ${e.text}`];
    }
    if (e.kind === "escalation") return ["escalation", "alert", `Escalated to RM: ${e.text}`];
    if (e.kind === "handoff") return ["handoff", "check", e.text];
    if (e.kind === "nudge") return ["nudge", "bell", `Nudged: ${e.text}`];
    if (e.kind === "file") return ["file", "file", `Customer sent a document (${e.text})`];
    if (e.kind === "form") return ["form", "form", "Customer submitted the application form"];
    if (e.kind === "rm") return ["", "user", e.text];
    if (e.direction === "system") return ["", "chat", e.text];
    if (e.direction === "in") return ["", "chat", `Customer: ${e.text}`];
    return ["", "chat", `Virtual RM: ${e.text}`];
  };
  root.replaceChildren(
    h("div", { class: "view-head" }, h("div", {}, h("h1", {}, "Agent activity"),
      h("div", { class: "muted" }, "Everything the Virtual RM sees and does, across every channel. Updates live."))),
    h("div", { class: "panel" }, rows.length ? h("div", { class: "feed" }, rows.map((e) => {
      const [cls, ic, text] = describe(e);
      return h("a", { class: `feed-item${prev && e.id > prev ? " new-flash" : ""}`, href: `#/cases/${encodeURIComponent(e.customer_id)}` },
        h("span", { class: `feed-ico ${cls}` }, icon(ic)),
        h("div", {}, h("div", { class: "small", style: "font-weight:600" }, e.name, " ", h("span", { class: "muted" }, "· ", (CHANNELS[e.channel] || [e.channel || ""])[0])),
          h("div", { class: "feed-text" }, text)),
        h("span", { class: "muted small" }, ago(e.created_at)));
    })) : h("div", { class: "empty" }, "No activity yet.")));
}

// ---------------------------------------------------------------- configuration
// ---------------------------------------------------------------- policies -> configuration (construction)
const srcTag = (sr) => !sr ? h("span", { class: "muted small" }, "no source")
  : h("span", { class: "small", title: `“${sr.quote}”`, style: sr.verified ? "" : "color:#c0392b" },
    sr.verified ? `p.${sr.page} ✓` : sr.found_on ? `p.${sr.page} → found on p.${sr.found_on}` : `p.${sr.page} ✗ not in the PDF`);

function detailOf(err, fallback) {
  const m = (err.message || "").match(/"detail":"([^"]+)"/);
  return m ? m[1] : fallback;
}

// ---------------------------------------------------------------- users (accounts and passwords)
async function viewUsers(body) {
  const err = (e) => { const m = (e.message || "").match(/"detail":"([^"]+)"/); return m ? m[1] : e.message; };
  const field = (label, input) => h("label", { class: "small", style: "display:flex;flex-direction:column;gap:4px;min-width:170px;flex:1" }, label, input);
  // everyone: change your own password
  const current = h("input", { type: "password", autocomplete: "current-password", "aria-label": "Current password" });
  const next = h("input", { type: "password", autocomplete: "new-password", minlength: "10", "aria-label": "New password" });
  const mine = h("p", { class: "small", role: "status" });
  const own = h("div", { class: "panel" }, h("h2", {}, "Your password"),
    h("p", { class: "small muted" }, `Signed in as ${me ? `${me.name} (${me.username})` : "the console key"}.`),
    h("form", { onsubmit: async (e) => {
      e.preventDefault();
      try { await api("/session/password", { method: "POST", body: JSON.stringify({ current: current.value, password: next.value }) });
        current.value = next.value = ""; mine.textContent = "Password changed."; }
      catch (x) { mine.textContent = err(x); }
    } }, h("div", { class: "filters", style: "gap:12px;align-items:flex-end;flex-wrap:wrap" },
      field("Current password", current), field("New password (10+ characters)", next),
      h("button", { class: "btn", type: "submit" }, "Change password")), mine));
  body.append(own);
  if (!me || me.role !== "admin") {
    body.append(h("p", { class: "note", style: "margin-top:16px" }, "An admin adds and manages accounts."));
    return;
  }
  // admins: the accounts
  const list = await api("/users");
  const msg = h("p", { class: "small", role: "status" });
  const table = h("table", {}, h("thead", {}, h("tr", {}, ["Name", "Username", "Role", "Status", "Added", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, list.map((u) => h("tr", { style: "cursor:default" },
      h("td", {}, u.name), h("td", { class: "mono small" }, u.username), h("td", {}, u.role === "admin" ? "Admin" : "RM"),
      h("td", {}, u.disabled ? pill("needs_rm", "Disabled") : pill("complete", "Active")),
      h("td", { class: "small muted" }, ago(u.created_at)),
      h("td", { style: "white-space:nowrap" },
        h("button", { class: "btn small", type: "button", onclick: async () => {
          const pw = prompt(`New password for ${u.username} (at least 10 characters). Tell them to change it after signing in.`);
          if (!pw) return;
          try { await api(`/users/${encodeURIComponent(u.username)}/password`, { method: "POST", body: JSON.stringify({ password: pw }) });
            msg.textContent = `Password reset for ${u.username}.`; } catch (x) { msg.textContent = err(x); }
        } }, "Reset password"), " ",
        u.username === me.username ? null : h("button", { class: "btn small", type: "button", onclick: async () => {
          try { await api(`/users/${encodeURIComponent(u.username)}/${u.disabled ? "enable" : "disable"}`, { method: "POST" }); route(); }
          catch (x) { msg.textContent = err(x); }
        } }, u.disabled ? "Enable" : "Disable"))))));
  const uname = h("input", { autocapitalize: "none", spellcheck: "false", placeholder: "e.g. priya.s", "aria-label": "Username" });
  const fullname = h("input", { placeholder: "Full name", "aria-label": "Name" });
  const role = h("select", { "aria-label": "Role" }, h("option", { value: "rm" }, "RM"), h("option", { value: "admin" }, "Admin"));
  const temp = h("input", { type: "password", autocomplete: "new-password", minlength: "10", "aria-label": "Temporary password" });
  const add = h("form", { onsubmit: async (e) => {
    e.preventDefault();
    try {
      await api("/users", { method: "POST", body: JSON.stringify({ username: uname.value, name: fullname.value, role: role.value, password: temp.value }) });
      route();
    } catch (x) { msg.textContent = err(x); }
  } }, h("div", { class: "filters", style: "gap:12px;align-items:flex-end;flex-wrap:wrap" },
    field("Name", fullname), field("Username", uname), field("Role", role), field("Temporary password (10+)", temp),
    h("button", { class: "btn primary", type: "submit" }, "Add user")));
  body.append(h("div", { class: "panel", style: "margin-top:16px" }, h("h2", {}, "Users"),
    h("div", { class: "table-wrap" }, table), h("h3", { style: "margin-top:16px" }, "Add a user"), add, msg,
    h("p", { class: "note", style: "margin-top:12px" }, "Each person signs in as themselves. Approvals record the signed-in ",
      "username, so a change must be approved by someone other than the person who made it. Five wrong passwords lock ",
      "an account for 10 minutes.")));
}

async function viewFormEditor(body, cfg) {
  const products = Object.entries(cfg.products);
  const tab = "forms";
  if (tab === "forms") {
    const select = h("select", { "aria-label": "Product" }, products.map(([pid, p]) => h("option", { value: pid }, p.name)));
    const frame = h("div", { class: "preview-frame" });
    const editor = h("div", {});
    const TYPES = ["text", "long_text", "number", "date", "choice", "email", "phone", "consent"];
    const show = async () => {
      const pid = select.value, p = cfg.products[pid];
      const renderer = new A2UIRenderer(frame, { onAction: async () => { notify("Preview only: submissions are disabled here."); return []; } });
      renderer.process(await api(`/forms/${pid}/preview`));
      renderEditor(pid, p);
    };
    // Who can be shown a field: everyone, or applicants with one answer to an applicant question.
    const conditions = (p) => [["", "Everyone"], ...p.applicant_fields.flatMap((a) =>
      Object.entries(a.options).map(([v, label]) => [JSON.stringify({ [a.id]: v }), `${label} only`]))];
    const applies = (f, profile) => Object.entries(f.when || {}).every(([k, want]) =>
      (Array.isArray(want) ? want : [want]).includes(profile[k]));
    const defaultQuestion = (f) => f.question || (f.type === "consent" ? `Please confirm: ${f.label}.`
      : `Please share your ${(f.label || "").charAt(0).toLowerCase()}${(f.label || "").slice(1)}.`);
    const snake = (s) => (s || "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "field";

    function renderEditor(pid, p) {
      const rows = p.form_fields.map((f) => ({ ...f, when: f.when || {} }));
      const mode = h("select", { "aria-label": "How the questions are asked" },
        h("option", { value: "chat" }, "Ask in the chat (any channel, voice too)"), h("option", { value: "page" }, "Send a form page"));
      mode.value = p.form_mode || "page";
      const combos = p.applicant_fields.length
        ? p.applicant_fields[0] && Object.entries(p.applicant_fields[0].options).map(([v, label]) => [{ [p.applicant_fields[0].id]: v }, label]) : [];
      const who = h("select", { "aria-label": "Preview for" }, h("option", { value: "" }, "All fields"),
        combos.map(([prof, label], i) => h("option", { value: String(i) }, `${label} applicant`)));
      const table = h("tbody", {});
      const asked = h("ol", { class: "small", style: "margin:6px 0 0 18px;padding:0" });
      const draw = () => {
        const profile = who.value === "" ? null : combos[Number(who.value)][0];
        table.replaceChildren(...rows.map((f, i) => {
          const label = h("input", { "aria-label": "Label", value: f.label || "", style: "width:100%;min-width:180px" });
          label.oninput = () => { f.label = label.value; if (f._new) f.id = snake(label.value); };
          const type = h("select", { "aria-label": "Type" }, TYPES.map((t) => h("option", { value: t }, t.replace("_", " "))));
          type.value = f.type || "text"; type.onchange = () => { f.type = type.value; draw(); };
          const req = h("input", { type: "checkbox", "aria-label": "Required" }); req.checked = f.required !== false;
          req.onchange = () => { f.required = req.checked; };
          const opts = h("input", { "aria-label": "Options", placeholder: "12, 24, 36", value: (f.options || []).join(", "),
            style: "width:100%", hidden: f.type !== "choice" });
          opts.oninput = () => { f.options = opts.value.split(",").map((s) => s.trim()).filter(Boolean); };
          const cond = h("select", { "aria-label": "Shown to" }, conditions(p).map(([v, l]) => h("option", { value: v }, l)));
          const current = Object.keys(f.when).length ? JSON.stringify(f.when) : "";
          if (current && ![...cond.options].some((o) => o.value === current)) cond.append(h("option", { value: current }, "Custom condition"));
          cond.value = current; cond.onchange = () => { f.when = cond.value ? JSON.parse(cond.value) : {}; draw(); };
          const doc = h("select", { "aria-label": "Read from document" }, h("option", { value: "" }, "—"),
            cfg.readable_fields.map((r) => h("option", { value: r }, r.replaceAll("_", " "))));
          doc.value = f.verify_against || ""; doc.onchange = () => { f.verify_against = doc.value || null; };
          const q = h("input", { "aria-label": "Question in chat", value: f.question || "", placeholder: defaultQuestion(f), style: "width:100%;min-width:260px" });
          q.oninput = () => { f.question = q.value || null; };
          const move = (d) => { const j = i + d; if (j < 0 || j >= rows.length) return; [rows[i], rows[j]] = [rows[j], rows[i]]; draw(); };
          const btn = (text, title, fn) => h("button", { class: "btn small", type: "button", title, "aria-label": title, onclick: fn }, text);
          const dim = profile && !applies(f, profile);
          return h("tr", { style: `cursor:default;${dim ? "opacity:.35" : ""}` },
            h("td", {}, label, h("div", { class: "small muted mono" }, f.id)),
            h("td", {}, type, opts), h("td", { style: "text-align:center" }, req), h("td", {}, cond), h("td", {}, doc), h("td", {}, q),
            h("td", { style: "white-space:nowrap" }, btn("↑", "Move up", () => move(-1)), btn("↓", "Move down", () => move(1)),
              btn("✕", "Remove", () => { rows.splice(i, 1); draw(); })));
        }));
        const list = rows.filter((f) => !profile || applies(f, profile));
        asked.replaceChildren(...list.map((f) => h("li", {}, defaultQuestion(f),
          f.verify_against ? h("span", { class: "muted" }, ` — skipped if the ${f.verify_against.replaceAll("_", " ")} is read from a document`) : null)));
      };
      who.onchange = draw;
      const name = h("input", { "aria-label": "Your name", placeholder: "Your name", value: me ? me.username : "", readonly: !!me });
      const submit = h("button", { class: "btn primary", type: "button", onclick: async () => {
        if (!name.value.trim()) { notify("Enter your name: the approver must be someone else.", "error"); return; }
        submit.disabled = true;
        try {
          const fields = rows.map(({ _new, ...f }) => Object.fromEntries(Object.entries(f).filter(([, v]) =>
            v != null && v !== "" && !(Array.isArray(v) && !v.length) && !(typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length))));
          const out = await api("/policies/forms", { method: "POST", body: JSON.stringify({ product_id: pid, form_mode: mode.value, fields, by: name.value.trim() }) });
          location.hash = `#/config/builder/${out.id}`;
        } catch (err) {
          const m = (err.message || "").match(/"detail":"([^"]+)"/); notify(m ? m[1] : err.message, "error"); submit.disabled = false;
        }
      } }, "Submit for approval");
      editor.replaceChildren(
        h("div", { class: "filters", style: "justify-content:space-between;margin-bottom:10px;gap:10px" },
          h("label", { class: "small" }, "Questions: ", mode), h("label", { class: "small" }, "Preview for: ", who)),
        h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {},
          ["Field", "Type", "Required", "Shown to", "Read from document", "Question in chat", ""].map((t) => h("th", {}, t)))), table)),
        h("div", { class: "filters", style: "margin-top:10px;justify-content:space-between" },
          h("button", { class: "btn small", type: "button", onclick: () => { rows.push({ id: `field_${rows.length + 1}`, label: "", type: "text", required: true, when: {}, _new: true }); draw(); } }, "+ Add field"),
          h("span", { class: "filters" }, name, submit)),
        h("h3", { style: "margin-top:16px" }, "What the Virtual RM asks, in order"), asked,
        h("p", { class: "note", style: "margin-top:12px" }, "Each applicant is asked only the fields shown to them and not already known ",
          "(the CRM, the chat and the documents fill in the rest). Changes go live only after someone else approves them ",
          "on the review page; cases already in progress keep the version they started with."));
      draw();
    }
    select.addEventListener("change", show);
    body.append(h("div", { class: "panel" }, h("div", { class: "filters", style: "justify-content:space-between;margin-bottom:12px" },
        h("h2", { style: "margin:0" }, "Application form"), select), editor),
      h("div", { class: "panel", style: "margin-top:16px" }, h("h2", {}, "Form page preview (A2UI v1.0, published version)"), frame,
        h("p", { class: "note", style: "margin-top:12px" }, "The page customers get when a product sends a form link. ",
          cfg.forms_enabled ? "Forms are on." : "Forms are off: set PUBLIC_BASE_URL and FORM_SECRET to send them.")));
    await show();
  }
}

async function viewBuilder(body, arg, cfg) {
  if (arg.startsWith("copilot/")) return viewCopilot(body, arg.slice(8) || "active");
  if (arg.startsWith("agent/")) return viewAgentSpec(body, arg.slice(6));
  if (arg === "form") return viewFormEditor(body, cfg);
  return viewPolicies(body, arg);
}

async function viewPolicies(body, draftId) {
  const list = await api("/policies");
  if (!draftId) {
    const agents = await api("/policies/agents");
    const sources = [["active", `Active configuration (${list.active_version || "current"})`],
      ...list.drafts.filter((d) => ["draft", "published"].includes(d.status)).map((d) => [`draft:${d.id}`, `Policy: ${d.filename} (draft ${d.id})`])];
    const pick = h("select", { "aria-label": "Build from" }, sources.map(([v, l]) => h("option", { value: v }, l)));
    const aiLine = h("p", { class: "small", style: "margin:0 0 12px" }, "Checking the AI service…");
    api("/services").then((st) => {
      const ai = st.services.find((x) => x.id === "ai");
      if (!ai) { aiLine.remove(); return; }
      const [cls, label] = SERVICE_PILL[ai.status] || ["", ai.status];
      aiLine.replaceChildren("Reading a policy PDF needs the AI service: ", pill(cls, label), " ", h("span", { class: "muted" }, ai.detail),
        " ", h("a", { href: "#/config/channels" }, "All services →"));
    }).catch(() => aiLine.remove());
    body.append(aiLine);
    body.append(h("div", { class: "panel", style: "margin-bottom:16px" }, h("h2", {}, "Design an agent with the copilot"),
      h("p", { class: "small muted" }, "The copilot reads a policy's products, documents and questions, asks how the agent should ",
        "behave, and writes the agent file (Markdown), like config/voice/sbi_ram_agent.md."),
      h("div", { class: "filters" }, h("label", { class: "small" }, "Build from: ", pick),
        h("button", { class: "btn primary", type: "button", onclick: () => { location.hash = `#/config/builder/copilot/${encodeURIComponent(pick.value)}`; } }, "Start the copilot")),
      agents.length ? h("div", { style: "margin-top:16px" }, h("h3", {}, "Saved agents"), h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Agent", "Kind", "Saved", "File"].map((t) => h("th", {}, t)))),
        h("tbody", {}, agents.map((a) => h("tr", { onclick: () => { location.hash = `#/config/builder/agent/${a.id}`; } },
          h("td", { style: "font-weight:600" }, a.name), h("td", {}, a.kind === "voice" ? "Calling" : "Chat"),
          h("td", { class: "small muted" }, `${ago(a.created_at)}${a.created_by ? " · " + a.created_by : ""}`),
          h("td", { class: "small muted mono" }, a.path || "—"))))))) : null,
      h("p", { class: "small", style: "margin-top:12px" }, h("a", { href: "#/config/builder/form" }, "Edit the application form of the active configuration →"))));
  } else {
    body.append(h("div", { class: "filters", style: "margin-bottom:12px;justify-content:space-between" },
      h("a", { href: "#/config/builder" }, "← Agent builder"),
      h("a", { class: "btn primary", href: `#/config/builder/copilot/${encodeURIComponent("draft:" + draftId)}` }, "Design the agent with the copilot →")));
  }
  const file = h("input", { type: "file", accept: "application/pdf,.pdf", "aria-label": "Policy PDF" });
  const by = h("input", { type: "text", placeholder: "Uploaded by (your name)", "aria-label": "Uploaded by",
    value: me ? me.username : "", readonly: !!me, title: me ? "You are signed in: the upload is recorded under your username" : "" });
  const send = h("button", { class: "btn primary", type: "button", onclick: async () => {
    if (!file.files[0]) return notify("Choose a PDF first.", "error");
    if (!by.value.trim()) return notify("Say who is uploading: the approver must be someone else.", "error");
    send.disabled = true;
    try {
      const out = await api(`/policies?filename=${encodeURIComponent(file.files[0].name)}&uploaded_by=${encodeURIComponent(by.value.trim())}`,
        { method: "POST", body: file.files[0], headers: { "Content-Type": "application/pdf" } });
      location.hash = `#/config/builder/${out.id}`;
    } catch (err) { notify(detailOf(err, "Upload failed."), "error"); send.disabled = false; }
  } }, "Upload and read");
  body.append(h("div", { class: "panel" },
    h("h2", {}, "Build a configuration from a policy"),
    h("p", { class: "muted", style: "margin-top:-6px" }, "Upload a product policy or SOP (PDF, any number of products). It is read into ",
      "the information and documents each product needs, with the page and quote behind every item. Nothing runs until a second person approves it."),
    h("div", { class: "filters" }, file, by, send),
    list.drafts.length ? h("table", { style: "margin-top:14px" },
      h("thead", {}, h("tr", {}, ["#", "Policy", "Status", "Uploaded by", "Approved by", "Version"].map((t) => h("th", {}, t)))),
      h("tbody", {}, list.drafts.map((d) => h("tr", { onclick: () => { location.hash = `#/config/builder/${d.id}`; } },
        h("td", {}, d.id), h("td", {}, d.filename),
        h("td", {}, pill(d.status === "published" ? "complete" : d.status === "failed" ? "needs_rm" : "collecting", d.status)),
        h("td", {}, d.uploaded_by || "—"), h("td", {}, d.approved_by || "—"), h("td", { class: "mono small" }, d.published_version || "—")))))
      : h("p", { class: "muted" }, "No policies uploaded yet."),
    h("p", { class: "small muted", style: "margin-top:8px" }, "Active configuration: ", h("span", { class: "mono" }, list.active_version))));
  if (draftId) body.append(await policyDraft(Number(draftId)));
}

async function policyDraft(id) {
  const d = await api(`/policies/${id}`);
  const wrap = h("div", {});
  const refresh = async () => { wrap.replaceWith(await policyDraft(id)); };
  if (d.status === "extracting") {
    setTimeout(() => { if (location.hash === `#/config/builder/${id}`) refresh(); }, 3000);
    wrap.append(h("div", { class: "panel" }, h("h2", {}, d.filename), h("p", {}, `Reading ${d.pages} page(s)… this can take a minute.`)));
    return wrap;
  }
  if (d.status === "failed") {
    wrap.append(h("div", { class: "panel" }, h("h2", {}, d.filename),
      h("div", { class: "reason" }, h("span", { class: "tag" }, "Failed"), h("span", {}, d.error || "")),
      h("button", { class: "btn", type: "button", onclick: async () => { await api(`/policies/${id}/retry`, { method: "POST" }); refresh(); } }, "Read it again")));
    return wrap;
  }
  const products = d.products.map((p) => h("div", { class: "panel" },
    h("h2", {}, p.name), h("p", { class: "muted", style: "margin-top:-6px" }, p.description),
    h("h3", {}, "Who can apply"),
    h("dl", { class: "kv" }, Object.entries(p.eligibility).filter(([k, v]) => k !== "source" && v != null)
      .flatMap(([k, v]) => [h("dt", {}, k.replaceAll("_", " ")),
        h("dd", {}, typeof v === "number" ? v.toLocaleString("en-IN") : String(v), " ", srcTag(p.eligibility.source))])),
    p.applicant_questions.length ? h("div", {}, h("h3", { style: "margin-top:14px" }, "Asked in chat (decides the checklist; skipped if the CRM sends it)"),
      p.applicant_questions.map((q) => h("div", { class: "small" }, `${q.question} (${q.options.join(" / ")}) `, srcTag(q.source)))) : null,
    h("h3", { style: "margin-top:14px" }, "Information to collect"),
    h("table", {}, h("thead", {}, h("tr", {}, ["Field", "Type", "", "Source"].map((t) => h("th", {}, t)))),
      h("tbody", {}, p.information.map((f) => h("tr", { style: "cursor:default" }, h("td", {}, f.label), h("td", {}, f.type),
        h("td", { class: "small muted" }, f.asked_in_chat ? "asked in chat" : f.required ? "required" : "optional"), h("td", {}, srcTag(f.source)))))),
    h("h3", { style: "margin-top:14px" }, "Documents required"),
    h("table", {}, h("thead", {}, h("tr", {}, ["Document", "Applies to", "", "Source"].map((t) => h("th", {}, t)))),
      h("tbody", {}, p.documents.map((x) => h("tr", { style: "cursor:default" },
        h("td", {}, x.name, x.months_required && !/month/i.test(x.name) ? ` (${x.months_required} months)` : ""),
        h("td", { class: "small" }, x.applies), h("td", {}, x.included ? null : pill("needs_rm", "not executable")), h("td", {}, srcTag(x.source))))))));
  const issues = h("div", { class: "panel" }, h("h2", {}, `Issues · ${d.blocking_open} blocking open`),
    d.issues.length ? d.issues.map((i) => h("div", { class: "reason", style: "align-items:flex-start" },
      h("span", { class: "tag" }, `${i.severity} · ${i.kind}`),
      h("div", { style: "flex:1" }, h("div", {}, (i.product_id ? `[${i.product_id}] ` : "") + i.text),
        i.source ? h("div", { class: "small muted" }, `p.${i.source.page}: “${i.source.quote}”`) : null,
        i.resolution ? h("div", { class: "small" }, `Decided by ${i.resolution.by}: ${i.resolution.note}`) : null),
      i.resolution || d.status !== "draft" ? null : h("button", { class: "btn small", type: "button", onclick: async () => {
        const note = prompt("Decision (recorded with the published configuration):"); if (!note) return;
        const who = me ? me.username : prompt("Decided by:"); if (!who) return;
        await api(`/policies/${id}/issues/${i.key}/resolve`, { method: "POST", body: JSON.stringify({ note, by: who }) }); refresh();
      } }, "Resolve"))) : h("p", { class: "muted" }, "No issues."));
  const sim = h("div", { class: "panel" }, h("h2", {}, "Sample applicants: what each would be asked for"),
    h("table", {}, h("thead", {}, h("tr", {}, ["Product", "Applicant", "Documents"].map((t) => h("th", {}, t)))),
      h("tbody", {}, d.simulation.map((r) => h("tr", { style: "cursor:default" }, h("td", {}, r.product),
        h("td", { class: "small" }, Object.entries(r.applicant).map(([k, v]) => v ? `${k.replaceAll("_", " ")}: ${v}` : k).join("; ")),
        h("td", { class: "small" }, r.documents.join(", ")))))));
  const editor = h("textarea", { class: "mono", style: "width:100%;min-height:260px;font-size:12px", "aria-label": "Generated configuration" });
  editor.value = d.config_yaml || "";
  const config = h("div", { class: "panel" }, h("h2", {}, "Generated configuration", d.edited ? " (edited)" : ""),
    h("p", { class: "small muted" }, "This is exactly what will run. Edits are re-checked, and the approval record notes that it was edited."),
    editor, d.status === "draft" ? h("button", { class: "btn", type: "button", style: "margin-top:8px", onclick: async () => {
      await api(`/policies/${id}/config`, { method: "PUT", body: JSON.stringify({ yaml: editor.value }) }); refresh();
    } }, "Save and re-check") : null);
  const approver = h("input", { type: "text", placeholder: "Approver (not the uploader)", "aria-label": "Approver",
    value: me ? me.username : "", readonly: !!me, title: me ? "You approve as yourself; it must be someone other than the uploader" : "" });
  const note = h("input", { type: "text", placeholder: "Approval note", "aria-label": "Approval note", style: "flex:1" });
  const publish = h("button", { class: "btn primary", type: "button", disabled: d.blocking_open > 0 || d.status !== "draft", onclick: async () => {
    if (!approver.value.trim()) return notify("Name the approver.", "error");
    try {
      const out = await api(`/policies/${id}/publish`, { method: "POST", body: JSON.stringify({ approver: approver.value, note: note.value }) });
      notify(`Published ${out.version}. New cases use it; cases in progress keep their version.`); refresh();
    } catch (err) { notify(detailOf(err, "Could not publish."), "error"); }
  } }, "Approve & publish");
  const approve = h("div", { class: "panel" }, h("h2", {}, "Approval"),
    d.status === "published"
      ? h("p", {}, "Published as ", h("span", { class: "mono" }, d.published_version), ` by ${d.approved_by}. ${d.approval_note || ""}`)
      : h("div", {}, h("p", { class: "small muted" }, d.blocking_open ? `Resolve or fix the ${d.blocking_open} blocking issue(s) first.`
          : `Uploaded by ${d.uploaded_by || "unknown"}; a different person must approve.`), h("div", { class: "filters" }, approver, note, publish)));
  wrap.append(h("div", { class: "panel" }, h("h2", {}, d.filename),
    h("p", { class: "small muted" }, `${d.pages} pages · ${d.products.length} product(s) · uploaded by ${d.uploaded_by || "unknown"} · status ${d.status}`)),
    h("div", { class: "grid halves" }, products), issues, sim, config, approve);
  return wrap;
}

async function viewConfig(root, tab = "builder") {
  const cfg = await api("/config");
  const tabs = [["builder", "Agent builder"], ["channels", "Channels"], ["users", "Users"]];
  const [first = "builder", ...rest] = (tab || "builder").split("/");
  const tabName = first === "policies" ? "builder" : first, tabArg = rest.join("/");
  const body = h("div", {});
  root.replaceChildren(
    h("div", { class: "view-head" }, h("div", {}, h("h1", {}, "Configuration"),
      h("div", { class: "muted" }, `What ${cfg.client.name} has set up. The Virtual RM follows these rules exactly.`))),
    h("nav", { class: "tabs", "aria-label": "Configuration" }, tabs.map(([id, label]) =>
      h("a", { href: `#/config/${id}`, class: tabName === id ? "active" : "" }, label))),
    body,
    ...(tabName === "channels" ? [h("p", { class: "note", style: "margin-top:16px" }, "Channel settings come from the server's ",
      "environment (.env) and its configuration file. Products, documents and questions come from the policies in the ",
      "Agent builder.")] : []));
  if (tabName === "builder") return viewBuilder(body, tabArg, cfg);
  if (tabName === "users") return viewUsers(body);

  if (tab === "channels") {
    body.append(servicesPanel());
    const all = [["wa", "WhatsApp Business"], ["tg", "Telegram"], ["em", "Email"]];
    const w = cfg.channels_config.whatsapp, em = cfg.channels_config.email;
    body.append(h("div", { class: "grid halves" },
      h("div", { class: "panel" }, h("h2", {}, "Customer channels"), all.map(([id, label]) => h("div", { class: "req" },
        h("div", { class: "req-top" }, h("span", { class: "chan", style: "color:var(--text);font-weight:600" }, icon(CHANNELS[id][1]), label),
          cfg.active_channels.includes(id) ? pill("complete", "Connected") : pill("", "Not configured"))))),
      h("div", { class: "panel" }, h("h2", {}, "Channel settings"),
        h("h3", {}, "WhatsApp templates (outside 24h window)"),
        h("dl", { class: "kv" }, h("dt", {}, "Reminder"), h("dd", { class: "mono" }, w.reengage_template || "—"),
          h("dt", {}, "RM alert"), h("dd", { class: "mono" }, w.rm_alert_template || "—"), h("dt", {}, "Language"), h("dd", {}, w.template_language)),
        h("h3", { style: "margin-top:14px" }, "Email"),
        h("dl", { class: "kv" }, h("dt", {}, "Subject"), h("dd", {}, em.subject.replace("{client}", cfg.client.name)),
          h("dt", {}, "Check every"), h("dd", {}, `${em.poll_seconds}s`), h("dt", {}, "Sender check"), h("dd", {}, em.require_sender_auth ? "DKIM or SPF must pass" : "Off")),
        h("h3", { style: "margin-top:14px" }, "RM alerts go to"),
        cfg.rm_ids.length ? h("div", { class: "filters" }, cfg.rm_ids.map((r) => h("span", { class: "pill mono" }, r))) : h("div", { class: "muted" }, "No RMs configured (RM_IDS)."))));
  }
}

// ---------------------------------------------------------------- live service status
const SERVICE_PILL = { live: ["complete", "Live"], down: ["needs_rm", "Not live"], not_configured: ["", "Not set up"],
  unverified: ["new", "Set up, not verified"] };

function servicesPanel() {
  const rows = h("div", {}, h("p", { class: "muted small" }, "Checking each service…"));
  const when = h("span", { class: "small muted" });
  const load = async (refresh) => {
    rows.replaceChildren(h("p", { class: "muted small" }, refresh ? "Checking each service now…" : "Checking each service…"));
    try {
      const s = await api(`/services${refresh ? "?refresh=1" : ""}`);
      when.textContent = s.checked_at ? `Checked ${ago(s.checked_at)}` : "";
      rows.replaceChildren(...s.services.map((x) => {
        const [cls, label] = SERVICE_PILL[x.status] || ["", x.status];
        return h("div", { class: "req" }, h("div", { class: "req-top" },
          h("span", { class: "req-name" }, x.name), pill(cls, label)),
          h("div", { class: "small" }, x.detail),
          x.used_for ? h("div", { class: "small muted" }, `Used for: ${x.used_for}`) : null);
      }));
    } catch (err) { rows.replaceChildren(h("p", { class: "small" }, `Could not check: ${err.message}`)); }
  };
  load(false);
  return h("div", { class: "panel", style: "margin-bottom:16px" },
    h("div", { class: "filters", style: "justify-content:space-between;gap:12px" }, h("h2", { style: "margin:0" }, "Live services"),
      h("span", { class: "filters", style: "gap:10px" }, when,
        h("button", { class: "btn small", type: "button", onclick: () => load(true) }, "Check now"))),
    h("p", { class: "small muted" }, "Each service is tested with a small real request, so this shows whether it actually works ",
      "(for example, a key with no credits shows as not live)."), rows);
}

// ---------------------------------------------------------------- copilot: interview -> agent file
const downloadText = (name, text) => {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: "text/markdown" }));
  a.download = name.replace(/[^\w.-]+/g, "-");
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
};

async function viewCopilot(body, source) {
  const q = await api(`/policies/agent-questions?source=${encodeURIComponent(source)}`);
  const answers = {};
  const suggested = (x) => (x && typeof x === "object" && !Array.isArray(x) ? x[answers.kind || "chat"] : x);
  const log = h("div", { class: "cp-log", role: "log", "aria-live": "polite" });
  const controls = h("div", { class: "cp-controls" });
  const preview = h("textarea", { class: "mono cp-preview", "aria-label": "Agent file (Markdown)", spellcheck: "false" });
  let edited = false, i = 0, timer = null;
  preview.addEventListener("input", () => { edited = true; });
  const say = (who, text) => { log.append(h("div", { class: `cp-msg ${who}` }, text)); log.scrollTop = log.scrollHeight; };
  const labelOf = (qq, v) => qq.type === "multi" ? (v.length ? qq.options.filter(([k]) => v.includes(k)).map(([, l]) => l).join(", ") : "None")
    : qq.type === "choice" ? (qq.options.find(([k]) => k === v) || [null, v])[1] : (v || "(nothing)");
  const refresh = () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const out = await api("/policies/agent-preview", { method: "POST", body: JSON.stringify({ source, answers }) });
      if (!edited) preview.value = out.markdown;
    }, 120);
  };
  const answer = (v) => {
    const qq = q.questions[i];
    answers[qq.id] = v;
    say("me", labelOf(qq, v));
    i += 1; edited = false; refresh(); ask();
  };
  const saveRow = h("div", { class: "filters", style: "gap:8px" },
    h("button", { class: "btn primary", type: "button", onclick: async (e) => {
      e.target.disabled = true;
      try {
        const out = await api("/policies/agents", { method: "POST", body: JSON.stringify({ source, answers, markdown: preview.value }) });
        location.hash = `#/config/builder/agent/${out.id}`;
      } catch (err) { notify(detailOf(err, "Could not save the agent."), "error"); e.target.disabled = false; }
    } }, "Save agent"),
    h("button", { class: "btn", type: "button", onclick: () => downloadText(`${answers.name || "agent"}.md`, preview.value) }, "Download .md"),
    h("button", { class: "btn", type: "button", onclick: () => route() }, "Start over"));
  function ask() {
    controls.replaceChildren();
    if (i >= q.questions.length) {
      say("bot", "That's everything I need. The agent file is on the right: read it, change anything you like, then save it.");
      controls.append(saveRow);
      return;
    }
    const qq = q.questions[i], d = suggested(qq.default);
    say("bot", `${i + 1}/${q.questions.length} · ${qq.ask}`);
    if (qq.type === "choice") {
      controls.append(h("div", { class: "filters", style: "gap:8px" }, qq.options.map(([k, l]) =>
        h("button", { class: `chip${k === d ? " suggested" : ""}`, type: "button", onclick: () => answer(k) }, l, k === d ? " ★" : ""))));
    } else if (qq.type === "multi") {
      const picked = new Set(Array.isArray(d) ? d : []);
      const chips = qq.options.map(([k, l]) => {
        const b = h("button", { class: "chip", type: "button", "aria-pressed": String(picked.has(k)) }, l);
        b.onclick = () => { picked.has(k) ? picked.delete(k) : picked.add(k); b.setAttribute("aria-pressed", String(picked.has(k))); };
        return b;
      });
      controls.append(h("div", { class: "filters", style: "gap:8px" }, chips),
        h("button", { class: "btn primary small", type: "button", style: "margin-top:10px", onclick: () => answer([...picked]) }, "Continue"));
    } else {
      const input = h("input", { "aria-label": qq.ask, style: "flex:1;min-width:220px" });
      input.value = d || "";
      controls.append(h("form", { class: "filters", style: "gap:8px", onsubmit: (e) => { e.preventDefault(); answer(input.value.trim()); } },
        input, h("button", { class: "btn primary small", type: "submit" }, "Continue")));
      input.focus();
    }
  }
  body.append(h("div", { class: "filters", style: "margin-bottom:12px" }, h("a", { href: "#/config/builder" }, "← Agent builder")),
    h("div", { class: "detail-grid" },
      h("div", { class: "panel" }, h("h2", {}, "Copilot"),
        h("p", { class: "small muted" }, `From ${q.label}: ${q.facts.products} product(s), ${q.facts.documents} document rule(s), `,
          `${q.facts.fields} information field(s). The suggested answer is marked ★.`), log, controls),
      h("div", { class: "panel" }, h("h2", {}, "Agent file (Markdown)"),
        h("p", { class: "small muted" }, "Updates as you answer. You can edit it before saving."), preview)));
  say("bot", `Hi${me ? " " + me.name.split(" ")[0] : ""}. I've read ${q.label}. I'll ask ${q.questions.length} short questions about how the agent should work, then write its file.`);
  refresh();
  ask();
}

async function viewAgentSpec(body, id) {
  const a = await api(`/policies/agents/${encodeURIComponent(id)}`);
  body.append(h("div", { class: "filters", style: "margin-bottom:12px" }, h("a", { href: "#/config/builder" }, "← Agent builder")),
    h("div", { class: "panel" },
      h("div", { class: "filters", style: "justify-content:space-between;gap:12px" },
        h("div", {}, h("h2", { style: "margin:0" }, a.name),
          h("div", { class: "small muted" }, `${a.kind === "voice" ? "Calling" : "Chat"} assistant · saved ${time(a.created_at)}`,
            a.created_by ? ` by ${a.created_by}` : "", a.path ? ` · ${a.path}` : "")),
        h("span", { class: "filters", style: "gap:8px" },
          h("button", { class: "btn primary", type: "button", onclick: () => downloadText(`${a.name}.md`, a.markdown) }, "Download .md"),
          h("a", { class: "btn", href: `#/config/builder/copilot/${encodeURIComponent(a.source)}` }, "Build another"))),
      h("pre", { class: "mono cp-file" }, a.markdown)));
}

// ---------------------------------------------------------------- boot
function applyTheme(t) {
  if (t) document.documentElement.dataset.theme = t; else delete document.documentElement.dataset.theme;
}
applyTheme(store.getLocal("console-theme"));
$("#theme-toggle").addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme
    ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  const next = dark ? "light" : "dark";
  applyTheme(next); store.setLocal("console-theme", next);
});
$("#sign-out").addEventListener("click", signOut);
$("#login-form").addEventListener("submit", (e) => { e.preventDefault(); signIn($("#username").value, $("#password").value); });
$("#setup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const user = await postSession("setup", { console_key: $("#setup-key").value, name: $("#setup-name").value,
    username: $("#setup-user").value, password: $("#setup-pass").value }, $("#setup-error"));
  if (user) { $("#setup-key").value = $("#setup-pass").value = ""; await enter(user); }
});
for (const s of document.querySelectorAll("[data-icon]")) s.append(icon(s.dataset.icon));
setInterval(() => { $("#clock").textContent = new Date().toLocaleString([], { weekday: "long", hour: "2-digit", minute: "2-digit" }); }, 1000);
window.addEventListener("hashchange", route);

store.del("console-key");  // the old shared-key sign-in is gone: everyone signs in as themselves
(async () => {
  const s = await fetch("/api/session").then((r) => r.json()).catch(() => ({}));
  if (s.user) return enter(s.user);
  $("#login").hidden = false;
  $("#setup-form").hidden = !s.setup_needed;
  $("#login-form").hidden = !!s.setup_needed;
})();
