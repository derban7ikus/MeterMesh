import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";

import { hostOptions, normalizeHost } from "../src/host-state.js";

const source = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");
const styles = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

test("host selector keeps All first and local before remote hosts", () => {
  const options = hostOptions([
    { host_key: "remote-b", label: "Zeta" },
    { host_key: "remote-a", label: "Alpha" },
    { host_key: "local", label: "This device", is_local: true }
  ]);
  assert.deepEqual(options.map((option) => option.value), ["all", "local", "remote-a", "remote-b"]);
  assert.equal(options[1].label, "This device");
});

test("missing, unsafe, and unknown hosts normalize to All", () => {
  const hosts = [{ host_key: "local" }, { host_key: "remote-box" }];
  assert.equal(normalizeHost(null, hosts), "all");
  assert.equal(normalizeHost("../remote", hosts), "all");
  assert.equal(normalizeHost("missing", hosts), "all");
  assert.equal(normalizeHost("remote-box", hosts), "remote-box");
});

test("dashboard URL, request, cache, and rendered UI carry host state", () => {
  assert.match(source, /params\.set\("host", activeHost\)/);
  assert.match(source, /params\.set\("host", activeHost\);[\s\S]*params\.set\("range", activeRange\)/);
  assert.match(source, /data-host=/);
  assert.match(source, /button\[data-host\]/);
  assert.match(source, /usageTableScopeKey\(data\)/);
  assert.match(source, /function diagnosticsKey\(data\)[\s\S]*data\.host/);
  assert.match(styles, /\.host-switch\s*\{/);
  assert.match(styles, /\.host-option\.active\s*\{/);
});

test("refresh writes a server-normalized host back to the URL", () => {
  assert.match(source, /activeHost = normalizeHost\(data\.host \|\| activeHost,[\s\S]*saveActiveChartState\(\);\s*syncUrl\(\);/);
});
