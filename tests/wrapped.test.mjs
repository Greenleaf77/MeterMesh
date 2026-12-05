import assert from "node:assert/strict";
import test from "node:test";

import { WRAPPED_ENABLED, WRAPPED_YEAR, isWrappedAvailable, isWrappedSyncing } from "../src/wrapped/config.js";
import { openWrappedOverlay } from "../src/wrapped/overlay.js";
import { drawShareCard, downloadShareCard } from "../src/wrapped/share-card.js";
import { buildWrappedSlides, formatCount, formatMoney, formatStoryDate, navigateSlide } from "../src/wrapped/slides.js";

const summary = {
  year: 2026, provider_label: "All Providers", total_requests: 1000, total_sessions: 10,
  active_days: 4, active_hours: 1.5, total_with_cached_tokens: 1000, top_models: [],
  peak_day: "2026-01-02", longest_streak_days: 2, total_cost_usd: 1
};

const slidePayload = {
  meta: { year: 2026, has_data: true, timezone: "UTC" },
  opener: { total_requests: 1000, total_sessions: 10, active_hours: 1.5 },
  calendars: {
    months: [], active_days: 4, longest_streak: { days: 2 },
    workday_requests: 1000, weekend_requests: 0, weekend_share_pct: 0
  },
  clock: { peak_hour: 1, peak_hour_label: "01:00", chronotype: "Night Owl", hours: [], weekdays: [] },
  twin: {
    home: { city: "London", lat: 51.51, lon: -0.13 },
    twin: {
      city: "Honolulu", lat: 21.31, lon: -157.86, offset_diff_hours: -10,
      local_peak_time: "01:00", twin_time_at_peak: "14:00"
    }
  },
  providers: {
    items: [
      { provider: "codex", label: "Codex", requests: 800, share_pct: 80 },
      { provider: "claude", label: "Claude", requests: 200, share_pct: 20 }
    ],
    monthly: []
  },
  models: {
    distinct_count: 1,
    top: [{ model: '<img src=x onerror="alert(1)">', provider: "all", share_pct: 50, total_with_cached_tokens: 500 }]
  },
  tokens: { total_with_cached_tokens: 1000, total_tokens: 500, output_tokens: 400 },
  cache_and_thinking: { cache_hit_ratio_pct: 50, cache_savings_usd: 3 },
  value: { total_cost_usd: 1, most_expensive_model: "test-model" },
  records: { peak_day: { day: "2026-01-02", total_with_cached_tokens: 1000 } },
  summary
};

const withPricing = (source, cost = 1) => ({
  ...slidePayload,
  meta: { ...slidePayload.meta, pricing_source: source },
  value: { ...slidePayload.value, total_cost_usd: cost, pricing_source: source }
});

test("the seasonal default is enabled, but honors an authoritative backend disable", () => {
  assert.equal(WRAPPED_ENABLED, true);
  assert.equal(WRAPPED_YEAR, 2026);
  assert.equal(isWrappedAvailable({ wrapped_enabled: false }), false);
  assert.equal(isWrappedAvailable({ wrapped_enabled: true }), true);
  assert.equal(isWrappedAvailable({}), true);
});

test("Wrapped waits for a source sync, manual refresh, or active Unibase operation", () => {
  const idle = { sync: { state: "idle" } };
  assert.equal(isWrappedSyncing({ sync: { state: "running" } }, { operationState: "succeeded" }), true);
  assert.equal(isWrappedSyncing(idle, { manualRefreshPending: true }), true);
  for (const state of ["queued", "running"]) {
    assert.equal(isWrappedSyncing(idle, { operationState: state }), true);
    assert.equal(isWrappedSyncing({ ...idle, operation: { state } }), true);
  }
});

test("Wrapped is ready when the dashboard is idle and Unibase operations are terminal", () => {
  assert.equal(isWrappedSyncing(), false);
  assert.equal(isWrappedSyncing({ sync: { state: "idle" } }), false);
  assert.equal(isWrappedSyncing(
    { sync: { state: "idle" }, operation: { state: "succeeded" } },
    { manualRefreshPending: false, operationState: "failed" }
  ), false);
});

test("the full payload produces the ordered Wrapped story", () => {
  assert.deepEqual(buildWrappedSlides(slidePayload).map(({ id }) => id), [
    "cover", "opener", "calendars", "clock", "twin", "providers", "models", "tokens",
    "cache", "value", "records", "summary"
  ]);
});

test("ZCode is branded in Wrapped scopes, provider charts, and model rankings", () => {
  const slides = buildWrappedSlides({
    ...slidePayload,
    providers: {
      items: [...slidePayload.providers.items, { provider: "zcode", label: "ZCode", requests: 100, share_pct: 10 }],
      monthly: [{ label: "Jan", totals_by_provider: { zcode: 100 }, dominant_provider: "zcode" }]
    },
    models: { distinct_count: 1, top: [{ provider: "zcode", model: "GLM", total_with_cached_tokens: 100 }] }
  }, { provider: "zcode", scope: "zcode" });
  assert.match(slides[0].html, /data-wrapped-provider="zcode" aria-pressed="true">ZCode/);
  const arena = slides.find(({ id }) => id === "providers").html;
  assert.match(arena, /--provider-color:#8ec5ff/);
  assert.match(arena, /ZCode led/);
  assert.match(arena, /background:#8ec5ff/);
  assert.match(slides.find(({ id }) => id === "models").html, /<small>ZCode<\/small>/);
});

test("CLIProxy is branded in Wrapped scopes, provider charts, model rankings, and records", () => {
  const slides = Object.fromEntries(buildWrappedSlides({
    ...slidePayload,
    providers: {
      items: [...slidePayload.providers.items, { provider: "cliproxy", label: "CLIProxy", requests: 100, share_pct: 10 }],
      monthly: [{ label: "Jan", totals_by_provider: { cliproxy: 100 }, dominant_provider: "cliproxy" }]
    },
    models: { distinct_count: 1, top: [{ provider: "cliproxy", model: "example/model", total_with_cached_tokens: 100 }] },
    records: {
      heaviest_request: { day: "2026-01-02", provider: "cliproxy", model: "example/model", total_with_cached_tokens: 100 }
    }
  }, { provider: "cliproxy", scope: "cliproxy" }).map(({ id, html }) => [id, html]));

  assert.match(slides.cover, /data-wrapped-provider="cliproxy" aria-pressed="true">CLIProxy/);
  assert.match(slides.providers, /--provider-color:#ff9eb5">\s*<span>CLIProxy<\/span>/);
  assert.match(slides.providers, /CLIProxy led/);
  assert.match(slides.providers, /background:#ff9eb5/);
  assert.match(slides.models, /<small>CLIProxy<\/small>/);
  assert.match(slides.records, /CLIProxy · example\/model/);
});

test("skips provider competition, unavailable value and absent cache/reasoning", () => {
  const slides = buildWrappedSlides({
    ...slidePayload,
    providers: { ...slidePayload.providers, items: [slidePayload.providers.items[0]] },
    value: { total_cost_usd: 0.009 },
    cache_and_thinking: { cache_hit_ratio_pct: 0, cache_savings_usd: 0, reasoning_tokens: 0 }
  });
  assert.equal(slides.some(({ id }) => ["providers", "value", "cache"].includes(id)), false);
  assert.ok(slides.some(({ id }) => id === "summary"));
});

test("an empty year still has a cover and can switch scope", () => {
  const slides = buildWrappedSlides({
    meta: { year: 2026, has_data: false, pricing_source: "bundled fallback" }
  }, { provider: "codex", scope: "codex" });
  assert.deepEqual(slides.map(({ id }) => id), ["cover"]);
  assert.match(slides[0].html, /No usage in 2026/);
  assert.match(slides[0].html, /data-wrapped-provider="all"/);
  assert.doesNotMatch(slides[0].html, /Start Wrapped/);
  assert.doesNotMatch(slides[0].html, /ww-pricing-notice|Retry live pricing|Continue with fallback/);
});

test("the Cover offers a pricing retry only for bundled fallback, even without an API Value slide", () => {
  const fallback = withPricing("bundled fallback", 0);
  delete fallback.value;
  const [cover] = buildWrappedSlides(fallback);
  assert.match(cover.html, /Live pricing isn't loaded yet/);
  assert.match(cover.html, /data-action="retry-pricing"[^>]*>Retry live pricing/);
  assert.match(cover.html, /data-action="start"[^>]*>Continue with fallback/);
  assert.doesNotMatch(cover.html, /Start Wrapped/);
  for (const source of ["LiteLLM live", "LiteLLM cached"]) {
    const [normal] = buildWrappedSlides(withPricing(source));
    assert.match(normal.html, /Start Wrapped/);
    assert.doesNotMatch(normal.html, /ww-pricing-notice|Retry live pricing|Continue with fallback|Live pricing loaded/);
  }
});

test("model names are escaped in all markup", () => {
  const modelSlide = buildWrappedSlides(slidePayload).find(({ id }) => id === "models");
  assert.doesNotMatch(modelSlide.html, /<img src=x/);
  assert.match(modelSlide.html, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;/);
});

test("counts, prices and calendar dates use English formatting", () => {
  assert.equal(formatCount(1234567), "1,234,567");
  assert.equal(formatMoney(2.5), "$2.50");
  assert.equal(formatStoryDate("2026-01-02"), "Jan 2");
  assert.equal(formatStoryDate(null), "—");
});

test("navigation clamps at either end and handles an empty story", () => {
  assert.equal(navigateSlide(0, -1, 12), 0);
  assert.equal(navigateSlide(11, 1, 12), 11);
  assert.equal(navigateSlide(5, -1, 12), 4);
  assert.equal(navigateSlide(0, 1, 0), 0);
});

test("the Twin slide pairs a fallback reference city with its own clock", () => {
  const eucla = {
    ...slidePayload,
    twin: {
      home: { city: "Tokyo", approximate: true, time_at_peak: "14:15" },
      twin: { city: "Tokyo", offset_diff_hours: 0.25, local_peak_time: "14:00", twin_time_at_peak: "14:15" }
    }
  };
  const slide = buildWrappedSlides(eucla).find(({ id }) => id === "twin");
  assert.match(slide.html, /Reference city · 14:15/);
  assert.match(slide.html, /\+0\.25h from your zone/);
});

function canvasContext() {
  const noop = () => {};
  return {
    textAlign: "left", measurements: 0, textRuns: [],
    fillRect: noop, clearRect: noop, beginPath: noop, ellipse: noop, arc: noop,
    stroke: noop, fill: noop, lineTo: noop, moveTo: noop,
    createRadialGradient: () => ({ addColorStop: noop }),
    measureText(text) {
      this.measurements += 1;
      return { width: Array.from(text).length * Number(this.font.match(/(\d+)px/)[1]) * 0.62 };
    },
    fillText(text, x, y) {
      this.textRuns.push({ text, x, y, align: this.textAlign, width: this.measureText(text).width });
    }
  };
}

function mockBrowser(t, { reduced = true } = {}) {
  const frames = new Map();
  const closeEvents = [];
  const requests = [];
  const downloads = [];
  const media = new EventTarget();
  media.matches = reduced;
  const document = { activeElement: null };
  let lastFrame = 0;

  class Element extends EventTarget {
    constructor(tag, attrs = {}) {
      super();
      this.tag = tag;
      this.attrs = attrs;
      this.dataset = Object.fromEntries(Object.entries(attrs).filter(([name]) => name.startsWith("data-"))
        .map(([name, value]) => [name.slice(5).replace(/-([a-z])/g, (_, char) => char.toUpperCase()), value]));
      this.children = [];
      this.style = {};
      this.disabled = Object.hasOwn(attrs, "disabled");
      this.clientWidth = 400;
      this.clientHeight = 600;
    }
    append(child) { child.parent = this; this.children.push(child); }
    remove() {
      if (this.parent) this.parent.children = this.parent.children.filter((child) => child !== this);
      this.parent = null;
    }
    replaceWith(child) { this.parent.append(child); this.remove(); }
    get isConnected() { return this === document.documentElement || Boolean(this.parent?.isConnected); }
    contains(node) { return this === node || this.children.some((child) => child.contains(node)); }
    setAttribute(name, value) { this.attrs[name] = value; }
    focus() { if (this.isConnected && !this.disabled) document.activeElement = this; }
    matches(selector) {
      if (selector.startsWith(".")) return (this.attrs.class || "").split(" ").includes(selector.slice(1));
      if (selector.startsWith("#")) return this.attrs.id === selector.slice(1);
      const attr = selector.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
      return attr ? Object.hasOwn(this.attrs, attr[1]) && (attr[2] === undefined || this.attrs[attr[1]] === attr[2])
        : this.tag === selector;
    }
    closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector); }
    querySelectorAll(selector) {
      return this.children.flatMap((child) => [
        ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)
      ]);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
    get innerHTML() { return this.html; }
    set innerHTML(html) {
      this.html = html;
      for (const child of [...this.children]) child.remove();
      // Only parse the element/attribute subset used by the Wrapped templates.
      const stack = [this];
      for (const [, closing, tag, attributes] of html.matchAll(/<(\/?)([\w-]+)([^>]*)>/g)) {
        if (closing) {
          stack.pop();
        } else {
          const attrs = Object.fromEntries(Array.from(attributes.matchAll(/([\w-]+)(?:="([^"]*)")?/g),
            ([, name, value = ""]) => [name, value]));
          const child = new Element(tag, attrs);
          stack.at(-1).append(child);
          stack.push(child);
        }
      }
    }
    getContext(kind) { return kind === "2d" ? (this.context ??= canvasContext()) : null; }
    showModal() { this.open = true; this.querySelector("[autofocus]").focus(); }
    close() {
      if (!this.open) return;
      this.open = false;
      closeEvents.push(() => this.dispatchEvent(new Event("close")));
    }
    click() {
      if (this.tag === "a") {
        assert.ok(this.isConnected);
        downloads.push({ href: this.href, filename: this.download });
      } else {
        dispatch(this.closest("dialog"), "click", this);
      }
    }
  }

  function dispatch(target, type, source, key) {
    const event = Object.assign(new Event(type, { cancelable: true }), { key });
    Object.defineProperty(event, "target", { value: source });
    target.dispatchEvent(event);
    return event;
  }

  function flushClose() {
    for (const callback of closeEvents.splice(0)) callback();
  }

  document.documentElement = new Element("html");
  document.body = new Element("body");
  document.documentElement.append(document.body);
  document.querySelector = (selector) => document.documentElement.querySelector(selector);
  document.createElement = (tag) => new Element(tag);
  const trigger = new Element("button", { id: "wrapped-trigger" });
  document.body.append(trigger);
  trigger.focus();

  const timers = [];
  const originalGlobals = {};
  for (const [name, value] of Object.entries({
    document, window: { matchMedia: () => media, setTimeout: (callback) => timers.push(callback) },
    ResizeObserver: class { observe() {} disconnect() {} },
    requestAnimationFrame(callback) { frames.set(++lastFrame, callback); return lastFrame; },
    cancelAnimationFrame(id) { frames.delete(id); }
  })) {
    originalGlobals[name] = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, writable: true, value });
  }
  t.mock.method(globalThis, "fetch", (url, options) => new Promise((resolve, reject) => {
    // Settle explicitly even after abort to cover responses already being delivered.
    requests.push({
      url, ...options, reject,
      respond: (payload, status = 200) => resolve({ status, ok: status >= 200 && status < 300, json: async () => payload })
    });
  }));
  t.after(() => {
    document.querySelector("dialog")?.close();
    flushClose();
    for (const [name, descriptor] of Object.entries(originalGlobals)) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor);
      else delete globalThis[name];
    }
  });

  return {
    document, trigger, requests, downloads, timers, frames, media, flushClose,
    press(dialog, key) {
      const focused = document.activeElement;
      const down = dispatch(dialog, "keydown", focused, key);
      if (!down.defaultPrevented) {
        if (key === "Escape" && dispatch(dialog, "cancel", dialog).defaultPrevented === false) dialog.close();
        if (key === " " && focused.tag === "button" && !focused.disabled && document.activeElement === focused) {
          focused.click();
        }
      }
      return down;
    },
    setReduced(matches) {
      media.matches = matches;
      media.dispatchEvent(Object.assign(new Event("change"), { matches }));
    }
  };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

test("a late response from the previous provider cannot replace the selected provider's slides", async (t) => {
  const { document, requests } = mockBrowser(t);
  openWrappedOverlay({ provider: "zcode" });
  const dialog = document.querySelector("dialog");
  const content = dialog.querySelector(".ww-content");
  let resolveOldPayload;
  requests[0].respond(new Promise((resolve) => { resolveOldPayload = resolve; }));
  await settle();
  content.querySelector('[data-wrapped-provider="zcode"]').click();
  assert.ok(requests[0].signal.aborted);
  assert.match(requests[1].url, /provider=zcode/);
  requests[1].respond(slidePayload);
  await settle();
  assert.match(content.innerHTML, /Start Wrapped/);
  const selectedContent = content.innerHTML;
  resolveOldPayload({ meta: { year: 2026, has_data: false } });
  await settle();
  assert.equal(content.innerHTML, selectedContent);
  assert.equal(document.activeElement.dataset.wrappedProvider, "zcode");
});

test("a response resolving after close cannot change the dialog even before native close cleanup", async (t) => {
  const { document, requests, flushClose } = mockBrowser(t);
  openWrappedOverlay();
  const dialog = document.querySelector("dialog");
  const content = dialog.querySelector(".ww-content");
  let resolvePayload;
  requests[0].respond(new Promise((resolve) => { resolvePayload = resolve; }));
  await settle();
  dialog.querySelector("[data-wrapped-close]").click();
  assert.equal(dialog.open, false);
  const closingContent = content.innerHTML;
  resolvePayload(slidePayload);
  await settle();
  assert.equal(content.innerHTML, closingContent);
  assert.equal(dialog.open, false);
  flushClose();
  assert.equal(document.querySelector("dialog"), null);
  assert.ok(requests[0].signal.aborted);
});

test("Space on Next leaves native button activation in charge and advances once", async (t) => {
  const { document, requests, press } = mockBrowser(t);
  openWrappedOverlay();
  requests[0].respond(slidePayload);
  await settle();
  const dialog = document.querySelector("dialog");
  dialog.querySelector(".ww-navigation").querySelector("[data-wrapped-next]").focus();
  assert.equal(press(dialog, " ").defaultPrevented, false);
  assert.equal(dialog.querySelector(".ww-position").textContent, "02 / 12");
});

test("Space on Retry refreshes pricing for the current scope and rebuilds the story", async (t) => {
  const { document, requests, press } = mockBrowser(t);
  const onPricingRefreshed = t.mock.fn();
  openWrappedOverlay({ provider: "codex", timezone: "Europe/London", onPricingRefreshed });
  requests[0].respond(withPricing("bundled fallback", 0));
  await settle();
  const dialog = document.querySelector("dialog");
  const content = dialog.querySelector(".ww-content");
  content.querySelector('[data-wrapped-provider="codex"]').click();
  requests[1].respond(withPricing("bundled fallback", 0));
  await settle();

  const retry = content.querySelector('[data-action="retry-pricing"]');
  assert.ok(retry);
  retry.focus();
  assert.equal(press(dialog, " ").defaultPrevented, false);
  const post = requests[2];
  assert.equal(post.url, "/api/pricing/refresh");
  assert.equal(post.method, "POST");
  assert.deepEqual(post.headers, { "Content-Type": "application/json" });
  assert.equal(post.body, "{}");
  assert.equal(post.cache, "no-store");
  assert.equal(content.querySelector('[data-action="retry-pricing"]').disabled, true);
  assert.equal(content.querySelector('[data-action="retry-pricing"]').attrs["aria-busy"], "true");
  assert.match(content.innerHTML, /Fetching live pricing…/);
  assert.equal(dialog.querySelector(".ww-position").textContent, "01 / 11");
  assert.equal(document.activeElement, content.querySelector('[data-action="start"]'));

  post.respond({ source: "LiteLLM live", error: null, live: true });
  await settle();
  assert.equal(requests[3].url, requests[1].url);
  assert.equal(requests[3].cache, "no-store");
  assert.equal(requests[3].signal, post.signal);
  assert.equal(onPricingRefreshed.mock.callCount(), 0);
  requests[3].respond(withPricing("LiteLLM live", 12.34));
  await settle();
  assert.match(content.innerHTML, /Start Wrapped/);
  assert.match(content.innerHTML, /Live pricing loaded/);
  assert.doesNotMatch(content.innerHTML, /ww-pricing-notice/);
  assert.equal(onPricingRefreshed.mock.callCount(), 1);
  assert.equal(document.activeElement, content.querySelector("[data-wrapped-next]"));

  dialog.querySelector('[data-wrapped-slide="9"]').click();
  assert.match(content.innerHTML, /Estimated API value/);
  assert.match(content.innerHTML, /\$12\.34/);
  dialog.querySelector('[data-wrapped-slide="0"]').click();
  content.querySelector('[data-wrapped-provider="all"]').click();
  assert.equal(requests[4].url, requests[0].url);
});

test("a recovered LiteLLM catalog removes the fallback notice without claiming live pricing", async (t) => {
  const { document, requests } = mockBrowser(t);
  const onPricingRefreshed = t.mock.fn();
  openWrappedOverlay({ onPricingRefreshed });
  requests[0].respond(withPricing("bundled fallback"));
  await settle();
  const content = document.querySelector(".ww-content");
  const retry = content.querySelector('[data-action="retry-pricing"]');
  assert.ok(retry);
  retry.click();
  requests[1].respond({ source: "LiteLLM cached", error: "TimeoutError", live: false });
  await settle();
  requests[2].respond(withPricing("LiteLLM cached"));
  await settle();
  assert.match(content.innerHTML, /Start Wrapped/);
  assert.doesNotMatch(content.innerHTML, /ww-pricing-notice|Live pricing loaded|Could not reach LiteLLM/);
  assert.equal(onPricingRefreshed.mock.callCount(), 1);
});

for (const [kind, fail, message] of [
  ["fallback", (request) => request.respond({ source: "bundled fallback", error: "TimeoutError" }),
    /Could not reach LiteLLM \(TimeoutError\)\. Try again or continue with fallback\./],
  ["unsafe error text", (request) => request.respond({ source: "bundled fallback", error: "<img src=x>private info" }),
    /Could not reach LiteLLM\. Try again or continue with fallback\./],
  ["HTTP error", (request) => request.respond({ error: "private info" }, 503),
    /Could not reach LiteLLM\. Try again or continue with fallback\./],
  ["network error", (request) => request.reject(new Error("private info")),
    /Could not reach LiteLLM\. Try again or continue with fallback\./]
]) {
  test(`a pricing retry with ${kind} leaves the fallback story available`, async (t) => {
    const { document, requests } = mockBrowser(t);
    const onPricingRefreshed = t.mock.fn();
    openWrappedOverlay({ onPricingRefreshed });
    requests[0].respond(withPricing("bundled fallback"));
    await settle();
    const dialog = document.querySelector("dialog");
    const content = dialog.querySelector(".ww-content");
    const retry = content.querySelector('[data-action="retry-pricing"]');
    assert.ok(retry);
    retry.focus();
    retry.click();
    fail(requests[1]);
    await settle();
    assert.match(content.innerHTML, /Live pricing isn't loaded yet/);
    assert.match(content.innerHTML, message);
    assert.doesNotMatch(content.innerHTML, /<img src=x>|private info/);
    assert.equal(onPricingRefreshed.mock.callCount(), 0);
    const restored = content.querySelector('[data-action="retry-pricing"]');
    assert.equal(restored.disabled, false);
    assert.equal(document.activeElement, restored);
    content.querySelector('[data-action="start"]').click();
    assert.match(content.innerHTML, /Look what you made/);
  });
}

test("switching provider scope clears the previous Cover's pricing retry error", async (t) => {
  const { document, requests } = mockBrowser(t);
  openWrappedOverlay({ provider: "codex" });
  requests[0].respond(withPricing("bundled fallback"));
  await settle();
  const content = document.querySelector(".ww-content");

  content.querySelector('[data-action="retry-pricing"]').click();
  requests[1].respond({ source: "LiteLLM live", live: true });
  await settle();
  requests[2].respond({}, 503);
  await settle();
  assert.match(content.innerHTML, /Could not reload your Wrapped/);

  content.querySelector('[data-wrapped-provider="codex"]').click();
  assert.equal(new URLSearchParams(requests[3].url.split("?")[1]).get("provider"), "codex");
  requests[3].respond(withPricing("bundled fallback"));
  await settle();
  assert.match(content.innerHTML, /Live pricing isn't loaded yet/);
  assert.doesNotMatch(content.innerHTML, /Could not reload your Wrapped/);
});

for (const cancel of ["close", "switch scope", "continue", "navigate"]) {
  test(`${cancel} aborts a pricing retry and ignores its late result`, async (t) => {
    const { document, requests, flushClose } = mockBrowser(t);
    const onPricingRefreshed = t.mock.fn();
    openWrappedOverlay({ provider: "codex", onPricingRefreshed });
    requests[0].respond(withPricing("bundled fallback"));
    await settle();
    const dialog = document.querySelector("dialog");
    const content = dialog.querySelector(".ww-content");
    const retry = content.querySelector('[data-action="retry-pricing"]');
    assert.ok(retry);
    retry.click();
    const post = requests[1];

    if (cancel === "close") {
      dialog.querySelector("[data-wrapped-close]").click();
    } else if (cancel === "switch scope") {
      content.querySelector('[data-wrapped-provider="codex"]').click();
      requests[2].respond(withPricing("LiteLLM cached"));
      await settle();
    } else if (cancel === "navigate") {
      dialog.querySelector('[data-wrapped-slide="1"]').click();
    } else {
      const proceed = content.querySelector('[data-action="start"]');
      assert.equal(proceed.disabled, false);
      proceed.click();
    }
    const previousContent = content.innerHTML;
    post.respond({ source: "LiteLLM live", live: true });
    await settle();
    assert.equal(content.innerHTML, previousContent);
    assert.equal(onPricingRefreshed.mock.callCount(), 0);
    assert.equal(requests.length, cancel === "switch scope" ? 3 : 2);
    flushClose();
    assert.equal(post.signal.aborted, true);
  });
}

test("navigation also cancels the follow-up Wrapped GET after a successful pricing POST", async (t) => {
  const { document, requests } = mockBrowser(t);
  const onPricingRefreshed = t.mock.fn();
  openWrappedOverlay({ onPricingRefreshed });
  requests[0].respond(withPricing("bundled fallback"));
  await settle();
  const dialog = document.querySelector("dialog");
  const content = dialog.querySelector(".ww-content");
  const retry = content.querySelector('[data-action="retry-pricing"]');
  assert.ok(retry);
  retry.click();
  requests[1].respond({ source: "LiteLLM live", live: true });
  await settle();
  content.querySelector('[data-action="start"]').click();
  assert.equal(requests[2].signal.aborted, true);
  requests[2].respond(withPricing("LiteLLM live"));
  await settle();
  assert.match(content.innerHTML, /Look what you made/);
  assert.equal(onPricingRefreshed.mock.callCount(), 0);
});

test("Escape restores scroll and focuses the new header trigger after a dashboard rerender", (t) => {
  const { document, trigger, press, flushClose } = mockBrowser(t);
  document.body.style.overflow = "auto";
  document.documentElement.style.overflow = "scroll";
  openWrappedOverlay();
  const dialog = document.querySelector("dialog");
  trigger.remove();
  const replacement = document.createElement("button");
  replacement.setAttribute("id", "wrapped-trigger");
  document.body.append(replacement);
  press(dialog, "Escape");
  flushClose();
  assert.equal(document.querySelector("dialog"), null);
  assert.equal(document.activeElement, replacement);
  assert.equal(document.body.style.overflow, "auto");
  assert.equal(document.documentElement.style.overflow, "scroll");
});

for (const replaced of [false, true]) {
  test(`closing Wrapped focuses Settings when the ${replaced ? "replacement trigger" : "opener"} is disabled`, (t) => {
    const { document, trigger, flushClose } = mockBrowser(t);
    const settings = document.createElement("button");
    settings.setAttribute("id", "settings-trigger");
    document.body.append(settings);

    openWrappedOverlay();
    if (replaced) {
      const replacement = document.createElement("button");
      replacement.setAttribute("id", "wrapped-trigger");
      replacement.disabled = true;
      trigger.replaceWith(replacement);
    } else {
      trigger.disabled = true;
    }
    document.querySelector("dialog").close();
    flushClose();

    assert.equal(document.activeElement, settings);
  });
}

test("changing reduced motion stops and restarts live background and globe frames without moving focus", async (t) => {
  const { document, requests, frames, media, setReduced, flushClose } = mockBrowser(t, { reduced: false });
  const removeListener = t.mock.method(media, "removeEventListener");
  openWrappedOverlay();
  requests[0].respond(slidePayload);
  await settle();
  const dialog = document.querySelector("dialog");
  dialog.querySelector('[data-wrapped-slide="1"]').click();
  const count = dialog.querySelector("[data-wrapped-count]");
  assert.equal(count.textContent, "0");
  setReduced(true);
  assert.equal(frames.size, 0);
  assert.equal(count.textContent, "1,000");
  setReduced(false);
  dialog.querySelector('[data-wrapped-slide="4"]').click();
  const globe = dialog.querySelector("[data-wrapped-globe]");
  const heading = document.activeElement;
  assert.ok(globe);
  assert.equal(frames.size, 2);
  setReduced(true);
  assert.equal(frames.size, 0);
  assert.equal(dialog.querySelector("[data-wrapped-globe]"), globe);
  assert.equal(document.activeElement, heading);
  setReduced(false);
  assert.equal(frames.size, 2);
  dialog.close();
  flushClose();
  assert.equal(frames.size, 0);
  assert.ok(removeListener.mock.calls.some(({ arguments: [type] }) => type === "change"));
  setReduced(true);
  assert.equal(frames.size, 0);
});

test("the share card fits a long model name beside a large right-aligned token count", () => {
  const ctx = canvasContext();
  const name = "🧪".repeat(2048);
  const count = 9_000_000_000_000_000_000;
  assert.ok(drawShareCard({ getContext: () => ctx }, {
    ...summary, top_models: [{ model: name, total_with_cached_tokens: count }]
  }));
  const row = ctx.textRuns.filter(({ y }) => y === 1081);
  const model = row.find(({ text }) => text.startsWith("🧪"));
  const tokens = row.find(({ align }) => align === "right");
  assert.match(model?.text ?? "", /^🧪+…$/u);
  assert.ok(tokens);
  assert.ok(model.x + model.width + 24 <= tokens.x - tokens.width);
  assert.ok(ctx.measurements < 100, `took ${ctx.measurements} text measurements`);
});

test("the Wrapped share card displays the CLIProxy scope label", () => {
  const ctx = canvasContext();
  assert.ok(drawShareCard({ getContext: () => ctx }, { ...summary, provider_label: "CLIProxy" }));
  assert.ok(ctx.textRuns.some(({ text }) => text === "CLIProxy"));
});

test("PNG export draws at 1080×1920 and removes the link and object URL", async (t) => {
  const { document, downloads, timers } = mockBrowser(t);
  const canvas = document.createElement("canvas");
  const blob = new Blob(["poster"], { type: "image/png" });
  canvas.toBlob = (callback, type) => {
    assert.equal(type, "image/png");
    callback(blob);
  };
  const createUrl = t.mock.method(URL, "createObjectURL", () => "blob:wrapped");
  const revokeUrl = t.mock.method(URL, "revokeObjectURL", () => {});
  assert.ok(drawShareCard(canvas, summary));
  assert.deepEqual([canvas.width, canvas.height], [1080, 1920]);
  assert.equal(await downloadShareCard(canvas, summary.year, new AbortController().signal), true);
  assert.deepEqual(createUrl.mock.calls[0].arguments, [blob]);
  assert.deepEqual(downloads, [{ href: "blob:wrapped", filename: "metermesh-wrapped-2026.png" }]);
  assert.equal(document.querySelector("a"), null);
  assert.equal(timers.length, 1);
  timers[0]();
  assert.deepEqual(revokeUrl.mock.calls.map((call) => call.arguments), [["blob:wrapped"]]);
});
