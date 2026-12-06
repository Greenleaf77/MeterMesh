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
