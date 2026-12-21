import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, mkdir, writeFile, symlink, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

const { skillFrontmatter, skillTargetPath, skillRealTarget } = await import(
  "../harness/plugin/harness.ts"
);

describe("skill frontmatter", () => {
  it("folds a block scalar instead of indexing the literal '>-'", () => {
    const fm = skillFrontmatter(
      "---\nname: x\ndescription: >-\n  Use when the parser\n  rejects a block scalar.\n---\nbody"
    );
    assert.equal(fm.name, "x");
    assert.equal(fm.description, "Use when the parser rejects a block scalar.");
  });

  it("strips matching quotes and keeps an inline value", () => {
    const fm = skillFrontmatter('---\nname: y\ndescription: "a: b"\n---\n');
    assert.equal(fm.description, "a: b");
    assert.equal(skillFrontmatter("no frontmatter").name, undefined);
  });
});

describe("skill path boundary", () => {
  it("accepts files inside the skill dir and rejects escapes", () => {
    assert.equal(skillTargetPath("/a/b/skill", "references/x.md"),
      "/a/b/skill/references/x.md");
    assert.equal(skillTargetPath("/a/b/skill", "./references/../x.md"),
      "/a/b/skill/x.md");
    assert.equal(skillTargetPath("/a/b/skill", "../skill-evil/x"), "",
      "a sibling sharing the name prefix is outside the skill");
    assert.equal(skillTargetPath("/a/b/skill", "/etc/passwd"), "");
    assert.equal(skillTargetPath("/a/b/skill", ".."), "");
    assert.equal(skillTargetPath("/a/b/skill", ""), "");
  });
});

describe("skill symlink boundary (B5)", () => {
  it("allows real files inside the skill dir and rejects symlinks that escape", async () => {
    const root = await mkdtemp(join(tmpdir(), "harness-skill-real-"));
    try {
      const base = join(root, "skill");
      const refs = join(base, "references");
      await mkdir(refs, { recursive: true });
      const inside = join(refs, "ok.md");
      await writeFile(inside, "inside body");
      const outside = join(root, "outside.txt");
      await writeFile(outside, "outside secret");
      const leakFile = join(refs, "leak.md");
      await symlink(outside, leakFile);
      const leakDir = join(base, "evildir");
      await symlink(root, leakDir);

      const realInside = await skillRealTarget(base, inside);
      assert.ok(realInside.endsWith(join("references", "ok.md")), realInside);
      assert.equal(await skillRealTarget(base, leakFile), "");
      assert.equal(await skillRealTarget(base, join(leakDir, "outside.txt")), "");
      assert.equal(await skillRealTarget(base, join(refs, "missing.md")), "");
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
});
