import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import * as usageTable from "../src/usage-table.js";
import { normalizeProvider, providerOptions } from "../src/provider-state.js";
import * as accounting from "../src/visualization-accounting.js";

const {
  DEFAULT_DAILY_SORT, DEFAULT_MODEL_SORT, nextTableSort, paginateRows,
  sortDailyRows, sortModelRows, truncateModelName, USAGE_TABLE_PAGE_SIZE
} = usageTable;

const modelRows = [
  {
    model: "a", displayName: "Zulu", active_days: 4, sessions: 10, input_tokens: 20, output_tokens: 40,
    total_tokens: 60, cached_input_tokens: 10, total_with_cached_tokens: 70, cost_usd: 0.3
  },
  {
    model: "b", displayName: "bravo", active_days: 2, sessions: 20, input_tokens: 50, output_tokens: 30,
    total_tokens: 80, cached_input_tokens: 0, total_with_cached_tokens: 80, cost_usd: 0.1
  },
  {
    model: "c", displayName: "Alpha", active_days: 3, sessions: 8, input_tokens: 10, output_tokens: 15,
    total_tokens: 25, cached_input_tokens: 100, total_with_cached_tokens: 125, cost_usd: 0.2
  }
];
const dailyRows = modelRows.map((row, index) => ({ ...row, day: `2026-11-0${[2, 1, 3][index]}` }));
const modelSortOptions = { displayNameFor: (row) => row.displayName, totalWithCachedTokens: 275 };

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");
const styles = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

test("usage tables paginate by 15 rows", () => {
  const rows = Array.from({ length: 32 }, (_, index) => index + 1);

  assert.equal(USAGE_TABLE_PAGE_SIZE, 15);
  assert.deepEqual(paginateRows(rows, 1).items, rows.slice(0, 15));
  assert.deepEqual(paginateRows(rows, 2).items, rows.slice(15, 30));
  assert.deepEqual(paginateRows(rows, 3).items, rows.slice(30));
});

test("usage table pages are clamped to the available range", () => {
  const page = paginateRows([1, 2, 3], 99);

  assert.equal(page.page, 1);
  assert.equal(page.totalPages, 1);
});

test("model names longer than 20 characters use an explicit ellipsis", () => {
  assert.equal(truncateModelName("12345678901234567890"), "12345678901234567890");
  assert.equal(truncateModelName("123456789012345678901"), "12345678901234567890...");
});

test("Models defaults to highest Total with cache; Daily defaults to latest date", () => {
  assert.deepEqual(DEFAULT_MODEL_SORT, { key: "total_with_cached_tokens", direction: "desc" });
  assert.deepEqual(DEFAULT_DAILY_SORT, { key: "day", direction: "desc" });
  assert.equal(sortModelRows(modelRows).map((row) => row.model).join(""), "cba");
  assert.equal(sortDailyRows(dailyRows).map((row) => row.model).join(""), "cab");
});

test("sort clicks toggle the active column and use the new column's default direction", () => {
  assert.equal(typeof nextTableSort, "function");
  const current = Object.freeze({ key: "cost_usd", direction: "desc" });
  const ascending = nextTableSort(current, "cost_usd");
  assert.deepEqual(ascending, { key: "cost_usd", direction: "asc" });
  assert.deepEqual(nextTableSort(ascending, "cost_usd"), current);
  assert.deepEqual(nextTableSort(current, "model", "asc"), { key: "model", direction: "asc" });
  assert.deepEqual(nextTableSort(ascending, "sessions"), { key: "sessions", direction: "desc" });
});

test("all model columns sort in both directions", () => {
  assert.equal(typeof sortModelRows, "function");
  const descending = {
    model: "abc", active_days: "acb", sessions: "bac", input_tokens: "bac", output_tokens: "abc",
    total_tokens: "bac", cached_input_tokens: "cab", total_with_cached_tokens: "cba", cost_usd: "acb", share: "cba"
  };
  for (const [key, expected] of Object.entries(descending)) {
    const desc = sortModelRows(modelRows, { key, direction: "desc" }, modelSortOptions);
    const asc = sortModelRows(modelRows, { key, direction: "asc" }, modelSortOptions);
    assert.equal(desc.map((row) => row.model).join(""), expected, `${key} descending`);
    assert.equal(asc.map((row) => row.model).join(""), [...expected].reverse().join(""), `${key} ascending`);
  }
});

test("all daily columns sort in both directions", () => {
  assert.equal(typeof sortDailyRows, "function");
  const descending = {
    day: "cab", input_tokens: "bac", output_tokens: "abc", total_tokens: "bac",
    cached_input_tokens: "cab", total_with_cached_tokens: "cba", cost_usd: "acb", sessions: "bac"
  };
  for (const [key, expected] of Object.entries(descending)) {
    const desc = sortDailyRows(dailyRows, { key, direction: "desc" });
    const asc = sortDailyRows(dailyRows, { key, direction: "asc" });
    assert.equal(desc.map((row) => row.model).join(""), expected, `${key} descending`);
    assert.equal(asc.map((row) => row.model).join(""), [...expected].reverse().join(""), `${key} ascending`);
  }
});

test("model ties use highest inclusive Total, non-cached Total, then display name without changing the input", () => {
  assert.equal(typeof sortModelRows, "function");
  const rows = Object.freeze([
    { model: "a", displayName: "Zulu", total_with_cached_tokens: 80, total_tokens: 50 },
    { model: "b", displayName: "bravo", total_with_cached_tokens: 80, total_tokens: 50 },
    { model: "c", displayName: "Alpha", total_with_cached_tokens: 80, total_tokens: 25 },
    { model: "d", displayName: "zulu", total_with_cached_tokens: 100, total_tokens: 20 }
  ].map(Object.freeze));
  for (const direction of ["desc", "asc"]) {
    const sorted = sortModelRows(rows, { key: "sessions", direction }, modelSortOptions);
    assert.equal(sorted.map((row) => row.model).join(""), "dbac");
  }
  const sortedByName = sortModelRows(rows, { key: "model", direction: "asc" }, modelSortOptions);
  assert.equal(sortedByName.map((row) => row.model).join(""), "cbda");
  assert.equal(rows.map((row) => row.model).join(""), "abcd");
});

test("daily ties use the latest date without changing the input", () => {
  assert.equal(typeof sortDailyRows, "function");
  const rows = Object.freeze(dailyRows.map((row) => Object.freeze({ ...row, cost_usd: row.model === "b" ? 1 : 0 })));
  assert.equal(sortDailyRows(rows, { key: "cost_usd", direction: "desc" }).map((row) => row.model).join(""), "bca");
  assert.equal(sortDailyRows(rows, { key: "cost_usd", direction: "asc" }).map((row) => row.model).join(""), "cab");
  assert.equal(rows.map((row) => row.model).join(""), "abc");
});

function dashboard(data) {
  const app = new EventTarget();
  const container = { innerHTML: "" };
  const buttons = new Map();
  const document = {
    body: { appendChild() {} },
    addEventListener() {},
    createElement: () => ({ setAttribute() {}, classList: { remove() {} } }),
    querySelector: (selector) => ({ "#app": app, "#table-view-container": container })[selector] ?? null,
    querySelectorAll(selector) {
      if (selector !== "[data-table-sort]") return [];
      buttons.clear();
      for (const [, tableSort, sortKey, defaultDirection] of container.innerHTML.matchAll(
        /data-table-sort="([^"]+)" data-sort-key="([^"]+)" data-default-direction="([^"]+)"/g
      )) {
        const button = {
          dataset: { tableSort, sortKey, defaultDirection },
          addEventListener(type, callback) { this[type] = callback; }
        };
        buttons.set(`${tableSort}/${sortKey}`, button);
      }
      return [...buttons.values()];
    }
  };
  const context = vm.createContext({
    ...usageTable, ...accounting, normalizeProvider, providerOptions, URLSearchParams, data, document,
    window: { location: { search: "?cache=without" } }
  });
  const main = source.slice(0, source.lastIndexOf("\nsyncUrl();")).replace(/^import [\s\S]*?;\n/gm, "");
  vm.runInContext(`${main}\nupdateTableView(data);`, context);
  return {
    table: (name) => container.innerHTML.match(new RegExp(`<table class="usage-data-table ${name}">([\\s\\S]*?)</table>`))[1],
    goToPage(modelPage, dailyPage) {
      vm.runInContext(`modelUsagePage = ${modelPage}; dailyUsagePage = ${dailyPage}; updateTableView(data);`, context);
    },
    click: (table, key) => buttons.get(`${table}/${key}`).click()
  };
}

test("both tables render accessible sort buttons and sort before pagination on click", () => {
  const models = [
    ...Array.from({ length: 15 }, (_, index) => ({ model: `Model ${index + 1}`, total_with_cached_tokens: index + 1 })),
    { model: "AAA", total_with_cached_tokens: 100 }
  ];
  const daily = Array.from({ length: 16 }, (_, index) => ({
    day: `2026-11-${String(index + 1).padStart(2, "0")}`,
    sessions: index === 0 ? 100 : index
  }));
  const ui = dashboard({ provider: "codex", models, daily, totals: { total_with_cached_tokens: 220 }, chart: { range: "all" } });
  const firstModel = () => ui.table("models-table").match(/class="model-name">([^<]+)/)[1];
  const firstDay = () => ui.table("daily-usage-table").match(/<tbody>\s*<tr><td>([^<]+)/)[1];
  assert.equal(firstModel(), "AAA");
  assert.equal(firstDay(), "2026-11-16");

  for (const [name, kind, count] of [["models-table", "models", 10], ["daily-usage-table", "daily", 8]]) {
    const headers = ui.table(name).match(/<thead>[\s\S]*?<\/thead>/)[0];
    assert.equal([...headers.matchAll(new RegExp(`type="button" data-table-sort="${kind}"`, "g"))].length, count);
    assert.equal([...headers.matchAll(/<th class="num"/g)].length, count - 1);
    assert.equal([...headers.matchAll(/aria-sort="none"/g)].length, count - 1);
    assert.match(headers, /aria-sort="descending"[\s\S]*?class="table-sort-trigger is-sorted"[\s\S]*?class="table-sort-indicator" aria-hidden="true">↓/);
    assert.match(headers, /class="table-sort-indicator" aria-hidden="true">↕/);
  }

  ui.goToPage(2, 2);
  assert.equal(firstModel(), "Model 1");
  assert.equal(firstDay(), "2026-11-01");
  ui.click("models", "model");
  assert.equal(firstModel(), "AAA");
  assert.equal(firstDay(), "2026-11-01");
  assert.match(ui.table("models-table"), /aria-sort="ascending"[^>]*>\s*<button[^>]*data-sort-key="model"[^>]*>[\s\S]*?aria-hidden="true">↑/);
  ui.click("models", "model");
  assert.equal(firstModel(), "Model 9");
  ui.click("daily", "sessions");
  assert.equal(firstDay(), "2026-11-01");
  assert.match(ui.table("daily-usage-table"), /aria-sort="descending"[^>]*>\s*<button[^>]*data-sort-key="sessions"/);
  ui.click("daily", "sessions");
  assert.equal(firstDay(), "2026-11-02");
});

test("the dashboard renders Share from inclusive totals even with the chart set to Without cache", () => {
  const data = {
    provider: "codex", daily: [], chart: { range: "all" },
    totals: { total_tokens: 100, total_with_cached_tokens: 200 },
    models: [
      { model: "Uncached leader", total_tokens: 80, total_with_cached_tokens: 80 },
      { model: "Cached leader", total_tokens: 20, total_with_cached_tokens: 120 }
    ]
  };
  const shares = (ui) => [...ui.table("models-table").matchAll(/class="share-value">([^<]+)/g)].map((match) => match[1]);
  assert.deepEqual(shares(dashboard(data)), ["60.0%", "40.0%"]);
  assert.deepEqual(shares(dashboard({
    ...data, totals: { total_with_cached_tokens: 0 }, models: [{ model: "Empty", total_with_cached_tokens: 0 }]
  })), ["0.0%"]);
});

test("sort header CSS aligns numeric headers and keeps indicators fixed-width and keyboard-visible", () => {
  assert.match(styles, /\.table-sort-trigger\s*\{[^}]*display:\s*inline-flex/);
  assert.match(styles, /th\.num \.table-sort-trigger\s*\{[^}]*justify-content:\s*flex-end/);
  assert.match(styles, /\.table-sort-indicator\s*\{[^}]*\bwidth:\s*[\d.]+(?:em|px)/);
  assert.match(styles, /\.table-sort-trigger\.is-sorted \.table-sort-indicator\s*\{[^}]*color:\s*var\(--lime\)/);
  assert.match(styles, /\.table-sort-trigger:focus-visible\s*\{[^}]*outline:/);
});
