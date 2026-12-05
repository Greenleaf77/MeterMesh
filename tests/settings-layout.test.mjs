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
      unibase: { counts: {} }
    },
    settingsDraft: { sources: [], non_working_weekdays: [] },
    settingsLoading: false, settingsError: null, settingsApplyPending: false, settingsApplied: false,
    resetConfirmOpen: false, weekdayOptions: [], settingsIsDirty: () => false,
    escapeHtml: String, full: String, formatMegabytes: String
  });
  assert.deepEqual(
    [...html.matchAll(/class="settings-source-group">\s*<h3>([^<]+)/g)].map(([, label]) => label),
    ["CODEX", "CLAUDE", "OPENCODE", "ANTIGRAVITY", "ZCODE", "CLIPROXY"]
  );
  assert.match(html, /Live CLIProxy[\s\S]*class="source-status status-not_installed">Not installed/);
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
