import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { providerOptions } from "../src/provider-state.js";

const mainSource = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");
const overlaySource = readFileSync(new URL("../src/wrapped/overlay.js", import.meta.url), "utf8");
const stylesSource = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

function productionFunction(name) {
  const start = mainSource.search(new RegExp(`^(?:async )?function ${name}\\(`, "m"));
  assert.notEqual(start, -1, `Missing function ${name}`);
  return mainSource.slice(start, mainSource.indexOf("\n}", start) + 2);
}

function renderHealth(data, diagnostics) {
  const renderer = mainSource.slice(
    mainSource.indexOf("function renderDataHealth("),
    mainSource.indexOf("function renderDiagnosticsLoading(")
  );
  const logos = mainSource.slice(
    mainSource.indexOf("const providerLogoPaths"),
    mainSource.indexOf("const initialState")
  );
  const renderLogo = mainSource.slice(
    mainSource.indexOf("function providerLogo("),
    mainSource.indexOf("function metricCard(")
  );
  const escapeFn = productionFunction("escapeHtml");
  return vm.runInNewContext(`${logos}${renderLogo}${escapeFn}${renderer}renderDataHealth(diagnostics, data)`, {
    providerOptions,
    data,
    diagnostics: { summary: {}, ...diagnostics },
    full: (value) => String(value || 0),
    compactNumber: String,
    formatTimestamp: (value, fallback) => value || fallback,
    icon: () => ""
  });
}

test("host selector stays hidden when single-host and CSS nowrap overrides .segments", () => {
  assert.match(mainSource, /Array\.isArray\(data\.hosts\)\s*&&\s*data\.hosts\.length\s*>\s*1/);
  assert.match(mainSource, /class="segments host-switch"/);
  assert.match(stylesSource, /\.segments\s*\{[\s\S]*\.segments\.host-switch\s*\{[^}]*flex-wrap:\s*nowrap/s);
});

test("Data Health escapes remote display names/issues and shows N/A for remote-only conflicts", () => {
  const html = renderHealth(
    { provider: "all", host: "vps-1", available_providers: ["zcode"] },
    {
      host: "vps-1",
      summary: { deduplicated_usage_updates: 42, conflicts: null },
      sources: [],
      provider_breakdown: { zcode: { events: 42 } },
      remote_hosts: [
        {
          host_id: "vps-1",
          display_name: '<img src=x onerror="alert(1)"> VPS',
          event_count: 42,
          exported_at: "2026-07-16T12:10:00Z",
          source_last_indexed_at: "2026-07-16T12:05:00Z",
          received_at: "2026-07-16T12:11:00Z",
          providers: ["zcode"]
        }
      ],
      remote_issues: [
        {
          kind: "rejected_snapshot",
          label: "bad<script>.mm.sqlite",
          severity: "bad",
          message: "Snapshot contains unsupported provider; upgrade MeterMesh viewer"
        }
      ]
    }
  );
  assert.match(html, /Remote host snapshots/);
  assert.match(html, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt; VPS/);
  assert.doesNotMatch(html, /<img src=x/);
  assert.match(html, /bad&lt;script&gt;\.mm\.sqlite/);
  assert.match(html, /unavailable for remote snapshots/);
  assert.match(html, /<strong>N\/A<\/strong>/);
  assert.doesNotMatch(html, /Source registry/);
});

test("selectHost updates URL scope and omits host param for all", () => {
  const urls = [];
  const ctx = vm.createContext({
    URLSearchParams,
    Intl,
    history: { replaceState(_s, _t, url) { urls.push(url); } }
  });
  vm.runInContext(
    `
    let activeProvider = "all", activeHost = "all", activeRange = "30d", activeChartRange = "30d";
    let activeVisualization = "heatmap", cacheMode = "with_cache", workdaysOnly = false;
    let activeTableView = "usage", requestGroup = "none", requestPage = 1, requestPageSize = 25;
    let customRangePending = false, customRangeOpen = false;
    const expandedModels = new Set(["m1"]);
    function invalidateRequests() {}
    function resetUsageTablePages() {}
    ` + [
      productionFunction("normalizeHost"),
      productionFunction("buildQuery"),
      productionFunction("syncUrl"),
      productionFunction("selectHost")
    ].join("\n"),
    ctx
  );
  vm.runInContext(`selectHost("vps-1"); selectHost("all"); selectHost("../bad");`, ctx);
  assert.match(urls[0], /host=vps-1/);
  assert.doesNotMatch(urls[1], /host=/);
  assert.doesNotMatch(urls[2], /host=/);
});

test("Wrapped overlay threads host scope and remote versions into URL and browser cache key", () => {
  assert.match(overlaySource, /host = "all", remoteVersionsKey = ""/);
  assert.match(overlaySource, /if \(hostScope !== "all"\) query\.set\("host", hostScope\)/);
  assert.match(overlaySource, /return `\$\{hostScope\}:\$\{remoteVersionsKey\}:\$\{providerScope\}`/);
});

test("Wrapped detects unexpected host fallback, blocks export, and requires explicit scope switch", () => {
  const slidesSource = readFileSync(new URL("../src/wrapped/slides.js", import.meta.url), "utf8");
  assert.match(overlaySource, /function hasUnexpectedHostFallback\(result\)/);
  assert.match(overlaySource, /status = "host_unavailable"/);
  assert.match(overlaySource, /hasUnexpectedHostFallback\(payload\)/);
  assert.match(overlaySource, /dataset\.wrappedSwitchHost/);
  assert.match(slidesSource, /data-wrapped-switch-host=/);
  assert.match(slidesSource, /host_unavailable:/);
  // Both load() and retryPricing() must guard against silent widening.
  const fallbackChecks = [...overlaySource.matchAll(/if \(hasUnexpectedHostFallback\(result\)\)/g)];
  assert.equal(fallbackChecks.length, 2);
});

test("Partial host coverage is surfaced on primary dashboard and exports include host identity", () => {
  assert.match(mainSource, /Partial coverage: \$\{full\(data\.host_coverage\.attached\)\} of \$\{full\(data\.host_coverage\.total\)\} remote hosts/);
  assert.match(mainSource, /All hosts \(\$\{full\(data\.host_coverage\.attached\)\}\/\$\{full\(data\.host_coverage\.total\)\}\)/);
  assert.match(mainSource, /const filename = `metermesh\$\{hostSegment\}-\$\{provider\}-\$\{range\}/);
  assert.match(overlaySource, /const base = `metermesh-wrapped-\$\{year\}\$\{hostSlug\}-\$\{sanitizeExportName\(snapshotScope\)\}`/);
});

test("Data Health banner surfaces remote errors/warnings even with zero local sources", () => {
  // Multi-host all scope with local sources ready + 1 remote error must surface remote error count in banner.
  const withLocal = renderHealth(
    { provider: "all", host: "all", available_providers: ["codex"] },
    {
      host: "all",
      summary: { deduplicated_usage_updates: 10, conflicts: 0 },
      sources: [{ provider: "codex", label: "Codex local", enabled: true, status: "ready", event_count: 10 }],
      provider_breakdown: { codex: { events: 10 } },
      remote_hosts: [],
      remote_issues: [{ kind: "rejected_snapshot", label: "bad.mm.sqlite", severity: "bad", message: "Invalid" }]
    }
  );
  assert.match(withLocal, /Needs attention/);
  assert.match(withLocal, /1 remote snapshot error/);

  // Viewer with 0 local sources + 1 remote error must NOT mask error behind "No active sources".
  const noLocalErr = renderHealth(
    { provider: "all", host: "all", available_providers: ["zcode"] },
    {
      host: "all",
      summary: { deduplicated_usage_updates: 0, conflicts: 0 },
      sources: [],
      provider_breakdown: {},
      remote_hosts: [],
      remote_issues: [{ kind: "attach_failed", label: "VPS", severity: "bad", message: "Unreadable" }]
    }
  );
  assert.match(noLocalErr, /Needs attention/);
  assert.match(noLocalErr, /1 remote snapshot error/);
  assert.doesNotMatch(noLocalErr, /No active sources/);
});

test("Cold startup preserves bookmarked ?host=<peer> while inbox_scan_pending and Data Health invalidates on remote_issues changes", async () => {
  const timers = new Map();
  let timerId = 0;
  const urls = [];
  const requestedUsageUrls = [];
  let renderCount = 0;
  const usageResponses = [
    { generation: 1, host: "all", hosts: [{ host_id: "local" }], remote_versions: [], remote_issues: [], inbox_scan_pending: true, sync: { state: "idle" }, fresh_at: "2026-07-16T12:00:00Z" },
    { generation: 1, host: "peer-1", hosts: [{ host_id: "local" }, { host_id: "peer-1", version: "v1" }], remote_versions: [["peer-1", "v1"]], remote_issues: [], inbox_scan_pending: false, sync: { state: "idle" }, fresh_at: "2026-07-16T12:00:00Z" }
  ];
  const statusResponses = [
    { generation: 1, host: "peer-1", hosts: [{ host_id: "local" }, { host_id: "peer-1", version: "v1" }], remote_versions: [["peer-1", "v1"]], remote_issues: [], inbox_scan_pending: false, source_sync: { state: "idle" }, fresh_at: "2026-07-16T12:00:00Z" },
    { generation: 1, host: "peer-1", hosts: [{ host_id: "local" }, { host_id: "peer-1", version: "v1" }], remote_versions: [["peer-1", "v1"]], remote_issues: [{ kind: "rejected_snapshot", severity: "bad", label: "bad.mm.sqlite", message: "Invalid" }], inbox_scan_pending: false, source_sync: { state: "idle" }, fresh_at: "2026-07-16T12:00:00Z" },
    { generation: 1, host: "peer-1", hosts: [{ host_id: "local" }, { host_id: "peer-1", version: "v1" }], remote_versions: [["peer-1", "v1"]], remote_issues: [], inbox_scan_pending: false, source_sync: { state: "idle" }, fresh_at: "2026-07-16T12:00:00Z" }
  ];

  const ctx = vm.createContext({
    AbortController,
    URLSearchParams,
    Intl,
    console: { warn() {}, error() {}, info() {} },
    window: {
      setTimeout(cb, delay) { timers.set(++timerId, { cb, delay }); return timerId; },
      clearTimeout(id) { timers.delete(id); }
    },
    document: { documentElement: { classList: { remove() {} } } },
    history: { replaceState(_s, _t, url) { urls.push(url); } },
    shouldFallbackUnavailableProvider: () => false,
    isWrappedSyncing: () => false,
    async fetch(url) {
      if (url.startsWith("/api/unibase/status")) {
        return { ok: true, json: async () => statusResponses.shift() };
      }
      requestedUsageUrls.push(url);
      return { ok: true, json: async () => usageResponses.shift() };
    }
  });
  vm.runInContext(
    `
    let activeProvider = "all", activeHost = "peer-1", activeRange = "30d", activeChartRange = "30d";
    let activeVisualization = "heatmap", cacheMode = "with_cache", workdaysOnly = false;
    let activeTableView = "usage", requestGroup = "none", requestPage = 1, requestPageSize = 25;
    let customRangePending = false, customRangeOpen = false, chartCustomRangePending = false, chartCustomRangeOpen = false;
    let customStartDate = "", customEndDate = "", chartStartDate = "", chartEndDate = "";
    let currentData = null, sourceSyncPollTimer = null, usageController = null, pendingSourceSyncConflict = null, manualRefreshPending = false;
    let settingsError = null, settingsData = null;
    const usageCache = new Map(), diagnosticsCache = new Map(), diagnosticsErrors = new Map(), expandedModels = new Set();
    function abortDashboardExport() {}
    function cancelDiagnosticsRequest() { cancelDiagnosticsHook(); }
    function invalidateRequests() {}
    function resetUsageTablePages() {}
    function saveActiveChartState() {}
    function diagnosticsKey(data) { return data.host + ":" + data.range; }
    function load(range) {
      return fetch("/api/usage?" + buildQuery(range)).then((r) => r.json());
    }
    function render(data) {
      currentData = data;
      renderCountHook();
      scheduleSourceSyncPoll(data);
    }
    ` + [
      productionFunction("normalizeHost"),
      productionFunction("buildQuery"),
      productionFunction("syncUrl"),
      productionFunction("invalidateDashboardCaches"),
      productionFunction("applySourceSyncStatus"),
      productionFunction("scheduleSourceSyncPoll"),
      productionFunction("refresh")
    ].join("\n"),
    ctx
  );
  let cancelDiagnosticsCount = 0;
  ctx.renderCountHook = () => { renderCount += 1; };
  ctx.cancelDiagnosticsHook = () => { cancelDiagnosticsCount += 1; };

  // 1) Initial load while inbox_scan_pending=true preserves activeHost="peer-1" without rewriting URL!
  await vm.runInContext("refresh()", ctx);
  assert.equal(vm.runInContext("activeHost", ctx), "peer-1");
  assert.equal(urls.length, 0);
  assert.match(requestedUsageUrls[0], /host=peer-1/);

  // 2) Next status poll reports inbox_scan_pending=false -> reloads and resolves peer-1!
  const [id1, t1] = [...timers.entries()][0];
  assert.equal(t1.delay, 1000);
  timers.delete(id1);
  await t1.cb();
  assert.equal(vm.runInContext("activeHost", ctx), "peer-1");
  assert.equal(vm.runInContext("currentData.host", ctx), "peer-1");
  assert.match(requestedUsageUrls[1], /host=peer-1/);

  // 3) On Data Health tab, a background change in remote_issues cancels any in-flight diagnostics fetch,
  //    invalidates diagnosticsCache & re-renders (both appear and clear).
  vm.runInContext('activeTableView = "diagnostics"; diagnosticsCache.set(diagnosticsKey(currentData), { summary: {} });', ctx);
  const rendersBeforeIssue = renderCount;
  const cancelsBeforeIssue = cancelDiagnosticsCount;
  const [id2, t2] = [...timers.entries()][0];
  timers.delete(id2);
  await t2.cb();
  assert.equal(cancelDiagnosticsCount, cancelsBeforeIssue + 1);
  assert.equal(vm.runInContext("diagnosticsCache.size", ctx), 0);
  assert.equal(renderCount, rendersBeforeIssue + 1);

  vm.runInContext('diagnosticsCache.set(diagnosticsKey(currentData), { summary: {} });', ctx);
  const rendersBeforeClear = renderCount;
  const cancelsBeforeClear = cancelDiagnosticsCount;
  const [id3, t3] = [...timers.entries()][0];
  timers.delete(id3);
  await t3.cb();
  assert.equal(cancelDiagnosticsCount, cancelsBeforeClear + 1);
  assert.equal(vm.runInContext("diagnosticsCache.size", ctx), 0);
  assert.equal(renderCount, rendersBeforeClear + 1);
});

test("Data Health renders HTTP peer transport state, uncached peers, and forgotten host restore", () => {
  const html = renderHealth(
    { provider: "all", host: "all", available_providers: ["cliproxy"] },
    {
      host: "all",
      summary: { deduplicated_usage_updates: 10, conflicts: 0 },
      sources: [],
      provider_breakdown: { cliproxy: { events: 10 } },
      remote_hosts: [
        {
          host_id: "vps-cliproxy",
          display_name: "VPS CLIProxy",
          transport: "http",
          syncing: true,
          event_count: 10,
          exported_at: "2026-07-16T12:10:00Z",
          source_last_indexed_at: "2026-07-16T12:05:00Z",
          last_success_at: "2026-07-16T12:11:00Z",
          providers: ["cliproxy"]
        }
      ],
      remote_peers: [
        {
          host_id: "vps-cliproxy",
          display_name: "VPS CLIProxy",
          transport: "http",
          enabled: true,
          forgotten: false,
          syncing: true,
          status: "syncing"
        },
        {
          host_id: "vps-new",
          display_name: "New <Peer>",
          transport: "http",
          enabled: true,
          forgotten: false,
          syncing: false,
          status: "error",
          last_attempt_at: "2026-07-16T12:12:00Z",
          last_error_code: "connection_failed",
          last_error_message: "Could not reach remote peer"
        }
      ],
      forgotten_hosts: [
        {
          host_id: "old-vps",
          display_name: "Old VPS",
          forgotten_at: "2026-07-15T09:00:00Z",
          configured_peer: true
        }
      ],
      remote_issues: [
        {
          kind: "peer_pull_failed",
          host_id: "vps-new",
          label: "New <Peer>",
          severity: "bad",
          message: "Could not reach remote peer"
        },
        {
          kind: "transport_conflict",
          host_id: "vps-cliproxy",
          label: "VPS CLIProxy",
          severity: "warn",
          message: "Host is configured in both peers.json and inbox/sync-dir"
        }
      ]
    }
  );
  assert.match(html, /HTTP peer/);
  assert.match(html, /Syncing…/);
  assert.match(html, /New &lt;Peer&gt;/);
  assert.match(html, /Could not reach remote peer/);
  assert.match(html, /paused in peers\.json/);
  assert.match(html, /data-unforget-host="old-vps"/);
  assert.match(html, /Needs attention/);
  assert.match(html, /1 remote snapshot error/);
  assert.match(html, /transport conflict/);
  // peer_pull_failed is not duplicated as a second row when the peer row already shows the error
  assert.doesNotMatch(html, /peer pull failed/);
  assert.equal((html.match(/Could not reach remote peer/g) || []).length, 1);
});

test("Header sync status and polling track active peer_sync state and Restore binds inside bindTableView", async () => {
  assert.match(mainSource, /const peerSyncRunning = data\.peer_sync\?\.state === "running"/);
  assert.match(mainSource, /syncing remote peers/);
  assert.match(mainSource, /const peerSyncActive = data\.peer_sync\?\.state === "running"/);
  assert.match(mainSource, /const delay = \(syncing \|\| inboxScanPending \|\| peerSyncPending \|\| peerSyncActive\) \? 1000/);
  assert.match(mainSource, /\/api\/hosts\/unforget/);

  // Behavioral check: bindTableView wires [data-unforget-host] after async Data Health render and POSTs /api/hosts/unforget.
  const posted = [];
  let refreshed = 0;
  let invalidated = 0;
  const listeners = new Map();
  const fakeButton = {
    dataset: { unforgetHost: "old-vps" },
    disabled: false,
    addEventListener(type, fn) { listeners.set(type, fn); }
  };
  const ctx = vm.createContext({
    document: {
      querySelectorAll(selector) {
        return selector === "[data-unforget-host]" ? [fakeButton] : [];
      },
      querySelector() { return null; }
    },
    window: { alert() {} },
    async fetch(url, opts) {
      posted.push({ url, opts });
      return { ok: true, json: async () => ({ host_id: "old-vps", forgotten: false }) };
    }
  });
  const bindTableViewStart = mainSource.indexOf("function bindTableView(");
  const bindTableViewSlice = mainSource.slice(bindTableViewStart, mainSource.indexOf("\n  document.querySelectorAll(\"[data-usage-page]\")", bindTableViewStart)) + "\n}";
  vm.runInContext(
    `
    function invalidateDashboardCaches() { onInvalidate(); }
    async function refresh() { onRefresh(); }
    ` + bindTableViewSlice,
    ctx
  );
  ctx.onInvalidate = () => { invalidated += 1; };
  ctx.onRefresh = () => { refreshed += 1; };
  vm.runInContext("bindTableView({})", ctx);
  assert.equal(typeof listeners.get("click"), "function");
  await listeners.get("click")();
  assert.equal(posted.length, 1);
  assert.equal(posted[0].url, "/api/hosts/unforget");
  assert.equal(posted[0].opts.method, "POST");
  assert.deepEqual(JSON.parse(posted[0].opts.body), { host_id: "old-vps" });
  assert.equal(invalidated, 1);
  assert.equal(refreshed, 1);
});
