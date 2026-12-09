import { describe, it } from "node:test";
import assert from "node:assert/strict";

const { staleInstallLine } = await import("../harness/plugin/harness.ts");

describe("stale-install gate", () => {
  it("turns a stale status into one actionable line", () => {
    const line = staleInstallLine({
      ok: false,
      status: "/home/u/.config/opencode/plugins/harness (server + tui) — STALE: server.ts differ "
        + "from this build (old window/agent code in effect); re-run: harness plugin install",
    });
    assert.match(line, /installed plugin is stale/);
    assert.match(line, /server\.ts differ/);
    assert.match(line, /harness plugin install/);
    assert.match(line, /restart opencode/);
    assert.ok(!line.includes("re-run: harness plugin install"), "the command appears once");
  });

  it("stays silent when the plugin is current or the status is unrelated", () => {
    assert.equal(staleInstallLine({ ok: true, status: "/plug/harness (server + tui)" }), "");
    assert.equal(staleInstallLine({ ok: false, status: "model missing" }), "");
    assert.equal(staleInstallLine(null), "");
  });
});
