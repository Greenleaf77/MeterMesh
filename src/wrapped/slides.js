import { compactNumber, formatDuration } from "../format.js";
import { WRAPPED_YEAR } from "./config.js";

const countFormat = new Intl.NumberFormat("en-US");
const decimalFormat = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });
const moneyFormat = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const dateFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
const providerLabels = { all: "All Providers", codex: "Codex", claude: "Claude", opencode: "OpenCode", antigravity: "Antigravity", zcode: "ZCode", cliproxy: "CLIProxy" };
const providerColors = { codex: "#8fe9ba", claude: "#f3aa86", opencode: "#8bdcff", antigravity: "#c3aaff", zcode: "#8ec5ff", cliproxy: "#ff9eb5" };
const htmlEntities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

export const formatCount = (value) => countFormat.format(value ?? 0);
export const formatMoney = (value) => moneyFormat.format(value ?? 0);
export const formatDecimal = (value) => decimalFormat.format(value ?? 0);
export const formatStoryDate = (value) => value ? dateFormat.format(new Date(`${value}T00:00:00Z`)) : "—";
export const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => htmlEntities[char]);

export function navigateSlide(index, displacement, total) {
  return Math.max(0, Math.min(total - 1, index + displacement));
}

function heading(kicker, title, caption = "") {
  return `<header class="ww-heading">
    <p class="ww-kicker">${kicker}</p>
    <h2 data-wrapped-heading tabindex="-1">${title}</h2>
    ${caption ? `<p class="ww-caption">${caption}</p>` : ""}
  </header>`;
}

function stat(label, value, className = "") {
  return `<div class="ww-stat ${className}"><strong>${value}</strong><span>${label}</span></div>`;
}

function counting(value, format = "count") {
  return `<span data-wrapped-count="${Number(value ?? 0)}" data-count-format="${format}">${
    format === "decimal" ? formatDecimal(value) : formatCount(value)
  }</span>`;
}

function cover(payload, { provider, scope, status, hostScope, fallbackHost, pricingPending, pricingError, pricingRefreshed }) {
  const year = Number(payload?.meta?.year ?? WRAPPED_YEAR);
  const hasData = !["loading", "error", "disabled", "host_unavailable"].includes(status) && payload?.meta?.has_data;
  const showPricingNotice = hasData && payload.meta.pricing_source === "bundled fallback";
  const options = ["all", provider].filter((value, index) => index === 0 || value !== "all");
  const fallbackTarget = fallbackHost === "local" ? "local" : "all";
  const fallbackLabel = fallbackTarget === "local" ? "Local" : "All hosts";
  const hostUnavailableMessage = `Host “${escapeHtml(hostScope || "remote")}” is no longer available. Switch to ${fallbackLabel} explicitly to view or export Wrapped.`;
  const message = {
    loading: "Reading your local usage…",
    error: "Couldn’t load your Wrapped. Try again.",
    disabled: "Wrapped is currently unavailable.",
    host_unavailable: hostUnavailableMessage
  }[status] || (hasData ? "A year of making things with AI." : `No usage in ${year} for this scope.`);
  const scopeButtons = options.length > 1 && status !== "disabled" && status !== "host_unavailable" ? `
    <div class="ww-scope" aria-label="Wrapped provider scope" role="group" data-export-hide data-export-collapse>
      ${options.map((value) => `<button type="button" data-wrapped-provider="${value}" aria-pressed="${scope === value}">${providerLabels[value]}</button>`).join("")}
    </div>` : "";
  const pricingNotice = showPricingNotice ? `
    <div class="ww-pricing-notice">
      <strong>Live pricing isn't loaded yet</strong>
      <p>Using bundled fallback rates — some models may show $0.00 or older API estimates.</p>
      ${pricingError ? `<p role="alert">${escapeHtml(pricingError)}</p>` : ""}
    </div>
    <div class="ww-pricing-actions" data-export-hide data-export-collapse>
      <button class="ww-primary" type="button" data-action="retry-pricing"${pricingPending ? ' disabled aria-busy="true"' : ""}>${pricingPending ? "Fetching live pricing…" : "Retry live pricing"}</button>
      <button type="button" data-action="start">Continue with fallback</button>
    </div>` : "";
  const hostSwitch = status === "host_unavailable" ? `
    <div class="ww-pricing-actions" data-export-hide data-export-collapse>
      <button class="ww-primary" type="button" data-wrapped-switch-host="${escapeHtml(fallbackTarget)}">Switch to ${fallbackLabel}</button>
    </div>` : "";
  const start = hasData && !showPricingNotice ? `
    ${pricingRefreshed ? '<p class="ww-pricing-confirmed" role="status">Live pricing loaded</p>' : ""}
    <button class="ww-primary" type="button" data-wrapped-next data-export-hide data-export-collapse>Start Wrapped <span aria-hidden="true">→</span></button>` : "";
  return `<div class="ww-cover${showPricingNotice ? " ww-cover-with-pricing" : ""}">
    <p class="ww-kicker ww-cover-logo">MeterMesh <span></span> YEAR IN REVIEW</p>
    <div class="ww-cover-art" aria-hidden="true">
      <i></i><i></i><i></i><i></i><b>${year}</b>
    </div>
    <h2 data-wrapped-heading tabindex="-1">Your ${year} MeterMesh Wrapped</h2>
    <p class="ww-caption" role="status">${message}</p>
    ${scopeButtons}
    ${hostSwitch || pricingNotice || start}
    ${status === "error" ? '<button class="ww-primary" type="button" data-wrapped-retry>Try again</button>' : ""}
  </div>`;
}

function opener({ opener: data }) {
  return `${heading("01 / THE BIG PICTURE", "Look what you made", "One year, measured in conversations.")}
    <div class="ww-opener-metrics">
      ${stat("Requests", counting(data.total_requests), "ww-opener-lead")}
      ${stat("Sessions", counting(data.total_sessions))}
      ${stat("Active hours", counting(data.active_hours, "decimal"))}
    </div>`;
}

function calendars({ calendars: data }) {
  const months = data.months.map((month) => `
    <section class="ww-month" aria-label="${escapeHtml(month.name)}">
      <h3>${escapeHtml(month.name.slice(0, 3))}</h3>
      <div class="ww-month-grid">
        ${"<i></i>".repeat(month.first_weekday)}
        ${month.days.map((day) => `<span class="ww-day" data-level="${Number(day.level)}" title="${
          escapeHtml(`${formatStoryDate(day.date)} · ${formatCount(day.requests)} requests · ${formatCount(day.tokens)} tokens · ${formatDecimal(day.active_minutes)} min active`)
        }">${Number(day.day)}</span>`).join("")}
      </div>
    </section>`).join("");
  return `${heading("02 / THE RHYTHM", "Your year in 12 calendars")}
    <div class="ww-calendars">${months}</div>
    <div class="ww-two-up">
      ${stat("Active days", formatCount(data.active_days))}
      ${stat("Longest streak", `${formatCount(data.longest_streak.days)} days`)}
    </div>
    <div class="ww-workdays">
      <div><span>Workdays · ${formatCount(data.workday_requests)}</span><span>Non-workdays · ${formatCount(data.weekend_requests)}</span></div>
      <div class="ww-split" role="img" aria-label="${formatDecimal(data.weekend_share_pct)} percent of requests on non-workdays">
        <span style="width:${Number(data.weekend_share_pct)}%"></span>
      </div>
    </div>
    ${data.longest_break_days ? `<p class="ww-note">Longest break: ${formatCount(data.longest_break_days)} days</p>` : ""}`;
}

function clock({ clock: data, meta }) {
  const max = Math.max(1, ...data.hours.map((hour) => hour.requests));
  const bars = data.hours.map((hour) => `<span class="ww-clock-bar" ${hour.hour === data.peak_hour ? "data-peak" : ""}
    title="${String(hour.hour).padStart(2, "0")}:00 · ${formatCount(hour.requests)} requests"
    style="--fill:${hour.requests / max * 100}%"><i></i></span>`).join("");
  const weekdays = data.weekdays.map((day) => `<span ${day.weekday === data.busiest_weekday ? 'data-peak aria-current="true"' : ""}
    title="${escapeHtml(day.label)} · ${formatCount(day.requests)} requests">${escapeHtml(day.label.slice(0, 3))}</span>`).join("");
  const busiest = data.weekdays.find((day) => day.weekday === data.busiest_weekday);
  return `${heading("03 / THE BODY CLOCK", "The AI Clock")}
    <div class="ww-clock-peak"><strong>${escapeHtml(data.peak_hour_label)}</strong><span class="ww-chip">${escapeHtml(data.chronotype)}</span></div>
    <p class="ww-note">Peak hour · ${escapeHtml(meta.timezone)}</p>
    <div class="ww-clock-bars" role="img" aria-label="Requests by hour, peaking at ${escapeHtml(data.peak_hour_label)}">${bars}</div>
    <div class="ww-axis" aria-hidden="true"><span>00</span><span>06</span><span>12</span><span>18</span><span>23</span></div>
    ${stat("Night Owl requests · 00:00–05:59", `${formatCount(data.night_requests)} <small>(${formatDecimal(data.night_share_pct)}%)</small>`)}
    <p class="ww-note">Busiest weekday${busiest ? ` · ${escapeHtml(busiest.label)}` : ""}</p>
    <div class="ww-weekdays">${weekdays}</div>`;
}

function twin({ twin: { home, twin: match }, clock: data }) {
  const sync = match.is_same_zone;
  const offset = Number(match.offset_diff_hours);
  const homeTime = home.time_at_peak ?? match.local_peak_time;
  const description = sync ? "Your peak is already their afternoon." : "Where your peak meets the middle of the afternoon.";
  return `${heading("04 / SAME RHYTHM, SOMEWHERE ELSE", sync ? "Perfect Sync!" : "Time-Zone Twin", description)}
    <canvas class="ww-globe" data-wrapped-globe aria-hidden="true"></canvas>
    <div class="ww-twin-cities">
      ${stat(`${escapeHtml(home.approximate ? "Reference city" : "Your time zone")} · ${escapeHtml(homeTime)}`, escapeHtml(home.city))}
      <span aria-hidden="true">↔</span>
      ${stat(`${sync ? "Same zone" : "Twin"} · ${escapeHtml(match.twin_time_at_peak)}`, escapeHtml(match.city))}
    </div>
    <p class="ww-note">${sync ? escapeHtml(data.chronotype) : `${offset > 0 ? "+" : ""}${offset}h from your zone`}${
      match.twin_date_at_peak !== match.local_peak_date ? ` · ${formatStoryDate(match.twin_date_at_peak)} in ${escapeHtml(match.city)}` : ""
    }${home.approximate || match.approximate ? " · approximate city match" : ""}</p>`;
}

function arena({ providers: data }) {
  const entries = data.items.filter((item) => item.requests > 0);
  const rows = entries.map((item) => `<li style="--provider-color:${providerColors[item.provider] || "currentColor"}">
    <span>${escapeHtml(item.label)}</span><strong>${formatDecimal(item.share_pct)}%</strong>
    <div><i style="width:${Number(item.share_pct)}%"></i></div>
  </li>`).join("");
  const totals = data.monthly.map((month) => Object.values(month.totals_by_provider).reduce((sum, value) => sum + value, 0));
  const maximum = Math.max(1, ...totals);
  return `${heading("05 / THE MATCHUP", "Provider Arena", "Share of your tokens, including cache.")}
    <ol class="ww-arena">${rows}</ol>
    <p class="ww-note">The year, month by month</p>
    <div class="ww-monthly">
      ${data.monthly.map((month, index) => `<div title="${escapeHtml(month.label)} · ${formatCount(totals[index])} tokens${
        month.dominant_provider ? ` · ${escapeHtml(providerLabels[month.dominant_provider])} led` : ""
      }"><div>${entries.map(({ provider }) => `<i style="height:${(month.totals_by_provider[provider] ?? 0) / maximum * 100}%;background:${
        providerColors[provider] || "currentColor"
      }"></i>`).join("")}</div><small>${escapeHtml(month.label.slice(0, 1))}</small></div>`).join("")}
    </div>`;
}

function models({ models: data }) {
  const countdown = data.top.slice(0, 3).map((item, index) => ({ item, rank: index + 1 })).reverse();
  return `${heading("06 / ON REPEAT", "Top Models Countdown", `${formatCount(data.distinct_count)} distinct models explored.`)}
    <div class="ww-countdown">
      ${countdown.map(({ item, rank }, index) => `<div ${rank === 1 ? 'class="ww-favorite"' : ""} style="--reveal:${index * 280}ms">
        <span>#${rank}${rank === 1 ? " · Favorite model" : ""}</span><strong>${escapeHtml(item.model)}</strong>
      </div>`).join("")}
    </div>
    <ol class="ww-ranking" aria-label="Top five models by tokens including cache">
      ${data.top.map((item, index) => `<li><i>${index + 1}</i><span>${escapeHtml(item.model)}${
        item.provider === "all" ? "" : `<small>${escapeHtml(providerLabels[item.provider])}</small>`
      }</span><strong title="${formatCount(item.total_with_cached_tokens)} tokens">${compactNumber(item.total_with_cached_tokens)}</strong></li>`).join("")}
    </ol>`;
}

const bookArt = `<svg class="ww-books-art" viewBox="0 0 160 78" aria-hidden="true">
  <path d="M12 16Q45 7 80 31Q115 7 148 16V62Q114 56 80 72Q48 56 12 62ZM80 31V72M22 26Q49 20 69 34M22 39Q49 34 69 45M22 51Q49 46 69 56M91 34Q114 20 138 26M91 45Q114 34 138 39M91 56Q114 46 138 51" />
</svg>`;

function tokens({ tokens: data }) {
  return `${heading("07 / THE WORD COUNT", "Tokens &amp; Books")}
    ${stat("Total tokens · including cache", `<span title="${formatCount(data.total_with_cached_tokens)}">${compactNumber(data.total_with_cached_tokens)}</span>`, "ww-hero-stat")}
    <div class="ww-chips"><span>Without cache · ${compactNumber(data.total_tokens)}</span><span>Output · ${compactNumber(data.output_tokens)}</span></div>
    <div class="ww-books">${bookArt}
      <p>About <strong>${formatCount(data.estimated_output_words)} words</strong> of model output.</p>
      <div class="ww-two-up">${stat("Novels", `≈${formatDecimal(data.novels_equivalent)}`)}${stat("Copies of War &amp; Peace", `≈${formatDecimal(data.war_and_peace_equivalent)}`)}</div>
    </div>`;
}

function cache({ cache_and_thinking: data, tokens: tokenData }) {
  const hasCache = tokenData?.cached_input_tokens > 0 || data.cache_hit_ratio_pct > 0;
  return `${heading("08 / UNDER THE HOOD", data.reasoning_tokens ? "Cache Magic &amp; Deep Thinking" : "Cache Magic")}
    ${hasCache ? `<div class="ww-cache-hero">${stat("Cache hit ratio", `${formatDecimal(data.cache_hit_ratio_pct)}%`, "ww-hero-stat")}
      <div class="ww-split" aria-hidden="true"><span style="width:${Number(data.cache_hit_ratio_pct)}%"></span></div>
      ${stat("Estimated savings from prompt caching", formatMoney(data.cache_savings_usd))}
    </div>` : ""}
    ${data.reasoning_tokens ? `<div class="ww-reasoning">
      ${stat("Reasoning tokens", compactNumber(data.reasoning_tokens))}
      <p class="ww-note">${formatDecimal(data.reasoning_share_of_output_pct)}% of output${
        data.top_reasoning_model ? ` · Top thinking model: ${escapeHtml(data.top_reasoning_model.model)}` : ""
      }</p>
    </div>` : ""}`;
}

function value({ value: data }) {
  return `<div class="ww-coins" aria-hidden="true" data-export-hide data-export-collapse>${Array.from({ length: 14 }, (_, index) => `
    <i style="--coin-x:${(index * 37) % 100}%;--coin-delay:${-(index * 0.73)}s;--coin-speed:${3 + index % 4}s">$</i>
  `).join("")}</div>
    ${heading("09 / WHAT IT WOULD COST", "API Value", "Your usage in API dollars.")}
    ${stat("Estimated API value", formatMoney(data.total_cost_usd), "ww-hero-stat")}
    <div class="ww-two-up">
      ${stat("Per active day", formatMoney(data.avg_cost_per_active_day))}
      ${stat("Per session", formatMoney(data.avg_cost_per_session))}
    </div>
    ${data.most_expensive_model ? `<div class="ww-record"><span>Most expensive model</span><strong>${escapeHtml(data.most_expensive_model)}</strong><small>${
      formatMoney(data.most_expensive_model_cost_usd)
    }</small></div>` : ""}
    <p class="ww-note">${escapeHtml(data.pricing_source)}</p>`;
}

function records({ records: data }) {
  const peak = data.peak_day;
  const marathon = data.longest_session;
  const heaviest = data.heaviest_request;
  function trophy(icon, label, headline, note) {
    return `<div class="ww-record"><b aria-hidden="true">${icon}</b><span>${label}</span><strong>${headline}</strong><small>${note}</small></div>`;
  }
  return `${heading("10 / THE HIGHLIGHT REEL", "Records")}
    ${peak ? trophy("✦", "Peak day", formatStoryDate(peak.day),
    `${compactNumber(peak.total_with_cached_tokens)} tokens · ${formatCount(peak.requests)} requests · ${formatDuration(peak.active_minutes * 60)} active${peak.top_model ? ` · ${escapeHtml(peak.top_model)}` : ""}`) : ""}
    ${marathon ? trophy("◴", "Longest marathon session", formatDuration(marathon.duration_minutes * 60),
    `${formatStoryDate(marathon.day)} · ${formatCount(marathon.requests)} requests · ${escapeHtml(marathon.model)}`) : ""}
    ${heaviest ? trophy("◆", "Heaviest single request", `${compactNumber(heaviest.total_with_cached_tokens)} tokens`,
    `${formatStoryDate(heaviest.day)} · ${escapeHtml(providerLabels[heaviest.provider])} · ${escapeHtml(heaviest.model)}`) : ""}`;
}

function summary({ summary: data }) {
  return `${heading("11 / THAT’S A WRAP", "Same time next year?")}
    <canvas class="ww-poster" data-wrapped-poster role="img" aria-label="${
      escapeHtml(`${data.year} Wrapped poster. ${formatCount(data.total_requests)} requests, ${formatCount(data.active_days)} active days.`)
    }"></canvas>
    <div class="ww-summary-actions" data-export-hide data-export-collapse>
      <button class="ww-primary" type="button" data-wrapped-save>Save PNG (1080×1920)</button>
      <button type="button" data-wrapped-replay>Replay</button>
    </div>
    <p class="ww-note" role="status" data-wrapped-export-status data-export-hide data-export-collapse></p>`;
}

export function buildWrappedSlides(payload, options = {}) {
  const provider = Object.hasOwn(providerLabels, options.provider) ? options.provider : "all";
  const scope = options.scope === provider ? provider : "all";
  const slides = [{ id: "cover", palette: "indigoLime", html: cover(payload, { ...options, provider, scope }) }];
  if (!payload?.meta?.has_data) return slides;
  const add = (id, palette, render) => slides.push({ id, palette, html: render(payload) });
  add("opener", "blobs", opener);
  add("calendars", "blobs", calendars);
  add("clock", "ribbon", clock);
  if (payload.twin) add("twin", "globe", twin);
  if (payload.providers.items.filter((item) => item.requests > 0).length > 1) add("providers", "haze", arena);
  if (payload.models.top.length) add("models", "haze", models);
  if (payload.tokens.total_with_cached_tokens > 0) add("tokens", "ember", tokens);
  if (payload.tokens.cached_input_tokens > 0 || payload.cache_and_thinking.cache_hit_ratio_pct > 0 ||
      payload.cache_and_thinking.reasoning_tokens > 0) add("cache", "mint", cache);
  if (payload.value?.total_cost_usd >= 0.01) add("value", "ember", value);
  if (Object.values(payload.records).some(Boolean)) add("records", "portal", records);
  add("summary", "party", summary);
  return slides;
}
