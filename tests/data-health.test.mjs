import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { providerOptions } from "../src/provider-state.js";

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");
const styles = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

test("Data Health is the third details tab after Requests", () => {
  assert.match(source, /data-table-view="usage"[\s\S]*>Models<\/button>[\s\S]*data-table-view="requests"[\s\S]*>Requests<\/button>[\s\S]*data-table-view="diagnostics"[\s\S]*>Data Health<\/button>/);
});

test("Data Health replaces unavailable telemetry with index and source status", () => {
  assert.match(source, /function renderDataHealth\(/);
  assert.match(source, /Indexed updates/);
  assert.match(source, /Provider coverage/);
  assert.match(source, /Source registry/);
  assert.doesNotMatch(source, /Telemetry Diagnostics/);
  assert.doesNotMatch(source, /No token telemetry in this range/);
});

test("Data Health uses compact responsive grids instead of a wide table", () => {
  assert.match(styles, /\.health-metrics\s*\{[^}]*grid-template-columns:\s*repeat\(2,/s);
  assert.match(styles, /\.health-provider-grid\s*\{[^}]*grid-template-columns:\s*repeat\(auto-fit,/s);
  assert.match(styles, /\.health-source-row\s*\{[^}]*grid-template-columns:/s);
  assert.match(styles, /@media \(max-width: 520px\)[\s\S]*\.health-source-row\s*\{[^}]*grid-template-columns:\s*1fr/s);
});

function renderHealth(data, diagnostics) {
  const renderer = source.slice(source.indexOf("function renderDataHealth("), source.indexOf("function renderDiagnosticsLoading("));
  const logos = source.slice(source.indexOf("const providerLogoPaths"), source.indexOf("const initialState"));
  const renderLogo = source.slice(source.indexOf("function providerLogo("), source.indexOf("function metricCard("));
  return vm.runInNewContext(`${logos}${renderLogo}${renderer}renderDataHealth(diagnostics, data)`, {
    providerOptions, data, diagnostics: { summary: {}, ...diagnostics },
    full: (value) => String(value || 0),
    compactNumber: String,
    escapeHtml: String,
    formatTimestamp: (value, fallback) => value || fallback,
    icon: () => ""
  });
}

const healthCards = (html) => Object.fromEntries(
  [...html.matchAll(/<article class="health-provider-card" data-provider="([^"]+)">([\s\S]*?)<\/article>/g)]
    .map(([, provider, card]) => [provider, card])
);

const diagnostics = {
  sources: [
    { provider: "codex", enabled: true, status: "error" },
    { provider: "claude", enabled: true, status: "ready", stale: true },
    { provider: "opencode", enabled: false, status: "not_installed" },
    { provider: "antigravity", enabled: true, status: "not_installed" },
    { provider: "zcode", label: "ZCode local", enabled: true, status: "ready", event_count: 7 },
    { provider: "cliproxy", label: "CLIProxy local", enabled: true, status: "not_installed" }
  ],
  provider_breakdown: { opencode: { events: 3 }, antigravity: { events: 0 }, zcode: { events: 7 }, cliproxy: { events: 0 } }
};

test("All Data Health shows connected, error, stale, and historical providers without absent empty cards", () => {
  const html = renderHealth({ provider: "all", available_providers: ["zcode"] }, diagnostics);
  const cards = healthCards(html);
  assert.deepEqual(Object.keys(cards), ["codex", "claude", "opencode", "zcode"]);
  assert.match(cards.codex, /aria-label="Error"/);
  assert.match(cards.claude, /aria-label="Review"/);
  assert.match(cards.opencode, /class="health-provider-value">3</);
  assert.match(cards.zcode, /<strong>ZCODE<\/strong>/);
  assert.match(cards.zcode, /class="health-provider-value">7</);
  assert.match(cards.zcode, /1\/1 sources ready/);
  assert.match(html, /class="health-source-logo provider-zcode"/);
  assert.doesNotMatch(html, /class="health-source-logo provider-cliproxy"/);
  assert.doesNotMatch(html, /class="health-source-logo provider-antigravity"/);
  assert.doesNotMatch(html, /CLIProxy local/);
  assert.match(html, /4 registered total/);
  assert.match(html, /3 enabled · 4 registered/);
});

test("single-provider Data Health only renders its own card", () => {
  const cards = healthCards(renderHealth({ provider: "zcode", available_providers: ["codex", "zcode"] }, diagnostics));
  assert.deepEqual(Object.keys(cards), ["zcode"]);
});

const cliProxyDiagnostics = {
  sources: [...diagnostics.sources.slice(0, -1), {
    provider: "cliproxy", label: "CLIProxy local", enabled: true, status: "ready", event_count: 12
  }],
  provider_breakdown: { ...diagnostics.provider_breakdown, cliproxy: { events: 12 } }
};

test("All Data Health renders connected CLIProxy usage with its source logo", () => {
  const html = renderHealth({ provider: "all", available_providers: ["zcode", "cliproxy"] }, cliProxyDiagnostics);
  const { cliproxy } = healthCards(html);
  assert.ok(cliproxy);
  assert.match(cliproxy, /<strong>CLIPROXY<\/strong>/);
  assert.match(cliproxy, /class="health-provider-value">12</);
  assert.match(cliproxy, /1\/1 sources ready/);
  assert.match(html, /class="health-source-logo provider-cliproxy"/);
});

test("CLIProxy Data Health scope renders only its own coverage card", () => {
  const html = renderHealth({ provider: "cliproxy", available_providers: ["zcode", "cliproxy"] }, cliProxyDiagnostics);
  assert.deepEqual(Object.keys(healthCards(html)), ["cliproxy"]);
});

test("All Data Health with unknown availability still renders every provider and its logo", () => {
  const html = renderHealth({ provider: "all" }, {
    sources: [{ provider: "antigravity", label: "Antigravity local", enabled: true, status: "ready" }],
    provider_breakdown: { antigravity: { events: 7 } }
  });
  const cards = healthCards(html);
  assert.deepEqual(Object.keys(cards), ["codex", "claude", "opencode", "antigravity", "zcode", "cliproxy"]);
  const card = cards.antigravity;
  assert.match(card, /class="health-provider-value">7</);
  assert.match(card, /1\/1 sources ready/);
  const logoPaths = [...html.matchAll(/class="provider-logo health-provider-logo"[^>]*><path d="([^"]+)"/g)];
  assert.equal(logoPaths.length, 6);
  assert.equal(new Set(logoPaths.map((match) => match[1])).size, 6);
  assert.match(html, /class="health-source-logo provider-antigravity"/);
});
