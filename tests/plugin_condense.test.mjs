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

  it("never condenses a read result the host already truncated", () => {
    const body = Array.from({ length: 300 }, (_, i) => row(i)).join("\n");
    const event = { status: "completed", tool: "read", result: { content: [{ type: "text", text: body }] } };
    handleToolResult(event, "sid-read");
    assert.equal(event.result.content[0].text, body);
  });
});
