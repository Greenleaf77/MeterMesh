import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (file) => readFileSync(new URL(`../${file}`, import.meta.url), "utf8");
const readme = read("README.md");

test("the Node engine matches Vite and the README", () => {
  const manifest = JSON.parse(read("package.json"));
  const lockfile = JSON.parse(read("package-lock.json"));
  assert.equal(manifest.engines.node, lockfile.packages["node_modules/vite"].engines.node);
  assert.equal(manifest.engines.node, lockfile.packages[""].engines.node);
  assert.ok(readme.includes(`Node.js \`${manifest.engines.node}\``));
});

test("the API reference lists all live dashboard POST routes", () => {
  const server = read("dashboard_api.py");
  const dispatch = server.slice(server.indexOf("    def do_POST("), server.indexOf("    def filters_from_query("));
  const direct = Array.from(dispatch.matchAll(/parsed\.path == "(\/api\/[^"]+)"/g), ([, route]) => route);
  const archiveActions = server.match(/^ARCHIVE_ACTIONS = \{([^}]+)\}/m)[1];
  const archives = Array.from(archiveActions.matchAll(/"([^"]+)"/g), ([, action]) => `/api/archives/${action}`);
  const documented = Array.from(readme.matchAll(/^POST (\/api\/\S+)/gm), ([, route]) => route);
  assert.deepEqual(documented.sort(), [...direct, ...archives].sort());
});

test("the archive guide puts OpenCode import and verification before pruning", () => {
  const archives = read("LOCAL_ARCHIVES.md");
  assert.match(archives, /OpenCode \(`opencode\.db`\).*quit OpenCode.*import or \*\*Resync\*\*.*create and verify.*Delete those rows.*after verification succeeds/i);
  assert.match(archives, /checks restore parity against that snapshot\. Rows that have never been imported are outside that check/);
  assert.match(readme, /Offline inbox snapshots.*without network access.*peers\.json.*opt-in background peer pull scheduler/);
});
