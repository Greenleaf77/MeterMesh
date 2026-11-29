import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");

function productionFunction(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, "m"));
  assert.notEqual(start, -1, `Missing function ${name}`);
  return source.slice(start, source.indexOf("\n}", start) + 2);
}

const freshAt = "2026-10-23T12:00:00Z";
const committedUsage = { generation: 2, sync: { state: "idle" }, fresh_at: freshAt, sessions: 15 };

function dashboard({
  data = { generation: 1, sync: { state: "idle" }, fresh_at: null, sessions: 3 },
  view = "requests",
  status = { generation: 1, source_sync: { state: "idle" }, fresh_at: null },
  usage = [committedUsage],
  cachedUsage
} = {}) {
  const timers = new Map();
  let timerId = 0;
  const app = { innerHTML: "" };
  const context = vm.createContext({
    AbortController, URLSearchParams, TypeError,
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
    document: { documentElement: { classList: { add() {}, remove() {} } } },
    app, data, view, status, usage: [...usage], cachedUsage,
    providerOptions: [{ value: "all", label: "ALL" }],
    full: String, escapeHtml: String
  });
  vm.runInContext(`
    let sourceSyncPollTimer = null;
    let currentData = data;
    let activeProvider = "all", activeTableView = view, activeRange = "30d", activeChartRange = "30d";
    let customRangePending, customRangeOpen, chartCustomRangePending, chartCustomRangeOpen;
    let usageController = null, usageLoadTimer = null;
    let requestSnapshot = "old", requestPage = 2;
    let requestsPayload = { snapshot: "old", items: [{ timestamp: "2026-10-01" }] };
    let requestsController = null, requestsError = null;
    const usageCache = new Map(), diagnosticsCache = new Map(), diagnosticsErrors = new Map();
    if (cachedUsage) usageCache.set(activeRange, cachedUsage);
    const requestChildrenControllers = new Map(), requestChildrenErrors = new Map();
    const requestChildrenLoading = new Set(), expandedRequestGroups = new Set();
    let renderedItems = requestsPayload.items, requestsFetched = 0, usageFetched = 0;
    const renderedUsage = [];
    function updateTableView() { renderedItems = requestsPayload?.items || []; }
    function requestsParams() {
      const params = new URLSearchParams({page: String(requestPage)});
      if (requestSnapshot) params.set("snapshot", requestSnapshot);
      return params;
    }
    function syncUrl() {}
    function buildQuery(range) { return range; }
    function cancelDiagnosticsRequest() {}
    function diagnosticsKey(data) { return data.range; }
    function saveActiveChartState() {}
    function render(data) {
      currentData = data;
      renderedUsage.push(data.sessions);
      if (activeTableView === "requests") ensureRequests(data);
      scheduleSourceSyncPoll(data);
    }
    async function fetch(url) {
      if (url.startsWith("/api/unibase/status")) {
        return { ok: true, json: async () => status };
      }
      if (url.startsWith("/data.json")) {
        usageFetched++;
        const next = usage.shift();
        if (next instanceof TypeError) throw next;
        if (typeof next === "number") return { ok: false, status: next };
        return { ok: true, json: async () => next };
      }
      requestsFetched++;
      if (new URLSearchParams(url.split("?")[1]).has("snapshot")) throw new Error("Old snapshot reused");
      return { ok: true, json: async () => ({
        snapshot: "new", page: 1, items: [{ timestamp: "2026-10-23" }]
      }) };
    }
  ` + ["invalidateRequests", "invalidateDashboardCaches", "ensureRequests", "scheduleSourceSyncPoll", "load", "refresh"]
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
      currentData, renderedItems, renderedUsage, requestPage, requestsFetched, requestSnapshot, usageFetched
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
  assert.deepEqual(result.renderedUsage, [15]);
  assert.equal(result.currentData.sync.state, "running");
  assert.equal(result.requestSnapshot, "old");
  assert.equal(result.requestPage, 2);
  assert.equal(result.requestsFetched, 0);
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
