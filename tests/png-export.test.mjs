import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import * as charts from "../src/chart-scale.js";
import * as colors from "../src/chart-colors.js";
import * as format from "../src/format.js";
import * as providers from "../src/provider-state.js";
import * as usage from "../src/usage-table.js";
import * as accounting from "../src/visualization-accounting.js";
import * as wrapped from "../src/wrapped/config.js";

const loadExport = () => import("../src/png-export.js");

test("export slugs strip path separators, reject traversal and reserve all emitted names", async () => {
  const { sanitizeExportName, uniqueEntryNames } = await loadExport();
  assert.equal(sanitizeExportName(" ../private\\usage "), "card");
  assert.equal(sanitizeExportName(" .. "), "card");
  assert.equal(sanitizeExportName(" /Private\\Usage & data "), "privateusage-data");
  assert.equal(sanitizeExportName(" *** ", "report"), "report");
  assert.deepEqual(uniqueEntryNames(["a", "a-2", "a"]), ["a.png", "a-2.png", "a-3.png"]);
});

test("stored ZIP headers use UTF-8 byte lengths and Python extracts every exact payload", async () => {
  const { uniqueEntryNames, zipStore } = await loadExport();
  const files = [
    { name: "café.png", bytes: Uint8Array.from([0, 255, 10]) },
    { name: "詳細.png", bytes: Uint8Array.from([127, 13]) },
    ...uniqueEntryNames(["a", "a-2", "a", "../unsafe"]).map((name, index) => ({ name, bytes: Uint8Array.of(index) }))
  ];
  const zip = Buffer.from(zipStore(files, new Date(2026, 4, 6, 12, 34, 57)));
  const end = zip.length - 22;
  assert.equal(zip.readUInt32LE(end), 0x06054b50);
  assert.equal(zip.readUInt16LE(end + 8), files.length);
  assert.equal(zip.readUInt16LE(end + 10), files.length);
  const directoryStart = zip.readUInt32LE(end + 16);
  assert.equal(zip.readUInt32LE(end + 12), end - directoryStart);
  let local = 0;
  let directory = directoryStart;
  for (const { name, bytes } of files) {
    const length = Buffer.byteLength(name);
    assert.deepEqual([
      zip.readUInt32LE(local), zip.readUInt16LE(local + 4), zip.readUInt16LE(local + 6),
      zip.readUInt16LE(local + 8), zip.readUInt16LE(local + 10), zip.readUInt16LE(local + 12),
      zip.readUInt32LE(local + 18), zip.readUInt32LE(local + 22), zip.readUInt16LE(local + 26)
    ], [0x04034b50, 20, 0x0800, 0, (12 << 11) | (34 << 5) | 28, ((2026 - 1980) << 9) | (5 << 5) | 6,
      bytes.length, bytes.length, length]);
    assert.deepEqual([
      zip.readUInt32LE(directory), zip.readUInt16LE(directory + 4), zip.readUInt16LE(directory + 6),
      zip.readUInt16LE(directory + 8), zip.readUInt16LE(directory + 10), zip.readUInt16LE(directory + 12),
      zip.readUInt16LE(directory + 14), zip.readUInt32LE(directory + 16),
      zip.readUInt32LE(directory + 20), zip.readUInt32LE(directory + 24),
      zip.readUInt16LE(directory + 28), zip.readUInt32LE(directory + 42)
    ], [0x02014b50, 20, 20, 0x0800, 0, zip.readUInt16LE(local + 10), zip.readUInt16LE(local + 12),
      zip.readUInt32LE(local + 14), bytes.length, bytes.length, length, local]);
    assert.equal(zip.toString("utf8", local + 30, local + 30 + length), name);
    assert.equal(zip.toString("utf8", directory + 46, directory + 46 + length), name);
    local += 30 + length + bytes.length;
    directory += 46 + length;
  }
  assert.equal(local, directoryStart);
  assert.equal(directory, end);
  const result = execFileSync("python3", ["-c", `
import io, json, sys, zipfile
with zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())) as archive:
    print(json.dumps([archive.testzip(), archive.namelist(), [list(archive.read(n)) for n in archive.namelist()]]))
`], { input: zip, encoding: "utf8" });
  assert.deepEqual(JSON.parse(result), [
    null, ["café.png", "詳細.png", "a.png", "a-2.png", "a-3.png", "card.png"],
    [[0, 255, 10], [127, 13], [0], [1], [2], [3]]
  ]);

  // Whole-date clamping: leap day in 2108 must clamp to valid 2107-12-31 23:59:58, not invalid 2107-02-29.
  for (const [inputDate, expectedTuple] of [
    [new Date(2108, 1, 29, 12, 0, 0), [2107, 12, 31, 23, 59, 58]],
    [new Date(1975, 5, 10, 8, 15, 30), [1980, 1, 1, 0, 0, 0]]
  ]) {
    const clampedZip = Buffer.from(zipStore([{ name: "ok.png", bytes: Uint8Array.of(1) }], inputDate));
    const dt = execFileSync("python3", ["-c", `
import io, json, sys, zipfile
with zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())) as archive:
    print(json.dumps(list(archive.infolist()[0].date_time)))
`], { input: clampedZip, encoding: "utf8" });
    assert.deepEqual(JSON.parse(dt), expectedTuple);
  }
});

test("classic ZIP limits are validated before accessing payload bytes", async () => {
  const { zipStore } = await loadExport();
  assert.throws(() => zipStore([]), /ZIP/);
  assert.throws(() => zipStore(new Array(0x10000)), /ZIP/);
  assert.throws(() => zipStore([{ name: "a", bytes: { length: 0x100000000 } }]), /ZIP/);
  assert.throws(() => zipStore([{ name: "a", bytes: { length: 0xffffffff } }]), /ZIP/);
  assert.throws(() => zipStore([{ name: "é".repeat(32768), bytes: new Uint8Array(0) }]), /ZIP/);
});

for (const compress of [false, true]) {
  test(`PDF ${compress ? "deflate" : "uncompressed"} streams, headings, page geometry and xref are byte-exact`, async () => {
    const { asciiPdfText, flattenRgbaToRgb, buildPdfDocument } = await loadExport();
    assert.equal(asciiPdfText("A · B—C×D… (é) \\"), "A - B-CxD... \\(?\\) \\\\");
    const rgba = Uint8ClampedArray.from([240, 60, 10, 255, 99, 0, 22, 0, 214, 114, 217, 128]);
    const expected = [240, 60, 10, 14, 14, 17, 114, 64, 117];
    const rgbBytes = flattenRgbaToRgb(rgba);
    assert.deepEqual([...rgbBytes], expected);
    const pdf = Buffer.from(await buildPdfDocument([
      { width: 3, height: 1, rgbBytes, title: "Wide · (3×1)" },
      { width: 1, height: 3, rgbBytes, title: "Tall — page" }
    ], "MeterMesh · Wrapped", { compress }));
    const text = pdf.toString("latin1");
    assert.match(text, /\/MediaBox \[0 0 841\.89 595\.28\]/);
    assert.match(text, /\/MediaBox \[0 0 595\.28 841\.89\]/);
    assert.ok(text.includes("(MeterMesh - Wrapped)"));
    assert.ok(text.includes("(Wide - \\(3x1\\) - 1)"));
    assert.ok(text.includes("(Tall - page - 2)"));
    assert.match(text, /239\.30 0 0 717\.89 /); // Portrait image fits after both bands and margins.
    const offset = Number(text.match(/startxref\n(\d+)\n%%EOF/)?.[1]);
    assert.equal(offset, text.indexOf("xref\n"));
    const [, count, entries] = text.slice(offset).match(/^xref\n0 (\d+)\n([\s\S]*?)trailer\n/);
    assert.equal(entries.length, Number(count) * 20);
    assert.equal(entries.slice(0, 20), "0000000000 65535 f \n");
    for (let id = 1; id < Number(count); id += 1) {
      const entry = entries.slice(id * 20, (id + 1) * 20);
      assert.match(entry, /^\d{10} 00000 n \n$/);
      const start = Number(entry.slice(0, 10));
      assert.ok(text.slice(start).startsWith(`${id} 0 obj\n`));
    }
    const streams = [...text.matchAll(/^(<<[^\n]*\/Length (\d+)[^\n]*>>)\nstream\n/gm)];
    assert.equal(streams.length, 4);
    for (const stream of streams) {
      const start = stream.index + stream[0].length;
      const end = start + Number(stream[2]);
      assert.equal(text.slice(end, end + 10), "\nendstream");
      if (!stream[1].includes("/Subtype /Image")) continue;
      assert.equal(stream[1].includes("/Filter /FlateDecode"), compress);
      const bytes = pdf.subarray(start, end);
      const rgb = compress
        ? execFileSync("python3", ["-c", "import sys,zlib; sys.stdout.buffer.write(zlib.decompress(sys.stdin.buffer.read()))"], { input: bytes })
        : bytes;
      assert.deepEqual([...rgb], expected);
    }
  });
}

test("canvas sizing caps both the longest edge and total RGBA pixel count", async () => {
  const { captureDimensions, MAX_CANVAS_DIM, MAX_CANVAS_PIXELS } = await loadExport();
  assert.deepEqual(captureDimensions(100, 50, 2), { width: 200, height: 100 });
  assert.deepEqual(captureDimensions(16384, 1024, 2), { width: MAX_CANVAS_DIM, height: 512 });
  assert.deepEqual(captureDimensions(8000, 8000, 2), { width: 4096, height: 4096 });
  const asymmetric = captureDimensions(9000, 7000, 2);
  assert.ok(asymmetric.width <= 8192 && asymmetric.height <= 8192);
  assert.ok(asymmetric.width * asymmetric.height <= MAX_CANVAS_PIXELS);
  assert.deepEqual(captureDimensions(160000, 1, 2), { width: 8192, height: 1 });
});

const mainSource = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");
const dashboardData = {
  provider: "codex", provider_label: "Codex", range: "30d", daily: [], models: [],
  totals: { total_with_cached_tokens: 0 },
  chart: { range: "30d", days: [] },
  activity: { days: [] }
};

function dashboardHarness() {
  const listeners = new EventTarget();
  const app = new EventTarget();
  const downloads = [];
  const tables = {};
  const elements = new Map([
    ["#app", app], ["#table-view-container", tables]
  ]);
    const browser = {
    document: Object.assign(listeners, {
      activeElement: null,
      documentElement: { dataset: {}, classList: { add() {}, remove() {}, toggle() {} } },
      body: { appendChild(node) { if (node.id) elements.set(`#${node.id}`, node); } },
      querySelector(selector) { return elements.get(selector) ?? null; },
      querySelectorAll(selector) { return selector === "[data-export-card]" ? cards : []; },
      createElement() { return element(""); }
    }),
    window: {
      location: { search: "", pathname: "/" },
      clearTimeout() {}, setTimeout() {},
      clearInterval() {}, setInterval() { return 1; }
    },
    history: { replaceState() {} },
    console: { info() {}, warn() {}, error() {} },
    URLSearchParams, AbortController,
    ...charts, ...colors, ...format, ...providers, ...usage, ...accounting, ...wrapped,
    sanitizeExportName: String,
    captureCardsAsZip: (descriptors, options) => new Promise((resolve) => {
      requests.push({ resolve, descriptors, ...options });
    }),
    downloadBlob: (...args) => downloads.push(args)
  };
  function element(selector, dataset = {}) {
    return {
      dataset, style: {}, classList: { remove() {} },
      setAttribute(name, value) { this[name] = value; },
      closest(query) { return query.split(", ").includes(selector) ? this : null; },
      focus() { browser.document.activeElement = this; }
    };
  }
  for (const selector of ["#export-trigger", "#export-menu", "[data-export-zip]"]) {
    elements.set(selector, element(selector));
  }
  const cards = [
    element("[data-export-card]", { exportCard: "total-tokens", exportTitle: "Total tokens" }),
    element("[data-export-card]", { exportCard: "models", exportTitle: "Models" })
  ];
  app.querySelector = browser.document.querySelector;
  app.querySelectorAll = browser.document.querySelectorAll;
  const requests = [];
  // Evaluate the dashboard entry point without starting its network requests.
  const script = mainSource.slice(mainSource.indexOf("const app ="), mainSource.lastIndexOf('if (activeRange === "custom")'));
  const context = vm.createContext(browser);
  vm.runInContext(script, context);
  function dispatch(receiver, type, target, key) {
    const event = new Event(type, { cancelable: true });
    Object.defineProperties(event, { target: { value: target }, key: { value: key } });
    receiver.dispatchEvent(event);
    return event;
  }
  return { app, cards, tables, browser, elements, context, downloads, requests, dispatch };
}

test("dashboard renders one named PNG control per card, including the active chart and details tab", () => {
  const { app, tables, context } = dashboardHarness();
  context.data = dashboardData;
  vm.runInContext("render(data)", context);
  assert.match(app.innerHTML, /id="export-trigger"[^>]*aria-expanded="false"[^>]*aria-controls="export-menu"/);
  function assertCard(html, name, title) {
    assert.ok(html.includes(`data-export-card="${name}" data-export-title="${title}"`), name);
    assert.match(html, new RegExp(`data-export-png[^>]*data-export-hide[^>]*aria-label="Save ${title} as PNG"`));
  }
  for (const [name, title] of [
    ["total-tokens", "Total tokens"], ["api-estimate", "API estimate"], ["token-usage", "Token usage"],
    ["activity", "Activity"], ["usage-profile", "Usage profile"], ["activity-heatmap", "Daily Heatmap"],
    ["daily-breakdown", "Daily Breakdown"], ["models", "Models"]
  ]) assertCard(app.innerHTML, name, title);
  assert.equal([...app.innerHTML.matchAll(/\bdata-export-png\b/g)].length, 8);
  context.data = { ...dashboardData, supports_diagnostics: true };
  vm.runInContext('activeVisualization = "tokens"; activeTableView = "requests"; updateTableView(data)', context);
  assertCard(tables.innerHTML, "tokens-over-time", "Tokens over time");
  assertCard(tables.innerHTML, "requests", "Requests");
  vm.runInContext('activeVisualization = "activity"; activeTableView = "diagnostics"; updateTableView(data)', context);
  assertCard(tables.innerHTML, "active-time", "Active time");
  assertCard(tables.innerHTML, "data-health", "Data Health");
});

test("the All overlap note appears once below the two hero export cards only when both sides have events", () => {
  const { app, context } = dashboardHarness();
  const mixed = { claude: { events: 3 }, cliproxy: { events: 2 } };
  const note = "If your client routes requests through CLIProxy, All counts both records. Select a provider to view one side.";
  for (const scenario of [
    { name: "All with both providers", provider: "all", breakdown: mixed, expected: [note] },
    { name: "All without CLIProxy events", provider: "all", breakdown: { ...mixed, cliproxy: { events: 0 } }, expected: [] },
    { name: "All with only CLIProxy events", provider: "all", breakdown: { ...mixed, claude: { events: 0 } }, expected: [] },
    { name: "All without a breakdown", provider: "all", breakdown: undefined, expected: [] },
    { name: "All with a null provider entry", provider: "all", breakdown: { cliproxy: { events: 2 }, codex: null }, expected: [] },
    { name: "Claude scope", provider: "claude", breakdown: mixed, expected: [] },
    { name: "CLIProxy scope", provider: "cliproxy", breakdown: mixed, expected: [] }
  ]) {
    context.data = { ...dashboardData, provider: scenario.provider, provider_breakdown: scenario.breakdown };
    vm.runInContext("render(data)", context);
    const notes = [...app.innerHTML.matchAll(/<p class="metric-note metric-overlap-note">([^<]+)<\/p>/g)];
    assert.deepEqual(notes.map(([, copy]) => copy), scenario.expected, scenario.name);
    if (notes.length) {
      const apiEstimate = app.innerHTML.indexOf('data-export-card="api-estimate"');
      assert.ok(apiEstimate >= 0);
      assert.ok(notes[0].index > app.innerHTML.indexOf("</article>", apiEstimate));
      assert.ok(notes[0].index < app.innerHTML.indexOf('data-export-card="token-usage"'));
    } else {
      assert.equal(app.innerHTML.includes("metric-overlap-note"), false, scenario.name);
    }
  }
});

test("the API estimate uses the effective pricing note from the backend", () => {
  const { app, context } = dashboardHarness();
  context.data = {
    ...dashboardData,
    pricing: { source: "fixture", historical_pricing: { enabled: true }, note: "Remote saved estimates" },
  };
  vm.runInContext("render(data)", context);
  assert.match(app.innerHTML, /data-export-card="api-estimate"[\s\S]*?Remote saved estimates/);
  assert.doesNotMatch(app.innerHTML, /Historical rates · fixture/);
});

test("dashboard Export closes on Escape and outside clicks with the expected focus behavior", () => {
  const { app, browser, context, dispatch, elements } = dashboardHarness();
  context.data = dashboardData;
  vm.runInContext("render(data)", context);
  const trigger = elements.get("#export-trigger");
  const menu = elements.get("#export-menu");
  const action = elements.get("[data-export-zip]");
  dispatch(app, "click", trigger);
  assert.equal(trigger["aria-expanded"], "true");
  assert.equal(menu.hidden, false);
  action.focus();
  assert.equal(dispatch(browser.document, "keydown", action, "Escape").defaultPrevented, true);
  assert.equal(menu.hidden, true);
  assert.equal(browser.document.activeElement, trigger);
  dispatch(app, "click", trigger);
  const outside = browser.document.createElement("button");
  outside.focus();
  dispatch(browser.document, "click", outside);
  assert.equal(trigger["aria-expanded"], "false");
  assert.equal(menu.hidden, true);
  assert.equal(browser.document.activeElement, outside);
});

for (const update of ['activeTableView = "requests"; updateTableView(data)', "render(data)"]) {
  test(`dashboard ${update} cancels a ZIP even if its bytes arrive after the replacement`, async () => {
    const { app, browser, cards, context, dispatch, downloads, elements, requests } = dashboardHarness();
    context.data = dashboardData;
    vm.runInContext("render(data)", context);
    dispatch(app, "click", elements.get("#export-trigger"));
    dispatch(app, "click", elements.get("[data-export-zip]"));
    assert.equal(requests.length, 1);
    const pending = requests[0];
    assert.deepEqual(Array.from(pending.descriptors, (card) => card.element), cards);
    const status = browser.document.querySelector("#export-status");
    assert.equal(status.role, "status");
    assert.match(status.textContent, /Preparing ZIP/);
    vm.runInContext(update, context);
    assert.equal(pending.signal.aborted, true);
    pending.resolve(new Blob(["late"]));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(downloads.length, 0);
    assert.equal(browser.document.querySelector("#export-status"), status);
    assert.match(status.textContent, /canceled/);
  });
}

test("background refresh automatic fallback to All aborts an in-flight export before the All fetch resolves", async () => {
  const { app, browser, context, dispatch, downloads, elements, requests } = dashboardHarness();
  const errors = [];
  browser.console.error = (...args) => errors.push(args);
  const fetchUrls = [];
  let resolveFallback;
  let markAllFetchStarted;
  const allFetchStarted = new Promise((resolve) => { markAllFetchStarted = resolve; });
  browser.fetch = (url) => {
    fetchUrls.push(String(url));
    if (fetchUrls.length === 1) {
      return Promise.resolve({
        ok: true,
        json: async () => ({ ...dashboardData, provider: "codex", available_providers: ["claude"] })
      });
    }
    markAllFetchStarted();
    return new Promise((resolve) => {
      resolveFallback = () => resolve({
        ok: true,
        json: async () => ({ ...dashboardData, provider: "all", provider_label: "All", available_providers: ["claude"] })
      });
    });
  };
  context.data = dashboardData;
  vm.runInContext('activeProvider = "codex"; render(data)', context);
  dispatch(app, "click", elements.get("#export-trigger"));
  dispatch(app, "click", elements.get("[data-export-zip]"));
  assert.equal(requests.length, 1);
  const pending = requests[0];

  const refreshing = vm.runInContext("refresh({ background: true })", context);
  await allFetchStarted;
  assert.equal(fetchUrls.length, 2);
  assert.match(fetchUrls[0], /provider=codex/);
  assert.match(fetchUrls[1], /provider=all/);
  assert.deepEqual(errors, []);
  assert.equal(pending.signal.aborted, true);
  // Final encode completes while the fallback All fetch is still pending.
  pending.resolve(new Blob(["stale-codex-zip"]));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(downloads.length, 0);

  resolveFallback();
  await refreshing;
  assert.deepEqual(errors, []);
  assert.doesNotMatch(app.innerHTML, /class="state error"/);
  assert.equal(downloads.length, 0);
});

test("cardToCanvas freezes computed font-size and line-height into the serialized SVG markup", async (t) => {
  const { cardToCanvas } = await loadExport();
  const captured = [];
  const saved = {
    getComputedStyle: globalThis.getComputedStyle,
    XMLSerializer: globalThis.XMLSerializer,
    Image: globalThis.Image,
    document: globalThis.document
  };
  t.after(() => Object.assign(globalThis, saved));

  class FakeNode {
    constructor(tag, { fontSize = "16px", lineHeight = "20px", width = 400, height = 200 } = {}) {
      this.localName = tag;
      this.dataset = {};
      this.children = [];
      this.attrs = {};
      this._metrics = { fontSize, lineHeight, width, height };
      this.style = {
        setProperty(name, value) { this[name] = value; },
        getPropertyValue(name) { return this[name] ?? ""; }
      };
    }
    append(child) { child.parentElement = this; this.children.push(child); }
    remove() {
      if (this.parentElement) this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
      this.parentElement = null;
    }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    removeAttribute(k) { delete this.attrs[k]; }
    hasAttribute(k) { return Object.hasOwn(this.attrs, k); }
    closest() { return null; }
    contains(node) { return this === node || this.children.some((c) => c.contains(node)); }
    querySelectorAll() { return this.children.flatMap((c) => [c, ...c.querySelectorAll()]); }
    getBoundingClientRect() { return { width: this._metrics.width, height: this._metrics.height }; }
    cloneNode(deep) {
      const copy = new FakeNode(this.localName, this._metrics);
      if (deep) for (const child of this.children) copy.append(child.cloneNode(true));
      return copy;
    }
  }

  const fakeDoc = {
    documentElement: new FakeNode("html", { fontSize: "16px", lineHeight: "20px" }),
    body: new FakeNode("body"),
    styleSheets: [],
    defaultView: { matchMedia: () => ({ matches: false }) },
    createElement(tag) {
      if (tag === "canvas") {
        return { width: 0, height: 0, getContext: () => ({ drawImage() {} }) };
      }
      return new FakeNode(tag);
    }
  };
  const card = new FakeNode("article", { fontSize: "16px", lineHeight: "22px", width: 400, height: 220 });
  card.ownerDocument = fakeDoc;
  const hero = new FakeNode("strong", { fontSize: "48px", lineHeight: "52px", width: 320, height: 52 });
  hero.ownerDocument = fakeDoc;
  card.append(hero);

  globalThis.document = fakeDoc;
  globalThis.getComputedStyle = (node) => ({
    ...node._metrics,
    overflowX: "visible",
    getPropertyValue: () => "",
    [Symbol.iterator]: () => [][Symbol.iterator]()
  });
  globalThis.XMLSerializer = class {
    serializeToString(node) {
      const walk = (el) => `<${el.localName} data-fs="${el.style.fontSize || ""}" data-lh="${el.style.lineHeight || ""}">${el.children.map(walk).join("")}</${el.localName}>`;
      return walk(node);
    }
  };
  globalThis.Image = class {
    set src(value) {
      captured.push(decodeURIComponent(value));
      queueMicrotask(() => this.onload?.());
    }
  };

  await cardToCanvas(card, { scale: 2 });
  assert.equal(captured.length, 1);
  assert.match(captured[0], /<strong data-fs="48px" data-lh="52px">/);
  assert.match(captured[0], /<article data-fs="16px" data-lh="22px">/);
});
