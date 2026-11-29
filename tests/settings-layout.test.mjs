import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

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
  assert.match(source, /Combines the same model name across Codex, Claude, OpenCode, and Antigravity/);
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

test("General includes Antigravity in Sources", () => {
  assert.match(source, /\["codex", "claude", "opencode", "antigravity"\]\.map\(\(provider\) => renderSourceGroup/);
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
