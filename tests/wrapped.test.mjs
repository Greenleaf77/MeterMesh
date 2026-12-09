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
    fillRect: noop, clearRect: noop, beginPath: noop, ellipse: noop, arc: noop, drawImage: noop,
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
  const encodes = [];
  const renderedImages = [];
  const media = new EventTarget();
  media.matches = reduced;
  const document = { activeElement: null, styleSheets: [] };
  let lastFrame = 0;

  class Element extends EventTarget {
    constructor(tag, attrs = {}) {
      super();
      this.tag = tag;
      this.attrs = attrs;
      this.dataset = Object.fromEntries(Object.entries(attrs).filter(([name]) => name.startsWith("data-"))
        .map(([name, value]) => [name.slice(5).replace(/-([a-z])/g, (_, char) => char.toUpperCase()), value]));
      this.children = [];
      this.style = {
        setProperty(name, value) { this[name] = value; }
      };
      this._disabled = Object.hasOwn(attrs, "disabled");
      this.clientWidth = 400;
      this.clientHeight = 600;
    }
    get disabled() { return this._disabled; }
    set disabled(value) {
      this._disabled = Boolean(value);
      if (this._disabled && document.activeElement === this) document.activeElement = document.body;
    }
    append(child) { child.parent = this; this.children.push(child); }
    remove() {
      if (this.parent) this.parent.children = this.parent.children.filter((child) => child !== this);
      this.parent = null;
    }
    replaceWith(child) { this.parent.append(child); this.remove(); }
    get isConnected() { return this === document.documentElement || Boolean(this.parent?.isConnected); }
    get ownerDocument() { return document; }
    get parentElement() { return this.parent; }
    get localName() { return this.tag; }
    contains(node) { return this === node || this.children.some((child) => child.contains(node)); }
    getAttribute(name) { return Object.hasOwn(this.attrs, name) ? this.attrs[name] : null; }
    setAttribute(name, value) { this.attrs[name] = String(value); }
    removeAttribute(name) { delete this.attrs[name]; }
    hasAttribute(name) { return Object.hasOwn(this.attrs, name); }
    getBoundingClientRect() { return { width: this.clientWidth, height: this.clientHeight }; }
    cloneNode(deep) {
      const copy = new Element(this.tag, { ...this.attrs });
      Object.assign(copy.style, this.style);
      copy.className = this.className;
      if (deep) for (const child of this.children) copy.append(child.cloneNode(true));
      return copy;
    }
    focus() { if (this.isConnected && !this.disabled) document.activeElement = this; }
    matches(selector) {
      if (selector === "*") return true;
      if (selector.startsWith(".")) return (this.className || "").split(" ").includes(selector.slice(1));
      if (selector.startsWith("#")) return this.attrs.id === selector.slice(1);
      const attr = selector.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
      return attr ? Object.hasOwn(this.attrs, attr[1]) && (attr[2] === undefined || this.attrs[attr[1]] === attr[2])
        : this.tag === selector;
    }
    get className() { return this.attrs.class || ""; }
    set className(value) { this.attrs.class = value; }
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
    toDataURL() { return "data:image/png;base64,iVBORw0KGgo="; }
    toBlob(callback) {
      encodes.push({ canvas: this, finish: (blob = new Blob(["png"], { type: "image/png" })) => callback(blob) });
    }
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
  document.defaultView = { matchMedia: () => media };
  const trigger = new Element("button", { id: "wrapped-trigger" });
  document.body.append(trigger);
  trigger.focus();

  const timers = [];
  const originalGlobals = {};
  for (const [name, value] of Object.entries({
    document, window: { matchMedia: () => media, setTimeout: (callback) => timers.push(callback) },
    Image: class {
      set src(value) {
        renderedImages.push(decodeURIComponent(value.split(",").slice(1).join(",")));
        queueMicrotask(() => this.onload?.());
      }
    },
    XMLSerializer: class {
      serializeToString(node) {
        return `<${node.tag} class="${node.className}">${node.children.map((child) => this.serializeToString(child)).join("")}</${node.tag}>`;
      }
    },
    getComputedStyle: () => ({ fontSize: "16px", lineHeight: "20px", overflowX: "visible", getPropertyValue: () => "" }),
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
    document, trigger, requests, downloads, encodes, renderedImages, timers, frames, media, flushClose,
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

function slideExportButtons(dialog) {
  return ["png", "zip", "pdf"].map((format) => dialog.querySelector(`[data-wrapped-export-${format}]`));
}

test("Wrapped slide exports require ready usage and stay disabled while pricing is pending", async (t) => {
  const { document, requests } = mockBrowser(t);
  openWrappedOverlay({ provider: "codex" });
  const dialog = document.querySelector("dialog");
  const buttons = slideExportButtons(dialog);
  assert.ok(buttons.every((button) => button?.disabled));
  assert.ok(buttons.every((button) => button.hasAttribute("data-export-hide") && button.hasAttribute("data-export-collapse")));
  requests[0].respond({ meta: { year: 2026, has_data: false } });
  await settle();
  assert.ok(buttons.every((button) => button.disabled));
  dialog.querySelector('[data-wrapped-provider="codex"]').click();
  assert.ok(buttons.every((button) => button.disabled));
  requests[1].respond(withPricing("bundled fallback"));
  await settle();
  assert.ok(buttons.every((button) => !button.disabled));
  dialog.querySelector('[data-action="retry-pricing"]').click();
  assert.ok(buttons.every((button) => button.disabled));
  requests[2].respond({ source: "LiteLLM live", live: true });
  await settle();
  assert.ok(buttons.every((button) => button.disabled));
  requests[3].respond(withPricing("LiteLLM live"));
  await settle();
  assert.ok(buttons.every((button) => !button.disabled));
  dialog.querySelector('[data-wrapped-slide="11"]').click();
  assert.match(dialog.querySelector(".ww-content").innerHTML, /data-wrapped-save>Save PNG \(1080×1920\)/);
  assert.equal(dialog.querySelector("[data-wrapped-save]").disabled, false);
});

test("closing Wrapped during the final ZIP image encode releases the canvas and does not download", async (t) => {
  const { document, requests, encodes, renderedImages, downloads, flushClose } = mockBrowser(t);
  openWrappedOverlay();
  requests[0].respond(slidePayload);
  await settle();
  const dialog = document.querySelector("dialog");
  const content = dialog.querySelector(".ww-content");
  content.scrollTop = 123;
  dialog.querySelector("[data-wrapped-heading]").focus();
  const focused = document.activeElement;
  const [, zip] = slideExportButtons(dialog);
  zip?.click();
  const original = content.innerHTML;
  const slideCount = buildWrappedSlides(slidePayload).length;
  for (let index = 0; index < slideCount - 1; index += 1) {
    await settle();
    assert.equal(encodes.length, index + 1);
    encodes[index].finish();
  }
  await settle();
  assert.equal(encodes.length, slideCount);
  assert.equal(renderedImages.length, slideCount);
  assert.match(renderedImages[0], /ww-export-root[\s\S]*ww-slide-cover/);
  assert.match(renderedImages.at(-1), /ww-slide-summary/);
  assert.ok(encodes.slice(0, -1).every(({ canvas }) => canvas.width === 0 && canvas.height === 0));
  assert.equal(content.innerHTML, original);
  assert.equal(content.scrollTop, 123);
  assert.equal(document.activeElement, focused);
  const final = encodes.at(-1);
  dialog.close();
  final.finish(); // Even a callback before the native close event must be ignored.
  await settle();
  assert.equal(downloads.length, 0);
  assert.equal(dialog.open, false);
  assert.equal(content.innerHTML, original);
  flushClose();
  assert.equal(final.canvas.width, 0);
  assert.equal(final.canvas.height, 0);
  assert.equal(document.querySelector("dialog"), null);
  assert.equal(document.querySelector(".ww-export-host"), null);
});

test("Wrapped aborts a ZIP on scope change and only downloads slides from a subsequent job", async (t) => {
  const { document, requests, encodes, downloads } = mockBrowser(t);
  openWrappedOverlay({ provider: "codex" });
  requests[0].respond(slidePayload);
  await settle();
  const dialog = document.querySelector("dialog");
  const [png, zip] = slideExportButtons(dialog);
  zip?.click();
  await settle();
  const first = encodes[0];
  assert.ok(first);
  dialog.querySelector('[data-wrapped-provider="codex"]').click();
  assert.equal(png.disabled, true);
  assert.equal(first.canvas.width, 0);
  first.finish();
  requests[1].respond({ ...slidePayload, summary: { ...summary, provider_label: "Codex" } });
  await settle();
  assert.equal(downloads.length, 0);
  assert.equal(encodes.length, 1);
  assert.equal(png.disabled, false);
  png.click();
  await settle();
  encodes[1].finish();
  await settle();
  assert.equal(downloads.length, 1);
  assert.equal(downloads[0].filename, "metermesh-wrapped-2026-codex-cover.png");
});

test("Wrapped reports a failed slide encode and does not download a partial ZIP", async (t) => {
  const { document, requests, encodes, downloads } = mockBrowser(t);
  openWrappedOverlay();
  requests[0].respond(slidePayload);
  await settle();
  const dialog = document.querySelector("dialog");
  const [, zip] = slideExportButtons(dialog);
  zip.click();
  await settle();
  encodes[0].finish();
  await settle();
  encodes[1].finish(null);
  await settle();
  assert.equal(downloads.length, 0);
  assert.equal(encodes.length, 2);
  assert.ok(encodes.every(({ canvas }) => canvas.width === 0 && canvas.height === 0));
  assert.equal(zip.disabled, false);
  assert.match(dialog.querySelector(".ww-slide-export-status").textContent, /Could not save ZIP/);
});

test("Wrapped export keeps keyboard focus on the activated export button using aria-disabled while busy", async (t) => {
  const { document, requests, encodes, downloads } = mockBrowser(t);
  openWrappedOverlay();
  requests[0].respond(slidePayload);
  await settle();
  const dialog = document.querySelector("dialog");
  const [png, zip, pdf] = slideExportButtons(dialog);
  zip.focus();
  assert.equal(document.activeElement, zip);
  zip.click();
  await settle();
  // Active trigger stays focusable (not natively disabled) with aria-disabled/aria-busy.
  assert.equal(document.activeElement, zip);
  assert.equal(zip.disabled, false);
  assert.equal(zip.getAttribute("aria-disabled"), "true");
  assert.equal(zip.getAttribute("aria-busy"), "true");
  assert.equal(png.disabled, false);
  assert.equal(png.getAttribute("aria-disabled"), "true");
  assert.equal(pdf.getAttribute("aria-disabled"), "true");
  // Repeat activation while busy is ignored.
  zip.click();
  png.click();
  const slideCount = buildWrappedSlides(slidePayload).length;
  for (let i = 0; i < slideCount; i += 1) {
    await settle();
    encodes[i].finish();
  }
  await settle();
  assert.equal(encodes.length, slideCount);
  assert.equal(downloads.length, 1);
  assert.equal(document.activeElement, zip);
  assert.equal(zip.getAttribute("aria-disabled"), null);
  assert.equal(zip.getAttribute("aria-busy"), null);
});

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

test("the existing API value slot distinguishes unavailable cost from zero and legacy payloads", () => {
  for (const [coverage, expected] of [
    [{ priced_requests: 0 }, "N/A"],
    [{ cost_available: false }, "N/A"],
    [{ priced_requests: 1, cost_available: true }, formatMoney(0)],
    [{}, formatMoney(0)]
  ]) {
    const ctx = canvasContext();
    assert.ok(drawShareCard({ getContext: () => ctx }, { ...summary, total_cost_usd: 0, ...coverage }));
    assert.ok(ctx.textRuns.some(({ text, x, y }) => text === "EST. API VALUE" && x === 565 && y === 1573));
    assert.ok(ctx.textRuns.some(({ text, x, y }) => text === expected && x === 565 && y === 1642));
  }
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

test("Wrapped blocks silent host fallback on load() and retryPricing(), disables export, and requires explicit switch", async (t) => {
  const { document, requests, encodes, downloads, flushClose } = mockBrowser(t);
  openWrappedOverlay({ provider: "codex", host: "peer-1", remoteVersionsKey: '[["peer-1","v1"]]' });
  assert.match(requests[0].url, /host=peer-1/);

  // 1) Silent fallback on load(): server returns meta.host="all" when peer-1 disappeared.
  requests[0].respond({ ...slidePayload, meta: { ...slidePayload.meta, host: "all" } });
  await settle();
  const dialog = document.querySelector("dialog");
  const buttons = slideExportButtons(dialog);
  assert.ok(buttons.every((btn) => btn.disabled));
  assert.match(dialog.querySelector(".ww-content").innerHTML, /peer-1.*no longer available/i);
  const switchBtn = dialog.querySelector('[data-wrapped-switch-host="all"]');
  assert.ok(switchBtn);

  // Explicit user switch loads host=all and re-enables export.
  switchBtn.click();
  await settle();
  assert.doesNotMatch(requests[1].url, /host=peer-1/);
  requests[1].respond({
    ...slidePayload,
    meta: { ...slidePayload.meta, host: "all", hosts: [{ host_id: "local" }, { host_id: "peer-2" }] }
  });
  await settle();
  assert.ok(slideExportButtons(dialog).every((btn) => !btn.disabled));
  dialog.close();
  flushClose();
  await settle();

  // 2) Silent fallback during retryPricing(): peer-1 existed initially with fallback pricing, then disappeared.
  openWrappedOverlay({ provider: "codex", host: "peer-1", remoteVersionsKey: '[["peer-1","v1"]]' });
  const initialReq = requests.at(-1);
  initialReq.respond({
    ...slidePayload,
    meta: { ...slidePayload.meta, host: "peer-1", pricing_source: "bundled fallback" }
  });
  await settle();
  const dialog2 = document.querySelector("dialog");
  dialog2.querySelector('[data-action="retry-pricing"]').click();
  await settle();
  // First request is POST /api/pricing/refresh, next is GET /api/wrapped?host=peer-1
  requests.at(-1).respond({ source: "LiteLLM live", live: true });
  await settle();
  requests.at(-1).respond({
    ...slidePayload,
    meta: { ...slidePayload.meta, host: "all", pricing_source: "LiteLLM live" }
  });
  await settle();
  assert.ok(slideExportButtons(dialog2).every((btn) => btn.disabled));
  assert.ok(dialog2.querySelector('[data-wrapped-switch-host="all"]'));
  assert.equal(downloads.length, 0);
  assert.equal(encodes.length, 0);
});

test("Wrapped includes effective host slug in export filenames for non-all host scope", async (t) => {
  const { document, requests, encodes, downloads } = mockBrowser(t);
  openWrappedOverlay({ provider: "codex", host: "vps-1" });
  requests[0].respond({
    ...slidePayload,
    meta: {
      ...slidePayload.meta,
      host: "vps-1",
      hosts: [{ host_id: "local", display_name: "Local" }, { host_id: "vps-1", display_name: "VPS 1" }]
    }
  });
  await settle();
  const dialog = document.querySelector("dialog");
  const [png] = slideExportButtons(dialog);
  assert.equal(png.disabled, false);
  png.click();
  await settle();
  encodes[0].finish();
  await settle();
  assert.equal(downloads.length, 1);
  assert.equal(downloads[0].filename, "metermesh-wrapped-2026-vps-1-all-cover.png");
});
