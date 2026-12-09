import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { providerOptions } from "../src/provider-state.js";

const styles = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");
const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");

test("Unibase operation progress wraps within the settings section", () => {
  assert.match(styles, /\.unibase-settings\s*\{[^}]*flex-wrap:\s*wrap/s);
  assert.match(styles, /\.operation-progress\s*\{[^}]*min-width:\s*0/s);
  assert.match(styles, /\.operation-progress progress\s*\{[^}]*max-width:\s*100%/s);
  assert.match(styles, /\.operation-progress code\s*\{[^}]*overflow-wrap:\s*anywhere/s);
});

test("Reset describes the usage rebuild and conditional retention of estimates and tariffs", () => {
  const renderer = source.slice(source.indexOf("function renderSourceGroup("), source.indexOf("async function openSettings("));
  const html = vm.runInNewContext(`${renderer}renderSettingsDialog()`, {
    providerOptions, settingsOpen: true, settingsActiveTab: "general",
    settingsData: { sources: {}, unibase: { counts: {} } },
    settingsDraft: { sources: [], non_working_weekdays: [] },
    settingsLoading: false, settingsError: null, settingsApplyPending: false, settingsApplied: false,
    historicalRatesSyncPending: false, settingsIsDirty: () => false,
    resetConfirmOpen: true, resetConfirmation: "", weekdayOptions: [], escapeHtml: String, full: String
  });
  const maintenance = html.match(/id="reset-unibase"[^>]*>Reset<\/button><small>([^<]+)<\/small>/)?.[1];
  const confirmation = html.match(/id="reset-confirm-title">Reset Unibase\?<\/h2>\s*<p>([^<]+)<\/p>/)?.[1];
  assert.deepEqual([maintenance, confirmation], [
    "Replace usage data with a clean rebuild from enabled sources.",
    "Rebuilds usage from enabled sources. Provider files are untouched. When a local archive is enabled, saved historical estimates and tariffs are retained."
  ]);
});

test("operation polling preserves stable Settings controls and respects closure", () => {
  assert.match(source, /id="settings-close"/);
  assert.match(source, /id="settings-cancel"/);
  assert.match(source, /if \(!settingsOpen\) return;/);
  assert.match(source, /if \(settingsOpen\) await openSettings\(\);/);
});

test("Settings Apply is single-flight and visibly pending", () => {
  assert.match(source, /if \(settingsApplyPending \|\| !settingsIsDirty\(\)\) return;/);
  assert.match(source, /settingsApplyPending = true;[\s\S]*renderSettingsUpdate\(\);[\s\S]*fetch\("\/api\/settings"/);
  assert.match(source, /settingsApplyPending \? '<span class="settings-apply-spinner"/);
  assert.match(source, /settingsApplied && !dirty \? "Applied" : "Apply"/);
  assert.match(source, /await refresh\(\);[\s\S]*settingsApplyPending = false;[\s\S]*closeSettings\(\);/);
  assert.match(styles, /\.settings-apply-spinner\s*\{[^}]*animation:\s*settings-apply-spin/s);
});

test("header refresh is described as an incremental change check", () => {
  assert.match(source, /async function refreshSourceChanges\(\)/);
  assert.match(source, /aria-label="Check for source changes"/);
  assert.match(source, /response\.status === 409[\s\S]*conflict\.source_sync/);
  assert.doesNotMatch(source, /Refresh all sources/);
});

test("Settings uses General and Models tabs", () => {
  assert.match(source, /data-settings-tab="general"[^>]*>General</);
  assert.match(source, /data-settings-tab="models"[^>]*>Models</);
  assert.match(source, /settingsActiveTab === "general"/);
  assert.match(source, /\["gpt", "claude", "gemini", "others"\]\.map\(\(group\) => renderModelGroup/);
  assert.match(source, /gemini: \{ label: "Gemini", description: "Google and Antigravity", provider: "antigravity" \}/);
});

test("General exposes All-provider model merging", () => {
  assert.match(source, /id="settings-merge-models"/);
  assert.match(source, /Merge matching models in "All" mode/);
  assert.match(source, /Combines the same model name across Codex, Claude, OpenCode, Antigravity, ZCode, and CLIProxy/);
  assert.match(source, /merge_models_across_providers/);
});

test("Exclude CLIProxy from All is opt-in and passes through the Settings draft", () => {
  const renderer = source.slice(source.indexOf("function settingsIsDirty("), source.indexOf("async function openSettings("));
  const context = vm.createContext({
    providerOptions, settingsOpen: true, settingsActiveTab: "general",
    settingsData: { sources: {}, models: {}, non_working_weekdays: [], unibase: { counts: {} } },
    settingsLoading: false, settingsError: null, settingsApplyPending: false, settingsApplied: false,
    historicalRatesSyncPending: false, resetConfirmOpen: false, weekdayOptions: [], escapeHtml: String, full: String
  });
  vm.runInContext(`${renderer}let settingsDraft = settingsDraftFromData(settingsData);`, context);
  const html = () => vm.runInContext("renderSettingsDialog()", context);
  assert.match(html(), /settings-merge-models[\s\S]*?id="settings-exclude-cliproxy" type="checkbox"\s*>/);
  assert.match(html(), /Exclude CLIProxy from All/);
  assert.equal(vm.runInContext("settingsIsDirty()", context), false);
  const binding = source.match(/settingsDialog\.querySelector\("#settings-exclude-cliproxy"\)\?\.addEventListener\("change", (\(event\) => \{[\s\S]*?\})\);/)?.[1];
  assert.ok(binding);
  context.syncDirtyControls = () => {};
  vm.runInContext(`(${binding})({ target: { checked: true } })`, context);
  assert.match(html(), /id="settings-exclude-cliproxy" type="checkbox" checked/);
  assert.equal(vm.runInContext("settingsIsDirty()", context), true);
  assert.match(source, /JSON\.stringify\(\{ revision: settingsData\.revision, \.\.\.settingsDraft \}\)/);
});

test("General exposes configurable non-working weekdays", () => {
  assert.match(source, /Non-working days/);
  assert.match(source, /data-non-working-weekday/);
  assert.match(source, /non_working_weekdays/);
  assert.match(styles, /\.weekday-chips/);
  assert.match(source, /reportValidity\(\);\s*input\.setCustomValidity\(""\);\s*return;/);
});

test("source choices are compact wrapping rows without horizontal scrolling", () => {
  assert.match(styles, /\.settings-dialog,[\s\S]*overflow-x:\s*hidden/);
  assert.match(styles, /\.settings-source-groups\s*\{[^}]*grid-template-columns:\s*1fr/s);
  assert.match(styles, /\.settings-source-group\s*\{[^}]*grid-template-columns:\s*92px minmax\(0, 1fr\)/s);
  assert.match(styles, /\.settings-source-list\s*\{[^}]*flex-wrap:\s*wrap/s);
});

test("General lists all six source groups, including an uninstalled CLIProxy source", () => {
  const renderer = source.slice(source.indexOf("function renderSourceGroup("), source.indexOf("async function openSettings("));
  const html = vm.runInNewContext(`${renderer}renderSettingsDialog()`, {
    providerOptions, settingsOpen: true, settingsActiveTab: "general",
    settingsData: {
      sources: { cliproxy: [{ source_id: "cliproxy-live", label: "Live CLIProxy", original: true, status: "not_installed" }] },
      historical_pricing: {
        enabled: false, env_override: false, seed_covered_through: "2026-12-08",
        frozen_events: 17, last_sync_error: "GitHub rate limit"
      },
      unibase: { counts: {} }
    },
    settingsDraft: { sources: [], non_working_weekdays: [] },
    settingsLoading: false, settingsError: null, settingsApplyPending: false, settingsApplied: false,
    historicalRatesSyncPending: false,
    resetConfirmOpen: false, weekdayOptions: [], settingsIsDirty: () => false,
    escapeHtml: String, full: String, formatMegabytes: String
  });
  assert.deepEqual(
    [...html.matchAll(/class="settings-source-group">\s*<h3>([^<]+)/g)].map(([, label]) => label),
    ["CODEX", "CLAUDE", "OPENCODE", "ANTIGRAVITY", "ZCODE", "CLIPROXY"]
  );
  assert.match(html, /<h3>Local sources<\/h3>/);
  assert.match(html, /id="settings-merge-models"[\s\S]*id="settings-historical-pricing"[^>]*\bdisabled[\s\S]*Non-working days/);
  assert.match(html, /2026-12\) and saves estimates locally · 17 frozen · Overridden by METERMESH_FREEZE_ESTIMATES · GitHub rate limit/);
  assert.match(html, /id="sync-historical-rates"[^>]*>Sync rates<\/button>/);
  assert.match(source, /fetch\("\/api\/pricing\/historical\/sync",\s*\{\s*method: "POST"/);
  assert.doesNotMatch(html, /<h3>Remote hosts<\/h3>/);
  assert.match(html, /Live CLIProxy[\s\S]*class="source-status status-not_installed">Not installed/);
});

test("General renders read-only Remote hosts section with cached peers, uncached peers, forgotten hosts, and HTML escaping", () => {
  const renderer = source.slice(source.indexOf("function renderSourceGroup("), source.indexOf("async function openSettings("));
  const escapeHtml = (value) => String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
  const html = vm.runInNewContext(`${renderer}renderSettingsDialog()`, {
    providerOptions, settingsOpen: true, settingsActiveTab: "general",
    settingsData: {
      sources: { cliproxy: [{ source_id: "cliproxy-live", label: "Live CLIProxy", original: true, status: "not_installed" }] },
      remote_hosts: [
        {
          host_id: "aruba-it",
          display_name: 'VPS <CLIProxy>',
          transport: "http",
          providers: ["cliproxy"],
          event_count: 9582,
          status: "ready",
          syncing: false,
          last_success_at: "2026-12-06T17:31:21Z",
          last_error_code: null
        }
      ],
      peer_sync: {
        peers: [
          { host_id: "aruba-it", display_name: "VPS CLIProxy", enabled: true, forgotten: false },
          {
            host_id: "offline-box",
            display_name: "Offline Box",
            enabled: true,
            forgotten: false,
            syncing: false,
            last_error_code: "unreachable",
            last_error_message: "Could not reach peer"
          }
        ]
      },
      forgotten_hosts: [
        { host_id: "old-vps", display_name: "Old VPS", forgotten_at: "2026-12-05T10:00:00Z" }
      ],
      unibase: { counts: {} }
    },
    settingsDraft: { sources: [], non_working_weekdays: [] },
    settingsLoading: false, settingsError: null, settingsApplyPending: false, settingsApplied: false,
    historicalRatesSyncPending: false,
    resetConfirmOpen: false, weekdayOptions: [], settingsIsDirty: () => false,
    escapeHtml, full: (n) => Number(n || 0).toLocaleString("en-US"), formatMegabytes: String,
    formatTimestamp: (v) => String(v || "Unknown")
  });
  assert.match(html, /<h3>Local sources<\/h3>/);
  assert.match(html, /<h3>Remote hosts<\/h3>/);
  assert.match(html, /VPS &lt;CLIProxy&gt;/);
  assert.doesNotMatch(html, /VPS <CLIProxy>/);
  assert.match(html, /HTTP peer[\s\S]*CLIPROXY[\s\S]*9,582 events[\s\S]*status-ready">Ready/);
  assert.match(html, /data-settings-remote-host="offline-box"[\s\S]*Could not reach peer[\s\S]*status-error">Sync error/);
  assert.match(html, /data-settings-forgotten-host="old-vps"[\s\S]*id="settings-unforget-old-vps"[^>]*data-settings-unforget-host="old-vps"[^>]*>Restore/);
  assert.match(styles, /\.settings-remote-host\s*\{/);
  assert.match(styles, /\.settings-remote-reload-error\s*\{/);
  assert.match(styles, /\.status-syncing\s*\{/);
});

test("Settings Restore handles reload failure retry without repeating POST, session isolation on close/reopen, and pending state across rerenders", async () => {
  const fnNames = [
    "settingsDraftFromData",
    "renderSourceGroup",
    "renderRemoteHostsSection",
    "renderModelGroup",
    "renderArchiveSummary",
    "renderSettingsDialog",
    "openSettings",
    "closeSettings",
    "reloadSettingsRemoteHosts",
    "restoreSettingsRemoteHost"
  ];
  function extractFn(name) {
    const start = source.search(new RegExp(`(?:async )?function ${name}\\(`));
    assert.ok(start >= 0, `Could not find ${name}`);
    let depth = 0;
    let bodyStart = source.indexOf("{", start);
    for (let i = bodyStart; i < source.length; i += 1) {
      if (source[i] === "{") depth += 1;
      else if (source[i] === "}") {
        depth -= 1;
        if (depth === 0) return source.slice(start, i + 1);
      }
    }
    throw new Error(`Unterminated ${name}`);
  }

  const calls = [];
  let nextResponses = [];
  let renderCount = 0;
  let refreshCalls = 0;
  const ctx = vm.createContext({
    providerOptions,
    weekdayOptions: [],
    console: { info() {}, warn() {}, error() {} },
    escapeHtml: (v) => String(v ?? ""),
    full: String,
    formatMegabytes: String,
    formatTimestamp: (v) => String(v || "Unknown"),
    settingsIsDirty: () => false,
    invalidateDashboardCaches() {},
    refresh: async () => { refreshCalls += 1; },
    renderCurrentData() { renderCount += 1; },
    renderSettingsUpdate() { renderCount += 1; },
    pollOperation: async () => {},
    window: { clearTimeout() {} },
    fetch: (url, init = {}) => {
      calls.push({ url, method: init.method || "GET", body: init.body });
      const responder = nextResponses.shift();
      assert.ok(responder, `Unexpected fetch ${init.method || "GET"} ${url}`);
      return responder();
    }
  });
  vm.runInContext(`
    let settingsOpen = true, settingsLoading = false, settingsError = null;
    let settingsApplyPending = false, settingsApplied = false, settingsActiveTab = "general";
    let historicalRatesSyncPending = false;
    let settingsSessionId = 1, resetConfirmOpen = false, resetConfirmation = "", operationPollTimer = null;
    const archivePanel = { operation: null, reloadTimer: null };
    const settingsRestoringHosts = new Set();
    const settingsRestoredDuringLoad = new Set();
    let settingsRemoteReloadError = null, settingsRemoteReloadPending = false;
    let settingsRemoteReloadQueued = false, settingsRemoteReloadVersion = 0;
    let settingsData = {
      revision: 1,
      merge_models_across_providers: false,
      non_working_weekdays: [0, 6],
      sources: { cliproxy: [] },
      models: { gpt: [], claude: [], gemini: [], others: [] },
      remote_hosts: [],
      peer_sync: { peers: [] },
      forgotten_hosts: [
        { host_id: "old-vps", display_name: "Old VPS", forgotten_at: "2026-12-05T10:00:00Z" },
        { host_id: "other-vps", display_name: "Other VPS", forgotten_at: "2026-12-05T11:00:00Z" }
      ],
      unibase: { counts: {} }
    };
    let settingsDraft = settingsDraftFromData(settingsData);
    settingsDraft.merge_models_across_providers = true; // unsaved user edit
  ` + fnNames.map(extractFn).join("\n"), ctx);

  // 1) While POST is pending, switching tabs and back keeps the Restore button disabled as "Restoring…".
  let resolvePost;
  nextResponses.push(() => new Promise((resolve) => {
    resolvePost = () => resolve({ ok: true, status: 200, json: async () => ({ forgotten: false }) });
  }));
  // GET /api/settings returns HTTP 500 after successful POST.
  nextResponses.push(() => Promise.resolve({ ok: false, status: 500 }));

  const restoring = vm.runInContext('restoreSettingsRemoteHost("old-vps")', ctx);
  const pendingHtml = vm.runInContext('settingsActiveTab = "models"; settingsActiveTab = "general"; renderSettingsDialog()', ctx);
  assert.match(pendingHtml, /id="settings-unforget-old-vps"[^>]*disabled>Restoring…/);
  assert.match(pendingHtml, /id="settings-unforget-other-vps"[^>]*>Restore/);

  resolvePost();
  await restoring;

  // POST succeeded -> host removed from forgotten_hosts, reload error shown with Retry refresh, unsaved draft preserved!
  const afterReloadFailHtml = vm.runInContext("renderSettingsDialog()", ctx);
  assert.doesNotMatch(afterReloadFailHtml, /data-settings-unforget-host="old-vps"/);
  assert.match(afterReloadFailHtml, /settings-remote-reload-error[\s\S]*id="settings-remote-reload"[^>]*>Retry refresh/);
  assert.equal(vm.runInContext("settingsError", ctx), null);
  assert.equal(vm.runInContext("settingsDraft.merge_models_across_providers", ctx), true);

  // Clicking Retry refresh issues ONLY GET /api/settings (no second POST!).
  // First verify that if a second Restore POST fails before retrying, the Retry refresh error from host A stays intact!
  nextResponses.push(() => Promise.resolve({ ok: false, status: 503 }));
  await vm.runInContext('restoreSettingsRemoteHost("other-vps")', ctx);
  assert.match(vm.runInContext("settingsError", ctx), /HTTP 503/);
  const afterSecondFailHtml = vm.runInContext("renderSettingsDialog()", ctx);
  assert.match(afterSecondFailHtml, /settings-remote-reload-error[\s\S]*id="settings-remote-reload"[^>]*>Retry refresh/);

  const postCountBeforeRetry = calls.filter((c) => c.method === "POST").length;
  nextResponses.push(() => Promise.resolve({
    ok: true,
    status: 200,
    json: async () => ({
      remote_hosts: [{ host_id: "old-vps", display_name: "Old VPS", transport: "http", providers: ["cliproxy"], event_count: 10, status: "ready" }],
      forgotten_hosts: [{ host_id: "other-vps", display_name: "Other VPS", forgotten_at: "2026-12-05T11:00:00Z" }],
      peer_sync: { peers: [] }
    })
  }));
  await vm.runInContext("reloadSettingsRemoteHosts(settingsSessionId)", ctx);
  assert.equal(calls.filter((c) => c.method === "POST").length, postCountBeforeRetry);
  assert.equal(vm.runInContext("settingsRemoteReloadError", ctx), null);
  assert.equal(vm.runInContext("settingsData.remote_hosts.length", ctx), 1);
  assert.equal(vm.runInContext("settingsDraft.merge_models_across_providers", ctx), true);

  // 2) Overlapping restores: host B's POST succeeds while host A's GET is in flight -> stale GET is discarded and a follow-up GET runs.
  vm.runInContext(`
    settingsData = {
      ...settingsData,
      remote_hosts: [],
      forgotten_hosts: [
        { host_id: "host-a", display_name: "Host A", forgotten_at: "2026-12-05T10:00:00Z" },
        { host_id: "host-b", display_name: "Host B", forgotten_at: "2026-12-05T11:00:00Z" }
      ]
    };
  `, ctx);
  let resolveGetA;
  nextResponses.push(
    () => Promise.resolve({ ok: true, status: 200, json: async () => ({ forgotten: false }) }), // POST A
    () => new Promise((resolve) => {
      resolveGetA = () => resolve({
        ok: true,
        status: 200,
        json: async () => ({
          remote_hosts: [{ host_id: "host-a", display_name: "Host A", transport: "http", providers: ["cliproxy"], event_count: 5, status: "ready" }],
          forgotten_hosts: [{ host_id: "host-b", display_name: "Host B", forgotten_at: "2026-12-05T11:00:00Z" }],
          peer_sync: { peers: [] }
        })
      });
    }), // stale GET A (still lists host-b as forgotten)
    () => Promise.resolve({ ok: true, status: 200, json: async () => ({ forgotten: false }) }), // POST B
    () => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        remote_hosts: [
          { host_id: "host-a", display_name: "Host A", transport: "http", providers: ["cliproxy"], event_count: 5, status: "ready" },
          { host_id: "host-b", display_name: "Host B", transport: "http", providers: ["cliproxy"], event_count: 7, status: "ready" }
        ],
        forgotten_hosts: [],
        peer_sync: { peers: [] }
      })
    }) // follow-up GET after B completes
  );
  const restoreA = vm.runInContext('restoreSettingsRemoteHost("host-a")', ctx);
  await new Promise((resolve) => setImmediate(resolve));
  const restoreB = vm.runInContext('restoreSettingsRemoteHost("host-b")', ctx);
  await new Promise((resolve) => setImmediate(resolve));
  resolveGetA();
  await Promise.all([restoreA, restoreB]);
  assert.deepEqual(vm.runInContext("settingsData.forgotten_hosts", ctx), []);
  assert.deepEqual(
    vm.runInContext("settingsData.remote_hosts.map((h) => h.host_id)", ctx),
    ["host-a", "host-b"]
  );

  // 3) Close and reopen Settings while a Restore POST is in flight -> stale failure must NOT touch reopened dialog.
  let rejectStalePost;
  nextResponses.push(() => new Promise((_, reject) => { rejectStalePost = () => reject(new Error("network down")); }));
  const staleRestore = vm.runInContext('restoreSettingsRemoteHost("other-vps")', ctx);
  vm.runInContext("closeSettings()", ctx);
  nextResponses.push(() => Promise.resolve({
    ok: true,
    status: 200,
    json: async () => ({
      revision: 2,
      merge_models_across_providers: false,
      non_working_weekdays: [0, 6],
      sources: { cliproxy: [] },
      models: { gpt: [], claude: [], gemini: [], others: [] },
      remote_hosts: [],
      forgotten_hosts: [{ host_id: "other-vps", display_name: "Other VPS", forgotten_at: "2026-12-05T11:00:00Z" }],
      peer_sync: { peers: [] },
      unibase: { counts: {} }
    })
  }));
  await vm.runInContext("openSettings()", ctx);
  rejectStalePost();
  await staleRestore;
  assert.equal(vm.runInContext("settingsError", ctx), null);
  assert.equal(vm.runInContext("settingsData.revision", ctx), 2);
  assert.equal(vm.runInContext("settingsRestoringHosts.size", ctx), 0);

  // 4) Close and reopen Settings before a previous Restore POST succeeds -> reopened dialog refreshes remote hosts while preserving its draft.
  let resolveLateSuccessPost;
  nextResponses.push(() => new Promise((resolve) => {
    resolveLateSuccessPost = () => resolve({ ok: true, status: 200, json: async () => ({ forgotten: false }) });
  }));
  const lateSuccessRestore = vm.runInContext('restoreSettingsRemoteHost("other-vps")', ctx);
  vm.runInContext("closeSettings()", ctx);
  // Reopened dialog loads stale list still containing other-vps as forgotten.
  nextResponses.push(
    () => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        revision: 3,
        merge_models_across_providers: false,
        non_working_weekdays: [0, 6],
        sources: { cliproxy: [] },
        models: { gpt: [], claude: [], gemini: [], others: [] },
        remote_hosts: [],
        forgotten_hosts: [{ host_id: "other-vps", display_name: "Other VPS", forgotten_at: "2026-12-05T11:00:00Z" }],
        peer_sync: { peers: [] },
        unibase: { counts: {} }
      })
    }),
    // Follow-up GET triggered when late POST succeeds on the reopened dialog.
    () => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        remote_hosts: [{ host_id: "other-vps", display_name: "Other VPS", transport: "http", providers: ["cliproxy"], event_count: 3, status: "ready" }],
        forgotten_hosts: [],
        peer_sync: { peers: [] }
      })
    })
  );
  await vm.runInContext("openSettings()", ctx);
  vm.runInContext("settingsDraft.merge_models_across_providers = true;", ctx);
  resolveLateSuccessPost();
  await lateSuccessRestore;
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(vm.runInContext("settingsData.forgotten_hosts", ctx), []);
  assert.deepEqual(vm.runInContext("settingsData.remote_hosts.map((h) => h.host_id)", ctx), ["other-vps"]);
  assert.equal(vm.runInContext("settingsDraft.merge_models_across_providers", ctx), true);

  // 5) Close and reopen Settings while initial openSettings GET is still pending when the late POST succeeds ->
  //    filters restored host from the opening GET immediately so Restore stays absent even if the queued follow-up GET fails,
  //    and Retry refresh recovers without repeating the POST.
  vm.runInContext(`
    settingsData = {
      ...settingsData,
      remote_hosts: [],
      forgotten_hosts: [{ host_id: "third-vps", display_name: "Third VPS", forgotten_at: "2026-12-05T12:00:00Z" }]
    };
  `, ctx);
  let resolveLateDuringLoadPost;
  let resolveReopenGet;
  nextResponses.push(
    () => new Promise((resolve) => {
      resolveLateDuringLoadPost = () => resolve({ ok: true, status: 200, json: async () => ({ forgotten: false }) });
    }),
    () => new Promise((resolve) => {
      resolveReopenGet = () => resolve({
        ok: true,
        status: 200,
        json: async () => ({
          revision: 4,
          merge_models_across_providers: false,
          non_working_weekdays: [0, 6],
          sources: { cliproxy: [] },
          models: { gpt: [], claude: [], gemini: [], others: [] },
          remote_hosts: [],
          forgotten_hosts: [{ host_id: "third-vps", display_name: "Third VPS", forgotten_at: "2026-12-05T12:00:00Z" }],
          peer_sync: { peers: [] },
          unibase: { counts: {} }
        })
      });
    }),
    // Queued follow-up GET fails first.
    () => Promise.resolve({ ok: false, status: 500 }),
    // Retry refresh succeeds with fresh remote_hosts.
    () => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        remote_hosts: [{ host_id: "third-vps", display_name: "Third VPS", transport: "http", providers: ["cliproxy"], event_count: 9, status: "ready" }],
        forgotten_hosts: [],
        peer_sync: { peers: [] }
      })
    })
  );
  const lateDuringLoadRestore = vm.runInContext('restoreSettingsRemoteHost("third-vps")', ctx);
  vm.runInContext("closeSettings()", ctx);
  const reopening = vm.runInContext("openSettings()", ctx);
  resolveLateDuringLoadPost();
  await lateDuringLoadRestore;
  resolveReopenGet();
  await reopening;
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(vm.runInContext("settingsData.forgotten_hosts", ctx), []);
  const afterQueuedReloadFailHtml = vm.runInContext("renderSettingsDialog()", ctx);
  assert.doesNotMatch(afterQueuedReloadFailHtml, /data-settings-unforget-host="third-vps"/);
  assert.match(afterQueuedReloadFailHtml, /settings-remote-reload-error[\s\S]*id="settings-remote-reload"[^>]*>Retry refresh/);

  const postCountBeforeScenario5Retry = calls.filter((c) => c.method === "POST").length;
  await vm.runInContext("reloadSettingsRemoteHosts(settingsSessionId)", ctx);
  assert.equal(calls.filter((c) => c.method === "POST").length, postCountBeforeScenario5Retry);
  assert.equal(vm.runInContext("settingsRemoteReloadError", ctx), null);
  assert.deepEqual(vm.runInContext("settingsData.forgotten_hosts", ctx), []);
  assert.deepEqual(vm.runInContext("settingsData.remote_hosts.map((h) => h.host_id)", ctx), ["third-vps"]);
});

test("the seven-tab provider switch can scroll without shrinking or clipping the leading tabs", () => {
  const switchRule = styles.match(/\.provider-switch\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(switchRule, /max-width:\s*100%/);
  assert.match(switchRule, /flex-wrap:\s*nowrap/);
  assert.match(switchRule, /overflow-x:\s*auto/);
  assert.match(switchRule, /scrollbar-width:\s*none/);
  assert.match(styles, /\.provider-switch::-webkit-scrollbar\s*\{[^}]*display:\s*none/);
  assert.match(styles, /\.provider-option\s*\{[^}]*flex:\s*0 0 auto/);

  const mobile = styles.split("@media (max-width: 560px)")[1]?.split("@media")[0] ?? "";
  assert.match(mobile, /\.provider-switch\s*\{[^}]*justify-content:\s*safe center/);
  assert.doesNotMatch(mobile, /\.provider-option\s*\{[^}]*\bflex:/);
});

test("the responsive header keeps Export and Settings together and out of the provider scroll area", () => {
  assert.match(source, /<\/nav>[\s\S]*<div class="header-actions">\s*<button[^>]*id="export-trigger"[\s\S]*id="settings-trigger"/);
  assert.match(styles, /\.header-tools,\s*\.header-filter-row\s*\{[^}]*min-width:\s*0[^}]*flex-wrap:\s*wrap/s);
  assert.match(styles, /\.header-actions\s*\{[^}]*position:\s*relative[^}]*display:\s*flex[^}]*flex:\s*0 0 auto/s);
  assert.match(styles, /\.export-menu\s*\{[^}]*inset-inline-end:\s*0/s);
});

test("legacy CODEX preferences are removed from Settings", () => {
  assert.doesNotMatch(source, /settings-codex-deduplication/);
  assert.doesNotMatch(source, /settings-auto-review/);
  assert.match(source, /Disable codex-auto-review here/);
});

test("model groups have branded headers and switches", () => {
  assert.match(source, /settings-model-logo/);
  assert.match(source, /providerLogo\(metadata\.provider\)/);
  assert.match(styles, /\.settings-model input:checked::after/);
});

test("Settings modal uses the wider viewport-aware layout", () => {
  assert.match(styles, /\.settings-dialog\s*\{[^}]*width:\s*min\(1180px, calc\(100vw - 28px\)\)/s);
  assert.match(styles, /max-height:\s*calc\(100dvh - 28px\)/);
});
