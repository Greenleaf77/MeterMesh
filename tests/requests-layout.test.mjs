import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");

test("Requests renders grouped totals as readable time windows", () => {
  assert.match(source, /formatRequestWindow\(item\.bucket_start, item\.bucket_end, payload\.timezone\)/);
  assert.match(source, /summed in this window/);
  assert.doesNotMatch(source, /<strong>\$\{escapeHtml\(item\.bucket_start\)\}<\/strong>/);
});

test("Requests footer identifies the calculation timezone", () => {
  assert.match(source, /class="requests-footer"/);
  assert.match(source, /Times, date boundaries, and grouped totals are calculated in/);
  assert.match(source, /requestTimezoneLabel\(payload\)/);
});

test("Requests shows failed calls and partial coverage in the UI", () => {
  const renderer = source.slice(source.indexOf("function renderRequestValues("), source.indexOf("function renderRequestsState("));
  const event = { provider: "cliproxy", model: "proxy-model", timestamp: "2026-07-16T12:00:00Z", failed: true };
  const render = (items, host_coverage) => vm.runInNewContext(`${renderer}renderRequests(payload)`, {
    payload: { items, host_coverage, group: "none", page: 1, page_size: 25 },
    escapeHtml: String, full: String, formatRequestDateTime: String, icon: () => "",
    requestTimezoneLabel: () => "UTC", requestGroupOptions: ["none"], requestPageSizes: [25]
  });
  const html = render([event, { ...event, failed: false }, { ...event, failed: undefined }],
    { partial: true, attached: 2, total: 3 });
  assert.equal([...html.matchAll(/class="request-failed" data-export-hide data-export-collapse>Failed/g)].length, 1);
  assert.match(html, /data-export-hide data-export-collapse>Partial coverage: 2 of 3 remote hosts/);
  assert.doesNotMatch(render([{ ...event, failed: false }], null), /request-failed|Partial coverage/);
});

test("formatRequestWindow disambiguates DST offset transitions such as America/St_Johns midnight fold", () => {
  const snippet = source.slice(source.indexOf("function requestDayKey("), source.indexOf("function formatMegabytes("));
  const ctx = vm.createContext({ Intl, Date, String, Number, Boolean, Set });
  vm.runInContext(snippet, ctx);
  const nov6 = ctx.formatRequestWindow("2010-11-06T00:00:00-02:30", "2010-11-07T00:00:00-03:30", "America/St_Johns");
  const nov7 = ctx.formatRequestWindow("2010-11-07T00:00:00-02:30", "2010-11-08T00:00:00-03:30", "America/St_Johns");
  assert.match(nov6, /UTC-02:30 – .*UTC-03:30$/);
  assert.match(nov7, /UTC-02:30 – .*UTC-03:30$/);
  assert.notEqual(nov6.split(" – ")[1], nov7.split(" – ")[0]);
  const normal = ctx.formatRequestWindow("2026-07-16T00:00:00+03:00", "2026-07-17T00:00:00+03:00", "Europe/Moscow");
  assert.doesNotMatch(normal, /UTC/);
});
