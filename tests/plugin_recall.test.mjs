import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, mkdir, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

const { recallFacts } = await import("../harness/plugin/harness.ts");

describe("memory_recall reads the curated lessons file", () => {
  let dir;

  before(async () => {
    dir = await mkdtemp(join(tmpdir(), "harness-recall-"));
    await mkdir(join(dir, ".opencode", "harness"), { recursive: true });
    await writeFile(
      join(dir, ".opencode", "harness", "MEMORY.md"),
      "# MEMORY.md\n- [blocked] tv.techjail.net challenges datacenter egress IPs\n- [lesson] keep the catalogue in the repo\n",
    );
  });

  after(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  it("returns the curated lesson when the facts table has nothing", async () => {
    const out = await recallFacts("why does techjail block datacenter requests", dir, "ses_recall_test");
    assert.match(out, /lesson:/);
    assert.match(out, /datacenter egress IPs/);
  });

  it("does not answer a junk one-character query with lessons", async () => {
    const out = await recallFacts("x", dir, "ses_recall_junk");
    assert.equal(out, "");
  });

  it("does not fall back to unrelated lessons when a substantive query matches nothing", async () => {
    const out = await recallFacts("postgresql vacuum tuning parameters", dir, "ses_recall_nomatch");
    assert.equal(out, "");
  });
});
