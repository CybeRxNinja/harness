import { describe, it } from "node:test";
import assert from "node:assert/strict";

const { condenseText, handleToolResult } = await import("../harness/plugin/harness.ts");

const row = (i, width = 100) => `row ${String(i).padStart(3, "0")} ${".".repeat(Math.max(0, width - 8))}`;

describe("tool-output condenser", () => {
  it("leaves an already-truncated body alone", () => {
    const body = Array.from({ length: 300 }, (_, i) => row(i)).join("\n")
      + "\nOutput truncated. Continue reading with offset: 115";
    assert.equal(condenseText(body, ""), body);
  });

  it("keeps grep matches whole instead of cutting the middle", () => {
    const body = Array.from({ length: 120 }, (_, i) => `src/f${i}.ts:${i}: hit ${i}`).join("\n");
    assert.equal(condenseText(body, "grep -rn hit src"), body);
  });

  it("keeps a git diff whole under the evidence cap", () => {
    const body = Array.from({ length: 120 }, (_, i) => `+ line ${i}`).join("\n");
    assert.equal(condenseText(body, "git diff"), body);
  });

  it("does not append a marker when the trim is trivial", () => {
    // 49 lines x ~86 chars: the default 44-line window saves ~10%, below the
    // 15% floor, so the raw body must come back unchanged.
    const body = Array.from({ length: 49 }, (_, i) => `entry ${i} ${"z".repeat(76)}`).join("\n");
    const out = condenseText(body, "ls");
    assert.ok(!out.includes("[harness: condensed"), out.slice(-200));
    assert.equal(out, body);
  });

  it("still condenses a large shell dump", () => {
    const body = Array.from({ length: 300 }, (_, i) => `row ${i} ${"y".repeat(40)}`).join("\n");
    const out = condenseText(body, "ls");
    assert.ok(out.includes("[harness: condensed"), out.slice(0, 200));
    assert.ok(out.includes("row 0 "), "head kept");
    assert.ok(out.includes("row 299 "), "tail kept");
  });

  it("summarizes a large JSON body per key, not head/tail", () => {
    const obj = {};
    for (let i = 0; i < 300; i++) obj[`key_${i}`] = `value-${i}-${"x".repeat(60)}`;
    const body = JSON.stringify(obj, null, 2);
    assert.ok(body.length > 20000);
    const out = condenseText(body, "curl https://example.test/api");
    assert.ok(out.includes("[harness: json summary"), out.slice(-200));
    assert.ok(out.includes("key_0: string("), out.slice(0, 400));
    assert.ok(!out.includes("value-299"), "values are summarized, not kept");
    assert.ok(out.length < body.length / 2);
  });

  it("summarizes a large diff per file, not head/tail", () => {
    const files = [];
    for (let i = 0; i < 700; i++) {
      files.push(`diff --git a/src/f${i}.ts b/src/f${i}.ts`, "index 111..222 100644",
        `--- a/src/f${i}.ts`, `+++ b/src/f${i}.ts`, "@@ -1,2 +1,2 @@",
        `-const a${i} = 1`, `+const a${i} = 2`);
    }
    const body = files.join("\n");
    assert.ok(body.length > 24000);
    const out = condenseText(body, "git diff");
    assert.ok(out.includes("[harness: diff summary"), out.slice(-200));
    assert.ok(out.includes("src/f0.ts +1 -1"), out.slice(0, 400));
    assert.ok(out.includes("700 files changed, +700 -700"));
    assert.ok(!out.includes("const a0 = 1"), "line bodies are not kept");
    assert.ok(out.length < body.length / 5);
  });

  it("never condenses a read result the host already truncated", () => {
    const body = Array.from({ length: 300 }, (_, i) => row(i)).join("\n");
    const event = { status: "completed", tool: "read", result: { content: [{ type: "text", text: body }] } };
    handleToolResult(event, "sid-read");
    assert.equal(event.result.content[0].text, body);
  });
});
