import test from "node:test";
import vm from "node:vm";
import { metricValue, WITH_CACHE, WITHOUT_CACHE } from "../src/visualization-accounting.js";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");

test("visualizations use an independent chart range", () => {
  assert.match(source, /data-chart-range/);
  assert.match(source, /chart-range-form/);
  assert.match(source, /chart-range-dialog/);
  assert.match(source, /chartCustomRangeOpen/);
  assert.match(source, /chart_start/);
  assert.match(source, /chart_end/);
  assert.match(source, /describeChartRange\(data\.chart\)/);
  assert.match(source, /data\.chart\?\.daily \|\| data\.daily/);
});

test("visualizations keep separate default ranges", () => {
  assert.match(source, /chartRangeDefaults = \{ heatmap: "all", tokens: "30d", activity: "30d" \}/);
  assert.match(source, /activity: \{ range: chartRangeDefaults\.activity/);
  assert.match(source, /chartStateByVisualization\[activeVisualization\] = \{/);
  assert.match(source, /restoreChartState\(activeVisualization\)/);
  assert.match(source, /start: chartStartDate/);
  assert.match(source, /end: chartEndDate/);
});

test("Active time uses short day presets", () => {
  assert.match(source, /activityChartRangeOptions = \[[\s\S]*"3d"[\s\S]*"7d"[\s\S]*"14d"[\s\S]*"21d"[\s\S]*"30d"[\s\S]*"custom"/);
  assert.match(source, /visualization === "activity" \? activityChartRangeOptions : chartRangeOptions/);
});

function heatmap(document) {
  const names = ["parseDay", "isIsoDate", "localDayKey", "heatmapCells", "monthLabels",
    "renderHeatmap", "heatmapScrollPosition", "restoreHeatmapScroll"];
  const functions = names.map(name => {
    const start = source.indexOf(`function ${name}(`);
    assert.notEqual(start, -1);
    return source.slice(start, source.indexOf("\n}", start) + 2);
  });
  return vm.runInNewContext(functions.join("\n") + "\n({" + names.join(",") + "})", {
    document, metricValue, WITH_CACHE, full: String, escapeHtml: String,
    monthFormatter: new Intl.DateTimeFormat("en-US", { month: "short" })
  });
}

test("30d and 90d show the same actual days without zero tooltips before Friday Dec 4", () => {
  const { heatmapCells, monthLabels, renderHeatmap } = heatmap();
  const daily = Array.from({ length: 90 }, (_, i) => ({
    day: new Date(Date.UTC(2026, 9, 5 + i)).toISOString().slice(0, 10),
    total_tokens: i + 1, total_with_cached_tokens: i + 10
  }));
  for (const mode of [WITH_CACHE, WITHOUT_CACHE]) {
    const long = heatmapCells(daily, "90d", "2026-10-05", "2027-01-02", mode);
    const short = heatmapCells(daily.slice(-30), "30d", "2026-12-04", "2027-01-02", mode);
    assert.equal(long.length, 90);
    assert.equal(short.length, 34);
    assert.deepEqual(short.slice(4), long.slice(-30));
    assert.equal(short[4].day, "2026-12-04");
    assert.equal(short[4].tokens, mode === WITH_CACHE ? 70 : 61);
    const months = monthLabels(short);
    assert.deepEqual(Array.from(months, m => [m.label, m.column]), [["Dec", 1], ["Jan", 5]]);
    const html = renderHeatmap(short, months, 5, mode);
    assert.equal(html.match(/<div aria-hidden="true"><\/div>/g).length, 4);
    assert.equal(html.match(/data-tooltip-date=/g).length, 30);
    assert.doesNotMatch(html, /level-0|2026-11|Nov|2026-12-0[123]/);
  }
});

test("Sunday alignment keeps in-range zero days interactive even for a single day", () => {
  const { heatmapCells, renderHeatmap } = heatmap();
  const cells = heatmapCells([], "custom", "2026-12-06", "2026-12-06", WITHOUT_CACHE);
  assert.equal(cells.length, 7);
  assert.equal(cells[6].tokens, 0);
  assert.match(renderHeatmap(cells, [], 1, WITHOUT_CACHE),
    /class="heat-cell level-0" aria-label="2026-12-06: 0 tokens without cache" data-tooltip-date="2026-12-06"/);
  assert.equal(heatmapCells([], "30d", "2026-12-06", "2027-01-04", WITH_CACHE).length, 36);
  assert.equal(heatmapCells([], "all").filter(Boolean).length, 1);
  assert.equal(heatmapCells([{ day: "2026-12-06" }], "all").find(Boolean).day, "2026-12-06");
});

test("heatmap scroll anchors use the first real cell after empty slots", () => {
  let first = "2026-12-04";
  const wrap = {
    scrollWidth: 500, clientWidth: 200, scrollLeft: 90,
    querySelector: selector => ({
      ".heat-cell": { dataset: { tooltipDate: first } },
      ".heat-cell:last-child": { dataset: { tooltipDate: "2027-01-02" } }
    })[selector]
  };
  const { heatmapScrollPosition, restoreHeatmapScroll } = heatmap({ querySelector: () => wrap });
  const position = heatmapScrollPosition();
  assert.equal(position.firstDay, first);
  wrap.scrollLeft = 0;
  restoreHeatmapScroll(position);
  assert.equal(wrap.scrollLeft, 90);
  first = "2026-12-05";
  restoreHeatmapScroll(position);
  assert.equal(wrap.scrollLeft, 300);
});
