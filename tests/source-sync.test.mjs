import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import * as providerState from "../src/provider-state.js";
import { WRAPPED_YEAR, isWrappedAvailable, isWrappedSyncing } from "../src/wrapped/config.js";

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");

function productionFunction(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, "m"));
  assert.notEqual(start, -1, `Missing function ${name}`);
  return source.slice(start, source.indexOf("\n}", start) + 2);
}

const freshAt = "2026-10-23T12:00:00Z";
const committedUsage = { generation: 2, sync: { state: "idle" }, fresh_at: freshAt, sessions: 15 };
const activeOperation = { operation_id: "resync-1", kind: "resync", state: "running" };

function dashboard({
  data = { generation: 1, sync: { state: "idle" }, fresh_at: null, sessions: 3 },
  view = "requests",
  status = { generation: 1, source_sync: { state: "idle" }, fresh_at: null },
  usage = [committedUsage],
  cachedUsage,
  provider = "all",
  refreshAccepted,
  refreshConflict,
  settings
} = {}) {
  const timers = new Map();
  let timerId = 0;
  const app = { innerHTML: "" };
  const context = vm.createContext({
    AbortController, URLSearchParams, TypeError, WRAPPED_YEAR, isWrappedAvailable, isWrappedSyncing,
    window: {
      clearTimeout(id) { timers.delete(id); },
      setTimeout(callback, delay) {
        timers.set(++timerId, { callback, delay });
        return timerId;
      },
      setInterval() { return 1; },
      clearInterval() {}
    },
    console: { info() {}, error() {}, warn() {} },
    document: {
      documentElement: { classList: { add() {}, remove() {}, toggle() {} }, dataset: {} },
      querySelector: () => null,
      querySelectorAll: () => []
    },
     app, data, view, status, usage: [...usage], cachedUsage, provider, refreshAccepted, refreshConflict, settings,
     ...providerState,
    rangeOptions: [],
    percentageFormatter: new Intl.NumberFormat("en"),
    full: String, escapeHtml: String, compactNumber: String, formatTimestamp: String,
    money: String, truncateModelName: String,
    heatmapScrollPosition() {}, restoreHeatmapScroll() {}, hideModelNameTooltip() {}, bindTableView() {},
    describeRange() { return ""; },
    icon() { return ""; },
    providerLogo() { return ""; },
    renderSettingsDialog() { return ""; },
    metricCard() { return ""; },
    groupMetricItem() { return ""; }
  });
  vm.runInContext(`
    let manualRefreshPending = false, settingsOpen = false;
    let settingsLoading = false, settingsError = null, settingsData = null, settingsDraft = null;
    let settingsApplyPending = false, settingsApplied = false, settingsActiveTab = "general";
    let settingsSessionId = 0, settingsRemoteReloadError = null, settingsRemoteReloadPending = false;
    let settingsRemoteReloadQueued = false, settingsRemoteReloadVersion = 0;
    const settingsRestoringHosts = new Set();
    const settingsRestoredDuringLoad = new Set();
    let operationPollTimer = null;
     let pendingSourceSyncConflict = null;
     let dashboardExportController = null, exportMenuOpen = false;
    let sourceSyncPollTimer = null;
    let currentData = data && withTotals(data);
     let activeProvider = provider, activeHost = "all", activeTableView = view, activeRange = "30d", activeChartRange = "30d";
     let activeVisualization = "heatmap", cacheMode = "all", workdaysOnly = false;
    let customRangePending, customRangeOpen, chartCustomRangePending, chartCustomRangeOpen;
    let usageController = null, usageLoadTimer = null;
     let requestSnapshot = "old", requestPage = 2;
     let requestGroup = "1m", requestPageSize = 25, dailyUsagePage = 3, modelUsagePage = 4;
     const expandedModels = new Set(["old-model"]);
    let requestsPayload = { snapshot: "old", items: [{ timestamp: "2026-10-01" }] };
    let requestsController = null, requestsError = null;
    const usageCache = new Map(), diagnosticsCache = new Map(), diagnosticsErrors = new Map();
     if (cachedUsage) usageCache.set(buildQuery(activeRange), withTotals(cachedUsage));
    const requestChildrenControllers = new Map(), requestChildrenErrors = new Map();
    const requestChildrenLoading = new Set(), expandedRequestGroups = new Set();
    let renderedItems = requestsPayload.items, requestsFetched = 0, usageFetched = 0, statusFetched = 0;
     const renderedUsage = [];
     const usageScopes = [], urls = [];
     const history = { replaceState(_state, _title, url) { urls.push(url); } };
    function updateTableView() { renderedItems = requestsPayload?.items || []; }
    function requestsParams() {
      const params = new URLSearchParams({page: String(requestPage)});
      if (requestSnapshot) params.set("snapshot", requestSnapshot);
      return params;
    }
    function cancelDiagnosticsRequest() {}
    function diagnosticsKey(data) { return data.range; }
    function saveActiveChartState() {}
    function settingsDraftFromData(payload) { return payload; }
    async function pollOperation() {}
    function withTotals(data) { return { totals: {}, ...data }; }
    function renderTableView(data) {
      renderedUsage.push(data.sessions);
      return "";
    }
    async function fetch(url) {
      if (url === "/api/settings") {
        const next = await settings;
        if (next instanceof TypeError) throw next;
        if (typeof next === "number") return { ok: false, status: next };
        return { ok: true, json: async () => next };
      }
      if (url === "/api/sources/refresh") {
        if (refreshAccepted) return { ok: true, status: 202, json: async () => refreshAccepted };
        return { ok: false, status: 409, json: async () => refreshConflict };
      }
      if (url.startsWith("/api/unibase/status")) {
        statusFetched++;
        if (status instanceof TypeError) throw status;
        if (typeof status === "number") return { ok: false, status };
        return { ok: true, json: async () => status };
      }
       if (url.startsWith("/api/usage?")) {
         usageFetched++;
         usageScopes.push(new URLSearchParams(url.split("?")[1]).get("provider"));
        const next = await usage.shift();
        if (next instanceof TypeError) throw next;
        if (typeof next === "number") return { ok: false, status: next };
        return { ok: true, json: async () => withTotals(next) };
      }
      requestsFetched++;
      if (new URLSearchParams(url.split("?")[1]).has("snapshot")) throw new Error("Old snapshot reused");
      return { ok: true, json: async () => ({
        snapshot: "new", page: 1, items: [{ timestamp: "2026-10-23" }]
      }) };
    }
  ` + [
    "invalidateRequests", "invalidateDashboardCaches", "ensureRequests", "renderCurrentData", "openSettings",
     "syncProgressView", "updateSyncProgress", "refreshSourceChanges", "applySourceSyncStatus", "scheduleSourceSyncPoll",
     "dailySeries", "tokenSeries", "render", "load", "refresh",
     "buildQuery", "syncUrl", "selectProvider", "selectHost", "normalizeHost", "resetUsageTablePages",
     "abortDashboardExport", "exportCardAttributes", "exportPngButton"
  ]
    .map(productionFunction).join("\n"), context);

  const run = (script) => vm.runInContext(script, context);
  return {
    app, run,
    nextDelay: () => timers.values().next().value?.delay,
    async runTimer() {
      const [id, { callback }] = timers.entries().next().value;
      timers.delete(id);
      await callback();
    },
    result: () => JSON.parse(run(`JSON.stringify({
       currentData, activeProvider, activeTableView, renderedItems, renderedUsage, requestPage, requestsFetched, requestSnapshot,
       usageFetched, statusFetched, usageScopes, urls, dailyUsagePage, modelUsagePage, expandedModels: [...expandedModels],
       settingsOpen, settingsLoading, settingsData, settingsError
    })`))
  };
}

async function poll(generation, syncState, options) {
  const board = dashboard({
    status: { generation, source_sync: { state: syncState }, fresh_at: null },
    ...options
  });
  board.run("scheduleSourceSyncPoll(currentData)");
  await board.runTimer();
  return board.result();
}

const fileSync = {
  state: "running",
  progress: { phase: "checking", provider: "codex", files_checked: 25, files_total: 100, elapsed_seconds: 92 }
};
const dbSync = {
  state: "running",
  progress: { phase: "reading_database", provider: "opencode", elapsed_seconds: 99 }
};

test("progress ticks update only the strip and clear file counts for database sources", async () => {
  const board = dashboard({
    data: { ...committedUsage, sync: { state: "running" } },
    status: { generation: 2, source_sync: fileSync }
  });
  board.run(`
    const parts = {
      "[role=status]": {}, ".sync-count": {}, ".sync-elapsed": {},
      progress: { removeAttribute(key) { delete this[key]; } }
    };
    document.querySelector = selector => selector === "#source-sync-progress"
      ? { querySelector: key => parts[key] } : null;
    render(currentData);
  `);
  assert.match(board.app.innerHTML, /Showing saved data from/);
  assert.match(board.app.innerHTML, /id="source-sync-progress"/);
  assert.equal(board.run('parts["[role=status]"].textContent'), "Checking local sources…");
  await board.runTimer();
  assert.equal(board.run('parts["[role=status]"].textContent'), "Updating Codex");
  assert.equal(board.run('parts[".sync-elapsed"].textContent'), "1m 32s elapsed");
  assert.equal(board.run('parts[".sync-count"].textContent'), "25 of 100 files checked");
  assert.equal(board.run("parts.progress.value"), 0.25);
  board.run(`status.source_sync = ${JSON.stringify(dbSync)}`);
  await board.runTimer();
  assert.equal(board.run('parts["[role=status]"].textContent'), "Reading OpenCode database…");
  assert.equal(board.run('parts[".sync-count"].textContent'), "");
  assert.equal(board.run("parts.progress.value"), undefined);
  assert.deepEqual(board.result().renderedUsage, [15]);
  assert.equal(board.result().requestPage, 2);
  assert.equal(board.result().usageFetched, 0);
  board.run('status.source_sync = { state: "idle" }');
  await board.runTimer();
  assert.doesNotMatch(board.app.innerHTML, /id="source-sync-progress"/);
});

test("manual sync shows accepted progress and loads sources as they finish with one poll loop", async () => {
  const board = dashboard({
    view: "usage", refreshAccepted: fileSync,
    status: { generation: 2, source_sync: dbSync },
    usage: [{ ...committedUsage, sync: dbSync }, committedUsage]
  });
  const refreshing = board.run("refreshSourceChanges()");
  await new Promise(setImmediate);
  assert.deepEqual(board.result().currentData.sync, fileSync);
  assert.match(board.app.innerHTML, /Usage will appear as each source finishes/);
  assert.equal(board.nextDelay(), 500);
  await board.runTimer();
  await new Promise(setImmediate);
  assert.deepEqual(board.result().currentData.sync, dbSync);
  assert.equal(board.result().usageFetched, 1);
  board.run('status.source_sync = { state: "idle" }');
  await board.runTimer();
  await refreshing;
  assert.equal(board.result().statusFetched, 2);
  assert.doesNotMatch(board.app.innerHTML, /id="source-sync-progress"/);
  assert.equal(board.nextDelay(), 30000);
});

test("manual sync publishes completed remote changes while local files are still being checked", async () => {
  const remote = { peer_sync: { state: "idle" }, remote_versions: [["vps", "v2"]], inbox_scan_pending: false };
  const board = dashboard({
    view: "usage",
    data: { ...committedUsage, inbox_scan_pending: true, remote_versions: [["vps", "v1"]] },
    refreshAccepted: { ...fileSync, peer_sync: { state: "running" } },
    status: { generation: 2, source_sync: fileSync, ...remote },
    usage: [{ ...committedUsage, ...remote, sync: fileSync }, { ...committedUsage, ...remote }]
  });
  const refreshing = board.run("refreshSourceChanges()");
  await new Promise(setImmediate);
  assert.match(board.app.innerHTML, /syncing remote peers/);
  await board.runTimer();
  await new Promise(setImmediate);
  assert.equal(board.result().currentData.peer_sync.state, "idle");
  assert.deepEqual(board.result().currentData.remote_versions, remote.remote_versions);
  assert.equal(board.result().currentData.inbox_scan_pending, false);
  assert.equal(board.result().currentData.sync.state, "running");
  assert.doesNotMatch(board.app.innerHTML, /syncing remote peers/);
  board.run('status.source_sync = { state: "idle" }');
  await board.runTimer();
  await refreshing;
});

test("changing the cache display keeps the latest progress from the status poll", async () => {
  const board = dashboard({
    data: { ...committedUsage, sync: fileSync }, view: "usage",
    status: { generation: 2, source_sync: dbSync }
  });
  board.run(productionFunction("bindTableView") + `
    let toggleCache;
    const resolveCacheMode = value => value;
    document.querySelectorAll = selector => selector === "[data-cache-mode]"
      ? [{ dataset: { cacheMode: "without" }, addEventListener(_, click) { toggleCache = click; } }] : [];
    render(currentData);
  `);
  await board.runTimer();
  assert.deepEqual(board.result().currentData.sync, dbSync);
  board.run("toggleCache()");
  assert.deepEqual(board.result().currentData.sync, dbSync);
});

test("completed source sync replaces old Requests snapshot with current events", async () => {
  const result = await poll(2, "idle");
  assert.deepEqual(result.renderedItems, [{ timestamp: "2026-10-23" }]);
  assert.equal(result.requestSnapshot, "new");
  assert.equal(result.requestPage, 1);
  assert.equal(result.requestsFetched, 1);
});

test("unchanged or running source sync preserves Requests pagination", async () => {
  for (const [generation, state] of [[1, "idle"], [2, "running"]]) {
    const result = await poll(generation, state);
    assert.equal(result.requestPage, 2);
    assert.equal(result.requestSnapshot, "old");
    assert.equal(result.requestsFetched, 0);
  }
});

test("a generation committed mid-sync refreshes Usage immediately", async () => {
  const sync = { state: "running" };
  const result = await poll(2, "running", {
    view: "usage",
    cachedUsage: { generation: 1, sessions: 3 },
    usage: [{ ...committedUsage, sync }]
  });
  assert.equal(result.usageFetched, 1);
  assert.deepEqual(result.renderedUsage, [3, 15]);
  assert.equal(result.currentData.sync.state, "running");
  assert.equal(result.requestSnapshot, "old");
  assert.equal(result.requestPage, 2);
  assert.equal(result.requestsFetched, 0);
});

test("the dashboard tracks active Unibase operations and clears them on completion", async () => {
  const board = dashboard({
    data: committedUsage,
    view: "usage",
    status: { generation: 2, source_sync: { state: "idle" }, operation: { state: "queued" }, fresh_at: freshAt }
  });
  board.run("scheduleSourceSyncPoll(currentData)");
  await board.runTimer();
  assert.equal(board.result().currentData.operation?.state, "queued");
  assert.equal(board.nextDelay(), 1000);

  await board.run("refresh()");
  assert.equal(board.result().currentData.operation?.state, "queued");

  board.run('status.operation = { state: "succeeded" }');
  await board.runTimer();
  assert.equal(board.result().currentData.operation, null);
  assert.equal(board.nextDelay(), 30000);
});

test("fresh usage disables Wrapped and starts one-second polling during a Unibase operation", async () => {
  const board = dashboard({
    data: null,
    view: "usage",
    usage: [{ ...committedUsage, operation: activeOperation }, { ...committedUsage, operation: null }]
  });

  await board.run("refresh()");

  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  assert.equal(board.nextDelay(), 1000);
  assert.equal(board.result().statusFetched, 0);

  await board.run("refresh()");

  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*>/);
  assert.doesNotMatch(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  assert.equal(board.nextDelay(), 30000);
});

test("manual refresh conflict keeps Wrapped disabled using the returned operation", async () => {
  const sourceSync = { state: "idle", completed_at: freshAt };
  const board = dashboard({
    data: committedUsage,
    view: "usage",
    refreshConflict: { error: "A Unibase operation is already running", source_sync: sourceSync, operation: activeOperation }
  });

  await board.run("refreshSourceChanges()");

  assert.deepEqual(board.result().currentData.sync, sourceSync);
  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  assert.equal(board.nextDelay(), 1000);
  assert.equal(board.result().statusFetched, 0);
});

test("error-only refresh conflict waits for Unibase status before releasing the Wrapped guard", async () => {
  let respondToStatus;
  const status = new Promise((resolve) => { respondToStatus = resolve; });
  const board = dashboard({
    data: committedUsage,
    view: "usage",
    status,
    refreshConflict: { error: "A Unibase operation is already running" }
  });
  const sourceSync = { state: "idle", completed_at: freshAt };

  const refreshing = board.run("refreshSourceChanges()");
  await new Promise(setImmediate);
  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  assert.equal(board.result().statusFetched, 1);

  respondToStatus({ generation: 2, source_sync: sourceSync, operation: activeOperation });
  await refreshing;

  assert.deepEqual(board.result().currentData.sync, sourceSync);
  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  assert.equal(board.nextDelay(), 1000);
});

for (const [failureName, failure] of [["a network error", new TypeError("Failed to fetch")], ["HTTP 503", 503]]) {
  test(`error-only refresh conflict keeps Wrapped disabled after ${failureName} until status recovers`, async () => {
    const board = dashboard({
      data: committedUsage,
      view: "usage",
      status: failure,
      refreshConflict: { error: "A Unibase operation is already running" }
    });

    const refreshError = await board.run("refreshSourceChanges()").catch((error) => error);

    assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
    assert.equal(board.nextDelay(), 1000);
    assert.equal(board.result().statusFetched, 1);
    assert.equal(refreshError, undefined);

    await board.runTimer();
    assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
    assert.equal(board.nextDelay(), 1000);

    board.run('status = { generation: 2, source_sync: { state: "idle" }, operation: null, fresh_at: data.fresh_at }');
    await board.runTimer();

    assert.equal(board.result().statusFetched, 3);
    assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*>/);
    assert.doesNotMatch(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
    assert.equal(board.nextDelay(), 30000);
  });
}

test("only a usage request started after the conflict can resolve unknown sync status", async () => {
  let respondToUsage;
  const earlierUsage = new Promise((resolve) => { respondToUsage = resolve; });
  const idleUsage = { ...committedUsage, operation: null };
  const board = dashboard({
    data: idleUsage,
    view: "usage",
    status: 503,
    usage: [earlierUsage, idleUsage],
    refreshConflict: { error: "A Unibase operation is already running" }
  });

  const loading = board.run("refresh()");
  const conflict = board.run("refreshSourceChanges()").catch((error) => error);
  await conflict;
  respondToUsage(idleUsage);
  await loading;

  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  assert.equal(board.nextDelay(), 1000);

  const reloading = board.run("refresh()");
  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  await reloading;

  assert.equal(board.result().statusFetched, 1);
  assert.match(board.app.innerHTML, /id="wrapped-trigger"[^>]*>/);
  assert.doesNotMatch(board.app.innerHTML, /id="wrapped-trigger"[^>]*\sdisabled\b/);
  assert.equal(board.nextDelay(), 30000);
});

test("a completed Unibase operation stays busy until its dashboard generation loads", async () => {
  const board = dashboard({
    data: { generation: 1, sync: { state: "idle" }, operation: { state: "running" }, fresh_at: freshAt, sessions: 3 },
    view: "usage",
    status: { generation: 2, source_sync: { state: "idle" }, operation: null, fresh_at: freshAt },
    usage: [503, committedUsage]
  });
  board.run("scheduleSourceSyncPoll(currentData)");
  await board.runTimer();
  assert.equal(board.result().currentData.operation?.state, "running");
  assert.equal(board.result().currentData.generation, 1);
  assert.equal(board.nextDelay(), 1000);

  await board.runTimer();
  assert.equal(board.result().currentData.generation, 2);
  await board.runTimer();
  assert.equal(board.result().currentData.operation, null);
  assert.equal(board.result().usageFetched, 2);
});

test("finishing the initial sync refreshes data even when the generation is unchanged", async () => {
  const data = { generation: 1, sync: { state: "running" }, fresh_at: null, sessions: 3 };
  const result = await poll(1, "idle", {
    data,
    view: "usage",
    cachedUsage: data,
    usage: [{ ...committedUsage, generation: 1 }]
  });
  assert.equal(result.usageFetched, 1);
  assert.deepEqual(result.renderedUsage, [15]);
  assert.equal(result.currentData.fresh_at, freshAt);
});

test("a newly completed scan clears pre-scan Usage cache without reloading fresh data", async () => {
  const completedAt = "2026-10-23T12:05:00Z";
  const data = { ...committedUsage, sync: { state: "idle", completed_at: freshAt } };
  const board = dashboard({
    data,
    view: "usage",
    status: { generation: 2, source_sync: { state: "idle", completed_at: completedAt }, fresh_at: freshAt },
    cachedUsage: { ...data, sessions: 9 }
  });
  board.run("scheduleSourceSyncPoll(currentData)");
  await board.runTimer();
  assert.equal(board.result().usageFetched, 0);
  assert.equal(board.result().currentData.sync.completed_at, completedAt);
  await board.run("refresh()");
  assert.deepEqual(board.result().renderedUsage, [15, 15]);
});

test("changing scope skips cached Usage from an older generation", async () => {
  const board = dashboard({
    data: committedUsage,
    view: "usage",
    cachedUsage: { generation: 1, sessions: 3 }
  });
  await board.run("refresh()");
  assert.deepEqual(board.result().renderedUsage, [15]);
});

test("cached usage cannot clear a known source sync before a fresh response arrives", async () => {
  const board = dashboard({
    data: { ...committedUsage, sync: { state: "running" } },
    view: "usage",
    cachedUsage: { ...committedUsage, sessions: 9 }
  });
  const loading = board.run("refresh()");
  assert.equal(isWrappedSyncing(board.result().currentData), true);

  await loading;
  assert.deepEqual(board.result().renderedUsage, [9, 15]);
  assert.equal(isWrappedSyncing(board.result().currentData), false);
});

const providerButtons = (html) => [...html.matchAll(/class="seg provider-option [^"]*"[^>]*data-provider="([^"]+)"/g)]
  .map(([, provider]) => provider);

test("the dashboard header shows only All and connected providers after a usage response", async () => {
  const board = dashboard({
    data: null, view: "usage", provider: "zcode",
    usage: [{ ...committedUsage, provider: "zcode", available_providers: ["codex", "zcode"] }]
  });
  await board.run("refresh()");
  assert.deepEqual(providerButtons(board.app.innerHTML), ["all", "codex", "zcode"]);
  assert.match(board.app.innerHTML, /data-provider="zcode" aria-pressed="true"/);
});

test("unknown fresh availability preserves the selected scope even when an older backend returned All", async () => {
  const board = dashboard({
    data: null, view: "usage", provider: "zcode",
    usage: [{ ...committedUsage, provider: "all" }]
  });
  board.run("syncUrl()");
  await board.run("refresh()");
  assert.equal(board.result().activeProvider, "zcode");
  assert.deepEqual(board.result().usageScopes, ["zcode"]);
  assert.equal(board.result().urls.length, 1);
  assert.match(board.result().urls[0], /provider=zcode/);
  assert.deepEqual(providerButtons(board.app.innerHTML), ["all", "codex", "claude", "opencode", "antigravity", "zcode", "cliproxy"]);
  assert.match(board.app.innerHTML, /data-provider="zcode" aria-pressed="true"/);
});

test("removing the selected CLIProxy source falls back to All and updates the header", async () => {
  const board = dashboard({
    data: null, view: "usage",
    usage: [
      { ...committedUsage, provider: "cliproxy", available_providers: ["cliproxy", "codex"] },
      { ...committedUsage, provider: "cliproxy", available_providers: ["codex"] },
      { ...committedUsage, provider: "all", available_providers: ["codex"] }
    ]
  });
  board.run('selectProvider(normalizeProvider("cliproxy"))');
  await board.run("refresh()");
  assert.deepEqual(providerButtons(board.app.innerHTML), ["all", "codex", "cliproxy"]);
  assert.match(board.app.innerHTML, /data-provider="cliproxy" aria-pressed="true"/);

  await board.run("refresh({ background: true })");
  const result = board.result();
  assert.deepEqual(result.usageScopes, ["cliproxy", "cliproxy", "all"]);
  assert.equal(result.activeProvider, "all");
  assert.match(result.urls.at(-1), /provider=all/);
  assert.deepEqual(providerButtons(board.app.innerHTML), ["all", "codex"]);
  assert.match(board.app.innerHTML, /data-provider="all" aria-pressed="true"/);
});

for (const background of [false, true]) {
  test(`${background ? "background refresh" : "initial load"} fetches All once after an authoritative provider removal`, async () => {
    let respondToSelected;
    const selected = new Promise((resolve) => { respondToSelected = resolve; });
    const board = dashboard({
      data: background ? { ...committedUsage, provider: "zcode", available_providers: ["zcode"] } : null,
      provider: "zcode", view: "usage",
      cachedUsage: { ...committedUsage, provider: "zcode", available_providers: [], sessions: 4 },
      usage: [selected, { ...committedUsage, provider: "all", available_providers: [], sessions: 40 }]
    });
    board.run("syncUrl()");
    const loading = board.run(`refresh({ background: ${background} })`);
    assert.equal(board.result().activeProvider, "zcode");
    assert.deepEqual(board.result().usageScopes, ["zcode"]);
    assert.equal(board.result().urls.length, 1);

    respondToSelected({ ...committedUsage, provider: "zcode", available_providers: [], sessions: 7 });
    await loading;

    const result = board.result();
    assert.deepEqual(result.usageScopes, ["zcode", "all"]);
    assert.deepEqual(result.renderedUsage, [4, 40]);
    assert.equal(result.currentData.provider, "all");
    assert.equal(result.activeProvider, "all");
    assert.equal(result.urls.length, 2);
    assert.match(result.urls[1], /provider=all/);
    assert.equal(result.requestPage, 1);
    assert.equal(result.requestSnapshot, null);
    assert.equal(result.dailyUsagePage, 1);
    assert.equal(result.modelUsagePage, 1);
    assert.deepEqual(result.expandedModels, []);
    assert.deepEqual(providerButtons(board.app.innerHTML), ["all"]);
  });
}

test("a failed All fallback reports the error without retrying the scope switch", async () => {
  const board = dashboard({
    data: null, provider: "zcode", view: "usage",
    usage: [{ ...committedUsage, provider: "zcode", available_providers: [] }, 503]
  });
  const loading = board.run("refresh()");
  await new Promise(setImmediate);
  assert.deepEqual(board.result().usageScopes, ["zcode", "all"]);
  assert.equal(board.nextDelay(), undefined);
  await loading;
  assert.match(board.app.innerHTML, /MeterMesh · ALL[\s\S]*HTTP 503/);
  assert.deepEqual(board.result().renderedUsage, []);
});

test("a late availability response for an aborted request cannot move the new selection to All", async () => {
  let respondToFirst;
  const first = new Promise((resolve) => { respondToFirst = resolve; });
  const board = dashboard({
    data: null, provider: "zcode", view: "usage",
    usage: [first, { ...committedUsage, provider: "codex", available_providers: ["codex", "zcode"] }]
  });
  const loading = board.run("refresh()");
  await board.run('activeProvider = "codex"; syncUrl(); refresh()');
  respondToFirst({ ...committedUsage, provider: "zcode", available_providers: [], sessions: 7 });
  await loading;
  assert.deepEqual(board.result().usageScopes, ["zcode", "codex"]);
  assert.deepEqual(board.result().renderedUsage, [15]);
  assert.equal(board.result().activeProvider, "codex");
  assert.equal(board.result().currentData.provider, "codex");
});

test("a pending Settings response completing during fallback to All defers render until All resolves", async () => {
  let respondToSettings;
  let respondToAll;
  const pendingSettings = new Promise((resolve) => { respondToSettings = resolve; });
  const pendingAll = new Promise((resolve) => { respondToAll = resolve; });
  const board = dashboard({
    data: { ...committedUsage, provider: "zcode" },
    provider: "zcode",
    view: "usage",
    usage: [{ ...committedUsage, provider: "zcode", available_providers: ["codex"] }, pendingAll],
    settings: pendingSettings
  });

  const opening = board.run("openSettings()");
  const refreshing = board.run("refresh()");
  await new Promise(setImmediate);
  assert.equal(board.result().currentData, null);
  assert.deepEqual(board.result().usageScopes, ["zcode", "all"]);

  respondToSettings({ revision: 3, unibase: { current_operation: activeOperation } });
  await opening;
  assert.equal(board.result().currentData, null);
  assert.equal(board.result().settingsLoading, false);
  assert.equal(board.result().settingsData.revision, 3);
  assert.equal(board.result().settingsError, null);
  assert.deepEqual(board.result().renderedUsage, [15]);

  respondToAll({ ...committedUsage, provider: "all", available_providers: ["codex"], sessions: 42 });
  await refreshing;
  assert.equal(board.result().currentData.provider, "all");
  assert.equal(board.result().currentData.operation.operation_id, activeOperation.operation_id);
  assert.deepEqual(board.result().renderedUsage, [15, 42]);
});

test("initial load retries transient network and HTTP errors and shows startup status", async () => {
  const board = dashboard({
    data: null,
    view: "usage",
    usage: [new TypeError("Failed to fetch"), 503, committedUsage]
  });
  const loading = board.run("refresh()");
  for (let attempt = 0; attempt < 2; attempt++) {
    await new Promise(setImmediate);
    assert.match(board.app.innerHTML, /aria-live="polite"[\s\S]*MeterMesh is starting up…/);
    assert.equal(board.nextDelay(), 1000);
    await board.runTimer();
  }
  await loading;
  assert.equal(board.result().usageFetched, 3);
  assert.deepEqual(board.result().renderedUsage, [15]);
});

test("initial load reports a permanent HTTP error without retrying", async () => {
  const board = dashboard({ data: null, view: "usage", usage: [404] });
  await board.run("refresh()");
  assert.match(board.app.innerHTML, /Could not load committed Unibase data.*HTTP 404/);
  assert.equal(board.result().usageFetched, 1);
  assert.equal(board.nextDelay(), undefined);
});

test("the launcher opens the browser only after both services accept connections", async () => {
  const launcher = readFileSync(new URL("../dev.mjs", import.meta.url), "utf8").replace(/^import .*;\n/gm, "");
  const events = [];
  let apiReady = false;
  await vm.runInNewContext(`(async () => {\n${launcher}\n})()`, {
    AbortController,
    setTimeout, clearTimeout,
    process: { platform: "darwin", on() {} },
    resolvePythonCommand: () => "python3",
    spawn(command) {
      events.push(command);
      return Object.assign(new EventEmitter(), { unref() {} });
    },
    net: {
      createServer() {
        return Object.assign(new EventEmitter(), {
          listen() { this.emit("listening"); },
          close(callback) { callback(); }
        });
      },
      createConnection({ port }) {
        const socket = Object.assign(new EventEmitter(), { destroy() {}, setTimeout() {} });
        const ready = port === 8765 || apiReady;
        events.push(`${port}:${ready ? "ready" : "starting"}`);
        queueMicrotask(() => socket.emit(ready ? "connect" : "error", new Error("ECONNREFUSED")));
        return socket;
      }
    },
    async delay(ms) {
      assert.equal(ms, 150);
      apiReady = true;
    }
  });
  assert.deepEqual(events, [
    "python3", "npm", "8765:ready", "8766:starting", "8765:ready", "8766:ready", "open"
  ]);
});
