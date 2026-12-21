import { describe, it } from "node:test";
import assert from "node:assert/strict";

const { modelsStatusLines, autosyncGate, recallSignature, recallAlreadyCovered,
  recallNormalize, recallInSession, orderSkills, skillKey, dedupeSkills,
  pluginActive, manageNeedsConfirm, manageValidationError, sweepStaleWorkers } = await import(
  "../harness/plugin/harness.ts"
);

const STATUS = {
  counts: { available: 10, free: 3, strong_free: 1 },
  sync: { age_s: 120, stale: false, last_error: "" },
  recent: [
    {
      model: "kilo/nvidia/nemotron-3-ultra-550b-a55b:free",
      tier: "strong",
      free: true,
    },
    {
      model: "opencode/withdrawn-free",
      tier: "strong",
      free: true,
    },
  ],
  providers: [
    {
      provider: "kilo",
      quota: { exhausted: true, remaining_day: 0, note: "free: 200 requests/hour/IP" },
    },
  ],
  warnings: ["no models — run `harness models sync`"],
};

describe("models_status formatting", () => {
  it("prints counts, strong-free models, quota and warnings", () => {
    const text = modelsStatusLines(STATUS);
    assert.match(text, /10 available, 3 free, 1 strong-free/);
    assert.match(text, /strong-free: kilo\/nvidia\/nemotron/);
    assert.match(text, /quota kilo/);
    assert.match(text, /warning: no models/);
    assert.doesNotMatch(text, /undefined/);
    // No routing vocabulary: only the inventory this install can name.
    assert.doesNotMatch(text, /verified|NOT WORKING|unchecked/);
  });

  it("never prints undefined for an empty status and caps at 15 lines", () => {
    const text = modelsStatusLines({ counts: {}, sync: {}, recent: [], providers: [], warnings: Array(30).fill("w") });
    assert.doesNotMatch(text, /undefined/);
    assert.ok(text.split("\n").length <= 15);
  });

  it("handles a missing response", () => {
    assert.equal(modelsStatusLines(null), "models_status: empty response");
  });
});

describe("memory recall dedupe", () => {
  it("treats word order and punctuation as the same question", () => {
    assert.equal(recallSignature("Auth token, refresh?"),
      recallSignature("refresh auth token"));
    assert.equal(recallSignature("a b"), "");
  });

  it("refuses a repeat, and a narrower subset of an earlier question", () => {
    const seen = [recallSignature("auth token refresh design")];
    assert.equal(recallAlreadyCovered("refresh auth token", seen), true);
    assert.equal(recallAlreadyCovered("auth refresh", seen), true);
    assert.equal(recallAlreadyCovered("database migration", seen), false);
  });

  it("does not treat a broader question as already answered", () => {
    const seen = [recallSignature("auth refresh")];
    assert.equal(recallAlreadyCovered("auth refresh database", seen), false);
  });
});

describe("memory recall skips what the session already shows", () => {
  const transcript = recallNormalize(
    "We decided: the plugin loader needs codemode false\nso the tool stays visible."
  );

  it("matches a fact regardless of case, source tag and punctuation", () => {
    assert.equal(recallInSession("- [decision] The plugin loader needs codemode false", transcript), true);
    assert.equal(recallInSession("- [turn] plugin loader, needs CODEMODE false!", transcript), true);
  });

  it("does not match a fact the transcript never carried", () => {
    assert.equal(recallInSession("- [chat] unrelated fact about socks", transcript), false);
  });

  it("never matches short generic fragments, or an empty transcript", () => {
    assert.equal(recallInSession("- [turn] tests pass", transcript), false);
    assert.equal(recallInSession("- [turn] The plugin loader needs codemode false", ""), false);
  });
});

describe("skills_list ordering", () => {
  it("lists a ranked skill once, then the rest", () => {
    const items = [{ id: "a" }, { id: "b" }, { id: "c" }];
    // matchSkills returns spread copies, not the same object references
    const ranked = [{ ...items[0], score: 3 }, { ...items[1], score: 2 }];
    assert.deepEqual(orderSkills(items, ranked).map((s) => s.id), ["a", "b", "c"]);
  });

  it("keeps the original list when nothing ranked", () => {
    const items = [{ id: "a" }, { id: "b" }];
    assert.equal(orderSkills(items, []), items);
  });
});

describe("plugin scope", () => {
  it("is inert unless the project opted in", () => {
    assert.equal(pluginActive("project", false), false);
    assert.equal(pluginActive("project", true), true);
    assert.equal(pluginActive(undefined, false), false);
    assert.equal(pluginActive("global", false), true);
    assert.equal(pluginActive("OFF", true), false);
  });
});

describe("skill identity", () => {
  it("folds the harness namespace and case", () => {
    assert.equal(skillKey({ id: "harness-Ponytail" }), "ponytail");
    assert.equal(skillKey({ id: "ponytail" }), "ponytail");
    assert.equal(skillKey({ name: "OpenCode" }), "opencode");
  });

  it("keeps the host's own row for a skill listed twice", () => {
    const seed = { id: "harness-ponytail", name: "ponytail" };
    const host = { id: "ponytail", name: "ponytail" };
    assert.deepEqual(dedupeSkills([seed, host]), [host]);
    assert.deepEqual(dedupeSkills([host, seed]), [host]);
  });

  it("leaves distinct skills alone", () => {
    const a = { id: "a" };
    const b = { id: "harness-b" };
    assert.deepEqual(dedupeSkills([a, b]), [a, b]);
  });
});

describe("autosyncGate", () => {
  const fresh = () => ({ sessions: new Set(), lastNoSession: 0 });

  it("runs once per session id, then never again for that id", () => {
    const state = fresh();
    assert.equal(autosyncGate("ses_1", state, 1000, 300000), true);
    assert.equal(autosyncGate("ses_1", state, 2000, 300000), false);
    assert.equal(autosyncGate("ses_2", state, 3000, 300000), true);
  });

  it("with no session id, runs at most once per TTL", () => {
    const state = fresh();
    assert.equal(autosyncGate("", state, 1000, 300000), true);
    assert.equal(autosyncGate(undefined, state, 2000, 300000), false);
    assert.equal(autosyncGate(undefined, state, 1000 + 300000, 300000), true);
  });

  it("caps the session set at 200 and evicts the oldest", () => {
    const state = fresh();
    for (let i = 0; i < 200; i++) assert.equal(autosyncGate(`ses_${i}`, state, i, 1), true);
    assert.equal(state.sessions.size, 200);
    assert.equal(autosyncGate("ses_new", state, 500, 1), true);
    assert.equal(state.sessions.size, 200);
    assert.equal(state.sessions.has("ses_0"), false);
    assert.equal(state.sessions.has("ses_new"), true);
  });
});

describe("manage confirmation gate and validation", () => {
  it("requires confirmation for every mutating action and for global targeting", () => {
    for (const input of [
      { area: "mcp", action: "add" },
      { area: "mcp", action: "remove", name: "srv" },
      { area: "mcp", action: "prune" },
      { area: "plugin", action: "install" },
      { area: "plugin", action: "uninstall" },
      { area: "agents", action: "install" },
      { area: "agents", action: "uninstall" },
      { area: "skills", action: "remove", name: "x" },
      { area: "mcp", action: "list", global: true },
    ]) {
      assert.equal(manageNeedsConfirm(input), true, JSON.stringify(input));
    }
    for (const input of [
      { area: "mcp", action: "list" },
      { area: "plugin", action: "status" },
      { area: "plugin", action: "path" },
      { area: "agents", action: "list" },
      { area: "skills", action: "list" },
    ]) {
      assert.equal(manageNeedsConfirm(input), false, JSON.stringify(input));
    }
  });

  it("rejects flag-smuggling names, commands and urls before spawning", () => {
    assert.match(manageValidationError({ area: "nope", action: "list" }), /unknown area/);
    assert.match(manageValidationError({ area: "mcp", action: "nope" }), /no action/);
    assert.match(manageValidationError({ area: "mcp", action: "remove", name: "-evil" }), /invalid name/);
    assert.match(manageValidationError({ area: "skills", action: "remove", name: "a b" }), /invalid name/);
    assert.match(manageValidationError({ area: "skills", action: "remove" }), /needs a name/);
    assert.match(manageValidationError({ area: "mcp", action: "remove" }), /needs a name/);
    assert.match(manageValidationError({ area: "mcp", action: "add", name: "srv" }), /needs `command`/);
    assert.match(manageValidationError({ area: "mcp", action: "add", name: "srv", command: "x", url: "https://x.test" }), /exactly one/);
    assert.match(manageValidationError({ area: "mcp", action: "add", name: "srv", command: "--config /etc/x" }), /start with '-'/);
    assert.match(manageValidationError({ area: "mcp", action: "add", name: "srv", command: "x\nrm -rf /" }), /control characters/);
    assert.match(manageValidationError({ area: "mcp", action: "add", name: "srv", url: "ftp://x.test" }), /invalid MCP url/);
    assert.match(manageValidationError({ area: "mcp", action: "add", name: "srv", url: "https://" }), /invalid MCP url/);
    assert.match(manageValidationError({ area: "mcp", action: "add", name: "srv", url: "-https://x.test" }), /invalid MCP url/);
    assert.equal(manageValidationError({ area: "mcp", action: "add", name: "srv-1", command: "npx -y pkg" }), "");
    assert.equal(manageValidationError({ area: "mcp", action: "add", name: "srv.1", url: "https://x.test/mcp" }), "");
  });
});

describe("sweepStaleWorkers", () => {
  it("retires child-less rows at the timeout and child rows at twice the timeout", () => {
    const calls = [];
    const db = { run(sql, ...params) { calls.push({ sql, params }); } };
    const before = Math.floor(Date.now() / 1000);
    sweepStaleWorkers(db, 600);
    const after = Math.floor(Date.now() / 1000);
    assert.equal(calls.length, 1);
    assert.match(calls[0].sql, /status='timeout'/);
    assert.match(calls[0].sql, /child IS NULL OR child=''/);
    assert.match(calls[0].sql, /child IS NOT NULL AND child <> ''/);
    assert.equal(calls[0].params.length, 2);
    assert.ok(calls[0].params[0] >= before - 600 && calls[0].params[0] <= after - 600);
    assert.ok(calls[0].params[1] >= before - 1200 && calls[0].params[1] <= after - 1200);
  });

  it("is a no-op for a non-positive timeout and swallows db errors", () => {
    let calls = 0;
    sweepStaleWorkers({ run() { calls += 1; } }, -1);
    assert.equal(calls, 0);
    assert.doesNotThrow(() => sweepStaleWorkers({ run() { throw new Error("busy"); } }, 60));
  });
});
