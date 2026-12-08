import "./codex-limits.css";
import { compactNumber } from "./format.js";

const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const dateTime = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const hour = 3600_000;
const maxAge = 60_000;
const cache = new Map(), pending = new Map();
let days = 7;
let historyOpen = false;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function duration(minutes, slot) {
  if (!minutes) return slot === "primary" ? "Primary window" : "Secondary window";
  if (minutes % 1440 === 0) return (minutes / 1440) + "-day window";
  if (minutes % 60 === 0) return (minutes / 60) + "-hour window";
  return minutes + "-minute window";
}

function label(w) {
  return (w.pool === "Codex" ? "" : w.pool + " · ") + duration(w.window_minutes, w.slot);
}

function detail(name, value) {
  const line = el("div", null, "cq-detail");
  line.append(el("span", name), el("strong", value));
  return line;
}

function windowView(w) {
  const box = el("div", null, "cq-window");
  const title = el("div", null, "cq-window-head");
  title.append(el("h3", label(w)), el("strong", number.format(w.used_percent) + "% used"));
  const meter = el("progress");
  meter.max = 100;
  meter.value = w.used_percent;
  meter.setAttribute("aria-label", label(w) + " used");
  const fresh = w.fresh && (!w.resets_at || w.resets_at * 1000 > Date.now());
  const reset = w.resets_at ? dateTime.format(w.resets_at * 1000) : "Unknown";
  box.append(title, meter, detail("Remaining at last reading", number.format(100-w.used_percent) + "%"),
    detail("Reported reset", reset));
  const pace = fresh && w.pace_per_hour != null ? number.format(w.pace_per_hour) + " pp/h" : "—";
  const paceLabel = w.pace_minutes && fresh ? "Spend pace · " + Math.round(w.pace_minutes) + " min" : "Spend pace";
  box.append(detail(paceLabel, pace));
  if (w.last_interval && fresh) {
    const interval = w.last_interval;
    const conversion = detail("Local tokens / 1 pp", compactNumber(interval.tokens_per_point));
    conversion.title = number.format(interval.tokens) + " local tokens over " + number.format(interval.points) +
      " percentage points, " + dateTime.format(interval.start_ms) + " – " + dateTime.format(interval.end_ms);
    box.append(conversion);
  }
  return box;
}

function trace(w, end, period) {
  const element = el("div", null, "cq-trace");
  element.append(el("span", label(w)));
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 280 47");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", label(w) + " measured utilization over " + period + " days, zero to 100 percent");
  const start = end - period*24*hour;
  for (const segment of w.segments) {
    const points = segment.filter(([t]) => t >= start);
    if (!points.length) continue;
    const xy = points.map(([t,v]) => [2+(t-start)/(end-start)*276, 45-v*.43]);
    const shape = document.createElementNS(svg.namespaceURI, xy.length > 1 ? "polyline" : "circle");
    if (xy.length > 1) shape.setAttribute("points", xy.map(p=>p.join(",")).join(" "));
    else {
      shape.setAttribute("cx", xy[0][0]); shape.setAttribute("cy", xy[0][1]); shape.setAttribute("r", "1.5");
    }
    svg.append(shape);
  }
  element.append(svg);
  return element;
}

function history(payload, refresh) {
  const node = el("details", null, "cq-history");
  node.open = historyOpen;
  node.addEventListener("toggle", () => { if (node.isConnected) historyOpen = node.open; });
  node.append(el("summary", "Usage and resets"));
  const select = el("select");
  select.setAttribute("aria-label", "Limit history range");
  for (const n of [7,30,90]) {
    const option = el("option", "Last " + n + " days");
    option.value = n; option.selected = n === days; select.append(option);
  }
  select.addEventListener("change", () => { days = Number(select.value); refresh(); });
  node.append(select);
  const plots = el("div", null, "cq-plots");
  for (const w of payload.windows) plots.append(trace(w, payload.observed_ms, payload.days));
  node.append(plots);
  const intervals = payload.windows.flatMap(w => w.intervals.map(i => ({...i, name:label(w)})))
    .sort((a,b) => b.end_ms-a.end_ms);
  if (intervals.length) {
    const scroll = el("div", null, "cq-intervals");
    scroll.tabIndex = 0;
    scroll.setAttribute("aria-label","Recent measured spend intervals");
    const table = el("table");
    table.append(el("caption", "Recent measured spend"));
    const header = table.createTHead().insertRow();
    for (const title of ["Window","Measured interval","Used","Pace","Local tokens / 1 pp"]) header.append(el("th",title));
    const body = table.createTBody();
    for (const i of intervals) {
      const tr = body.insertRow();
      for (const value of [i.name,dateTime.format(i.start_ms)+" – "+dateTime.format(i.end_ms),
        number.format(i.points)+" pp",number.format(i.pace)+" pp/h",
        i.tokens_per_point == null ? "—" : compactNumber(i.tokens_per_point)]) tr.append(el("td",value));
    }
    scroll.append(table); node.append(scroll);
  }
  if (!payload.events.length) node.append(el("p", "No reset or credit changes observed in this period."));
  else {
    const list = el("ul", null, "cq-changes");
    for (const e of payload.events) {
      const row = el("li");
      const what = e.kind === "credits" ? "Reset credits" : label(e);
      const suffix = e.kind === "credits" ? "" : "%";
      row.append(el("span", what + " · " + number.format(e.before) + suffix + " → " + number.format(e.after) + suffix),
        el("span", dateTime.format(e.from_ms) + " – " + dateTime.format(e.to_ms)));
      list.append(row);
    }
    node.append(el("p", "Changes are bracketed by the two readings shown."), list);
  }
  return node;
}

async function read(period) {
  const cached = cache.get(period);
  if (cached && Date.now()-cached.at < maxAge) return cached.payload;
  if (!pending.has(period)) pending.set(period, fetch("/api/limits/card?days="+period, {cache:"no-store"}).then(async response => {
    if (!response.ok) throw new Error("Limits unavailable");
    const payload = await response.json();
    cache.set(period,{payload,at:Date.now()});
    return payload;
  }).finally(() => { pending.delete(period); }));
  return pending.get(period);
}

class CodexLimitsCard extends HTMLElement {
  connectedCallback() {
    this.update();
    this.timer = setInterval(() => { if (!document.hidden) this.update(); }, maxAge);
  }
  disconnectedCallback() { clearInterval(this.timer); }
  async update() {
    const period = days;
    let payload;
    try { payload = await read(period); }
    catch {
      if (this.isConnected && period === days) this.replaceChildren(el("p", "Codex limits could not be loaded.", "cq-error"));
      return;
    }
    if (!this.isConnected || period !== days) return;
    if (!payload.enabled) { this.replaceChildren(); return; }
    const card = el("section", null, "metric-group cq-card");
    card.setAttribute("aria-label", "Codex account limits");
    const header = el("div", null, "metric-group-heading cq-header");
    header.append(el("h2", "Codex account limits"));
    const status = el("span", null, "cq-status");
    if (payload.reset_credits != null) status.append(el("b", "Reset credits " + number.format(payload.reset_credits)));
    if (payload.observed_ms) status.append(el("span", "Measured " + dateTime.format(payload.observed_ms)));
    header.append(status); card.append(header);
    if (!payload.windows.length) card.append(el("p", payload.last_status ? "Latest poll: " + payload.last_status + ". No measured windows in this period." : "Waiting for the first Codex account reading."));
    else {
      if (payload.last_status !== "ok" || Date.now()-payload.observed_ms > hour/2)
        card.append(el("p", "Showing the last successful reading. Current usage is unknown.", "cq-warning"));
      const windows = el("div", null, "cq-windows");
      for (const w of payload.windows) windows.append(windowView(w));
      card.append(windows, history(payload, () => this.update()));
    }
    const focused = this.contains(document.activeElement) ? document.activeElement.tagName : "";
    this.replaceChildren(card);
    if (["SUMMARY","SELECT"].includes(focused)) this.querySelector(focused.toLowerCase())?.focus({preventScroll:true});
  }
}
customElements.define("codex-limits-card", CodexLimitsCard);
