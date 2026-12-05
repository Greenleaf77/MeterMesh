import assert from "node:assert/strict";
import test from "node:test";

import * as providerState from "../src/provider-state.js";

const { normalizeProvider, providerOptions } = providerState;
const providerValues = (options) => options.map(({ value }) => value);

test("provider selector order is All, Codex, Claude, OpenCode, Antigravity, ZCode", () => {
  assert.deepEqual(providerValues(providerOptions), ["all", "codex", "claude", "opencode", "antigravity", "zcode"]);
  assert.equal(normalizeProvider("antigravity"), "antigravity");
  assert.equal(normalizeProvider("zcode"), "zcode");
});

test("missing and invalid providers normalize to All", () => {
  assert.equal(normalizeProvider(null), "all");
  assert.equal(normalizeProvider("invalid"), "all");
  assert.equal(normalizeProvider("codex"), "codex");
});

test("the header uses canonical order and always offers All, even without any connected providers", () => {
  const { visibleProviderOptions } = providerState;
  assert.equal(typeof visibleProviderOptions, "function");
  assert.deepEqual(visibleProviderOptions(undefined), providerOptions);
  assert.deepEqual(providerValues(visibleProviderOptions([])), ["all"]);
  assert.deepEqual(providerValues(visibleProviderOptions(["zcode", "unknown", "codex", "zcode"])), ["all", "codex", "zcode"]);
});

test("fallback requires known availability that excludes the selected non-All provider", () => {
  const { shouldFallbackUnavailableProvider } = providerState;
  assert.equal(typeof shouldFallbackUnavailableProvider, "function");
  assert.equal(shouldFallbackUnavailableProvider("zcode", undefined), false);
  assert.equal(shouldFallbackUnavailableProvider("zcode", ["zcode"]), false);
  assert.equal(shouldFallbackUnavailableProvider("zcode", ["codex"]), true);
  assert.equal(shouldFallbackUnavailableProvider("zcode", []), true);
  assert.equal(shouldFallbackUnavailableProvider("all", []), false);
});
