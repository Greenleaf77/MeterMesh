import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { providerOptions } from "../src/provider-state.js";

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");

function slice(from, to) {
  const start = source.indexOf(from);
  assert.notEqual(start, -1, `Missing ${from}`);
  const end = source.indexOf(to, start + from.length);
  assert.notEqual(end, -1, `Missing ${to}`);
  return source.slice(start, end);
}

const formatters = () => ({
  full: (value) => String(value ?? 0),
  formatMegabytes: (bytes) => `${bytes / 1048576} MB`,
  formatTimestamp: (value, fallback) => value || fallback,
  icon: () => ""
});

function renderSettings(tab, localArchives, panel = {}) {
  const settings = slice("function renderSourceGroup(", "async function openSettings(");
  const escape = slice("function escapeHtml(", "function buildQuery(");
  return vm.runInNewContext(`${escape}${settings}renderSettingsDialog()`, {
    ...formatters(), providerOptions, settingsOpen: true, settingsActiveTab: tab,
    settingsData: { sources: {}, unibase: { counts: {} }, local_archives: localArchives },
    settingsDraft: { sources: [], non_working_weekdays: [] }, settingsLoading: false,
    settingsError: null, settingsApplyPending: false, settingsApplied: false,
    historicalRatesSyncPending: false, resetConfirmOpen: false, weekdayOptions: [],
    settingsIsDirty: () => false,
    archivePanel: { inventory: null, before: "", pending: null, error: "", notice: "", ...panel }
  });
}

test("General has one Archives summary inside Local sources", () => {
  const html = renderSettings("general", { enabled_count: 2, total_count: 3, total_bytes: 2097152, archive_only_events: 7 });
  const section = html.match(/<h3>Local sources<\/h3>[\s\S]*?<\/section>/)?.[0];
  assert.match(section, /Archives[\s\S]*2 enabled · 2 MB · 7 archive-only events[\s\S]*>Manage<\/button>/);
  assert.doesNotMatch(html, /Create &amp; verify/);
  assert.match(renderSettings("general", { total_count: 0 }), /No snapshots yet/);
});

test("Archive management renders controls, distinct checks and exact supersession", () => {
  const text = 'x"><img src=x onerror=alert(1)>';
  const inventory = { archives: [
    { archive_id: text, enabled: true, verification: "events_verified", byte_size: 1048576, variant_count: 7,
      unique_event_count: 0, superseded: false, codex_covered_file_count: 1,
      created_at: "2025-01-01", verified_at: "2025-01-02", integrity_verified_at: "2025-01-03", error: text },
    { archive_id: "replacement", enabled: false, verification: "integrity_verified", superseded: true, unique_event_count: 2 },
    { archive_id: "orphan", enabled: false, verification: "recoverable_orphan" }
  ] };
  const html = renderSettings("archives", {}, { inventory });
  assert.match(html, /<h2[^>]*>Local Archives<\/h2>/);
  assert.match(html, />Back<\/button>/);
  assert.match(html, /Before date[\s\S]*YYYY-MM-DD[\s\S]*Create &amp; verify/);
  assert.match(html, /Verified for MeterMesh usage statistics only/);
  const [enabled, disabled, orphan] = [...html.matchAll(/<article[^>]*data-archive-id[\s\S]*?<\/article>/g)].map(([row]) => row);
  assert.match(enabled, /Events verified[\s\S]*2025-01-01|2025-01-01[\s\S]*Events verified/);
  assert.match(enabled, /Verified[\s\S]*2025-01-02[\s\S]*Integrity check[\s\S]*2025-01-03/);
  assert.match(enabled, /Disable[\s\S]*Verify[\s\S]*Retire Codex/);
  assert.doesNotMatch(enabled, /Superseded|>Delete<\/button>/);
  assert.match(disabled, /Integrity verified[\s\S]*Superseded[\s\S]*2 unique events/);
  assert.match(disabled, /Enable[\s\S]*Delete/);
  assert.match(orphan, /Orphan/);
  assert.doesNotMatch(html, /<img/);
  assert.match(html, /&lt;img/);
});

test("Disable confirmation depends on projection parity and unique event count", () => {
  const helper = slice("function archiveActionConfirmation(", "function renderSettingsDialog(");
  const confirm = (action, archive) =>
    vm.runInNewContext(`${helper}archiveActionConfirmation(action, archive)`, { ...formatters(), action, archive });
  assert.equal(confirm("toggle", { enabled: true, superseded: true, unique_event_count: 0 }), "");
  assert.match(confirm("toggle", { enabled: true, superseded: false, unique_event_count: 0 }), /projection/i);
  assert.match(confirm("toggle", { enabled: true, superseded: true, unique_event_count: 7 }), /7 archive-only events/i);
  assert.equal(confirm("toggle", { enabled: false }), "");
  assert.match(confirm("delete", { enabled: false }), /permanent/i);
  assert.match(confirm("retire-codex", { enabled: true }), /Reset.*deleted verified Codex rollouts/i);
});

test("Canceling Disable or Delete leaves the archive untouched", async () => {
  const confirmation = slice("function archiveActionConfirmation(", "function renderSettingsDialog(");
  const action = slice("async function mutateArchive(", "async function refreshArchiveViews(");
  const archivePanel = { inventory: { busy: false }, pending: null };
  const prompts = [];
  const posts = [];
  let accept = false;
  let refreshes = 0;
  const context = vm.createContext({
    ...formatters(), archivePanel, settingsOpen: true,
    window: { confirm: (message) => { prompts.push(message); return accept; } },
    fetch: async (url, init) => {
      posts.push({ url, body: JSON.parse(init.body) });
      return { ok: true, json: async () => ({ retired_files_without_coverage: 0 }) };
    },
    renderSettingsUpdate() {},
    refreshArchiveViews: async () => { refreshes++; }
  });
  vm.runInContext(`${confirmation}${action}`, context);
  await vm.runInContext('mutateArchive("toggle", { archive_id: "a", enabled: true, superseded: false })', context);
  await vm.runInContext('mutateArchive("delete", { archive_id: "a", enabled: false })', context);
  assert.equal(prompts.length, 2);
  assert.deepEqual(posts, []);
  accept = true;
  await vm.runInContext('mutateArchive("delete", { archive_id: "a", enabled: true })', context);
  assert.deepEqual(posts, []);
  await vm.runInContext('mutateArchive("toggle", { archive_id: "a", enabled: true, superseded: true, unique_event_count: 0 })', context);
  await vm.runInContext('mutateArchive("delete", { archive_id: "a", enabled: false })', context);
  assert.equal(prompts.length, 3);
  assert.deepEqual(posts, [
    { url: "/api/archives/toggle", body: { archive_id: "a", enabled: false } },
    { url: "/api/archives/delete", body: { archive_id: "a" } }
  ]);
  assert.equal(refreshes, 2);
});

test("Running snapshot creation shows live status and disables mutations", () => {
  const html = renderSettings("archives", {}, {
    inventory: { archives: [{ archive_id: "a", enabled: true, verification: "events_verified" }] },
    operation: { kind: "archive_create", state: "running" }
  });
  assert.match(html, /id="archive-create"[^>]*disabled/);
  assert.match(html, /id="archive-toggle-a"[^>]*disabled/);
  assert.match(html, /<progress aria-label="Archive creation progress"><\/progress>/);
  assert.match(html, /Creating and verifying snapshot/);
});

test("Archive polling refreshes the dashboard and inventory after Settings closes", async () => {
  const polling = slice("async function refreshArchiveViews(", "async function ensureDiagnostics(");
  const archivePanel = { before: "2025-01-01", operation: { kind: "archive_create", state: "running" } };
  const requests = [];
  const updates = [];
  let nextPoll;
  const context = vm.createContext({
    ...formatters(), archivePanel, settingsOpen: false, operationPollTimer: "settings-poll",
    activeProvider: "codex", URLSearchParams,
    fetch: async (url) => {
      requests.push(url);
      return {
        ok: true,
        json: async () => ({
          operation: requests.length === 1 ? archivePanel.operation : {
            kind: "archive_create", state: "succeeded",
            result: { restored_events: 7, byte_size: 1048576, file_verified_for_retirement: 2, excluded_live_files: 1 }
          }
        })
      };
    },
    window: { setTimeout: (callback) => { nextPoll = callback; return "archive-poll"; } },
    invalidateDashboardCaches: () => { updates.push("invalidate"); },
    loadArchiveInventory: async () => { updates.push("inventory"); },
    refresh: async ({ background }) => { updates.push(background ? "background dashboard" : "dashboard"); }
  });
  await vm.runInContext(`${polling}pollOperation("a", true)`, context);
  assert.deepEqual(updates, []);
  assert.equal(context.operationPollTimer, "settings-poll");
  await nextPoll();
  assert.deepEqual(requests, Array(2).fill("/api/unibase/status?operation_id=a&provider=codex"));
  assert.deepEqual(updates, ["invalidate", "inventory", "background dashboard"]);
  assert.equal(archivePanel.before, "");
  assert.match(archivePanel.notice, /7 restored events.*2 files verified for retirement.*1 live files excluded/);
});

test("Data Health hides the archive card when empty and escapes archive warnings", () => {
  const health = slice("function renderDataHealth(", "function renderDiagnosticsLoading(");
  const escape = slice("function escapeHtml(", "function buildQuery(");
  const render = (diagnostics, host = "local") =>
    vm.runInNewContext(`${escape}${health}renderDataHealth(diagnostics, { host, available_providers: [] })`, {
      ...formatters(), providerOptions, host, diagnostics: { summary: {}, ...diagnostics }, compactNumber: String
    });
  assert.doesNotMatch(render({ local_archives: { total_count: 0, error_count: 0 } }), /Local archives/);
  assert.match(render({ local_archives: { total_count: 2, enabled_count: 1, archive_only_events: 42 } }), /Local archives[\s\S]*42 archive-only events/);
  const errors = render({ local_archives: { error_count: 1, error: "<script>leak</script>" } });
  assert.match(errors, /Local archives[\s\S]*&lt;script&gt;leak&lt;\/script&gt;/);
  assert.doesNotMatch(errors, /<script>/);
  assert.match(render({ archive_frozen_estimate_conflicts: [{ count: 3 }] }), /Local archives[\s\S]*3 frozen estimate conflicts/);
  assert.doesNotMatch(render({ local_archives: { total_count: 1 } }, "remote"), /Local archives/);
  // Archive catalog errors must degrade overall Data Health status from Healthy to Needs attention.
  const degraded = render({
    local_archives: { error_count: 1, error: "Could not read the local archive catalog." },
    sources: [{ source_id: "s1", provider: "codex", kind: "live", enabled: true, discovery_status: "ready" }]
  });
  assert.match(degraded, /health-overview-bad[\s\S]*Needs attention[\s\S]*Could not read the local archive catalog\./);
});

test("Archive polling stops retrying on error once Settings is closed and reconciles on reopen", async () => {
  const manager = slice("function watchArchiveOperation(", "async function ensureDiagnostics(");
  const confirmation = slice("function archiveActionConfirmation(", "function renderSettingsDialog(");
  const archivePanel = {
    inventory: null, before: "", pending: null,
    operation: { operation_id: "op-err", kind: "archive_create", state: "running" },
    error: "", notice: "", controller: null, reloadTimer: null, pollTimer: null, polling: true
  };
  let scheduled = 0;
  let mode = "fail-status";
  const posts = [];
  const statusCalls = [];
  const context = vm.createContext({
    ...formatters(), archivePanel, settingsOpen: false, settingsActiveTab: "archives",
    settingsData: { unibase: { current_operation: archivePanel.operation }, local_archives: null },
    operationPollTimer: null, activeProvider: "all", URLSearchParams, AbortController,
    window: {
      setTimeout: () => { scheduled += 1; return scheduled; },
      clearTimeout: () => {},
      confirm: () => true
    },
    fetch: async (url, init = {}) => {
      if (url.startsWith("/api/unibase/status")) {
        statusCalls.push(url);
        if (mode === "fail-status") throw new Error("Network unavailable");
        return {
          ok: true,
          json: async () => ({ operation: { operation_id: "op-err", kind: "archive_create", state: "running" } })
        };
      }
      if (url === "/api/archives") {
        if (mode === "still-running") {
          return {
            ok: true,
            json: async () => ({
              busy: true, archives: [], enabled_count: 1, total_count: 1,
              active_operation: { operation_id: "op-err", kind: "archive_create", state: "running" }
            })
          };
        }
        return {
          ok: true,
          json: async () => ({
            busy: false, active_operation: null, enabled_count: 1, total_count: 1,
            archives: [{ archive_id: "a", enabled: true, superseded: true, unique_event_count: 0 }]
          })
        };
      }
      posts.push({ url, body: JSON.parse(init.body) });
      return { ok: true, json: async () => ({ retired_files_without_coverage: 0 }) };
    },
    renderSettingsUpdate: () => {},
    invalidateDashboardCaches: () => {},
    refresh: async () => {}
  });
  vm.runInContext(`${confirmation}${manager}`, context);
  // 1) Network error while Settings is closed stops polling and clears stale lock.
  await vm.runInContext('pollOperation("op-err", true)', context);
  assert.equal(scheduled, 0);
  assert.equal(archivePanel.pollTimer, null);
  assert.equal(archivePanel.polling, false);
  assert.equal(archivePanel.operation, null);

  // 2) Reopening Settings while operation is still running on server resumes polling.
  context.settingsOpen = true;
  mode = "still-running";
  await vm.runInContext("loadArchiveInventory()", context);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(archivePanel.operation?.operation_id, "op-err");
  assert.equal(archivePanel.polling, true);
  assert.equal(statusCalls.length, 2);
  assert.equal(scheduled, 1);

  // 3) Reopening/reloading when server reports busy:false & active_operation:null clears operation and unblocks mutations.
  archivePanel.operation = { operation_id: "op-err", kind: "archive_create", state: "running" };
  archivePanel.polling = false;
  mode = "idle";
  await vm.runInContext("loadArchiveInventory()", context);
  assert.equal(archivePanel.operation, null);
  assert.equal(archivePanel.polling, false);
  await vm.runInContext('mutateArchive("toggle", { archive_id: "a", enabled: true, superseded: true, unique_event_count: 0 })', context);
  assert.deepEqual(posts, [{ url: "/api/archives/toggle", body: { archive_id: "a", enabled: false } }]);
});

test("Late running status response from an older poll cycle is ignored after /api/archives reports idle", async () => {
  const manager = slice("function watchArchiveOperation(", "async function ensureDiagnostics(");
  const archivePanel = {
    inventory: null, before: "", pending: null, operation: null, error: "", notice: "",
    controller: null, reloadTimer: null, pollTimer: null, polling: false, pollVersion: 0
  };
  let resolveLateStatus;
  let timers = 0;
  const context = vm.createContext({
    ...formatters(), archivePanel, settingsOpen: true, settingsActiveTab: "archives",
    settingsData: { unibase: { current_operation: null }, local_archives: null },
    operationPollTimer: null, activeProvider: "all", URLSearchParams, AbortController,
    window: {
      setTimeout: () => { timers += 1; return timers; },
      clearTimeout: () => {}
    },
    fetch: async (url) => {
      if (url.startsWith("/api/unibase/status")) {
        return new Promise((resolve) => { resolveLateStatus = resolve; });
      }
      return {
        ok: true,
        json: async () => ({
          busy: false, active_operation: null, enabled_count: 1, total_count: 1,
          archives: [{ archive_id: "a", enabled: true, superseded: true, unique_event_count: 0 }]
        })
      };
    },
    renderSettingsUpdate: () => {},
    invalidateDashboardCaches: () => {},
    refresh: async () => {}
  });
  vm.runInContext(manager, context);
  // Start polling op-1; status request stays in-flight.
  vm.runInContext('watchArchiveOperation({ operation_id: "op-1", kind: "archive_create", state: "running" })', context);
  assert.equal(archivePanel.operation?.operation_id, "op-1");
  // Server inventory returns idle while the old status fetch is still in-flight.
  await vm.runInContext("loadArchiveInventory()", context);
  assert.equal(archivePanel.operation, null);
  assert.equal(archivePanel.polling, false);
  // Now the stale in-flight status response arrives claiming "running".
  resolveLateStatus({
    ok: true,
    json: async () => ({ operation: { operation_id: "op-1", kind: "archive_create", state: "running" } })
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(archivePanel.operation, null);
  assert.equal(archivePanel.polling, false);
  assert.equal(archivePanel.pollTimer, null);
  assert.equal(timers, 0);
});

test("Vite proxy preserves incoming Host header so browser POSTs pass same-origin checks", async () => {
  const config = (await import("../vite.config.mjs")).default;
  assert.equal(config.server.proxy["/api"].changeOrigin, false);
  assert.equal(typeof config.server.proxy["/api"].configure, "function");
  let setHost = null;
  let registered = null;
  config.server.proxy["/api"].configure({
    on(event, fn) { if (event === "proxyReq") registered = fn; }
  });
  assert.equal(typeof registered, "function");
  registered(
    { setHeader(name, value) { if (name === "host") setHost = value; } },
    { headers: { host: "127.0.0.1:8765" } }
  );
  assert.equal(setHost, "127.0.0.1:8765");
});
