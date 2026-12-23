import { describe, it } from "node:test";
import assert from "node:assert/strict";

const { modelsStatusLines, autosyncGate, shellQuote, autosyncAutomation,
  automationReconcile, jobWorkerStatus, agentReachArgv, permissionShellCandidates, recallSignature,
  recallAlreadyCovered, recallNormalize, recallInSession, orderSkills, skillKey,
  dedupeSkills, pluginActive, manageNeedsConfirm, manageValidationError,
  sweepStaleWorkers } = await import(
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

describe("native automation helpers", () => {
  it("shell-quotes spaces and single quotes", () => {
    assert.equal(shellQuote("/tmp/plain"), "/tmp/plain");
    assert.equal(shellQuote("/home/me/My Project"), "'/home/me/My Project'");
    assert.equal(shellQuote("it's here"), "'it'\\''s here'");
    assert.equal(shellQuote(""), "''");
  });

  it("builds the five-minute native autosync shell spec", () => {
    const spec = autosyncAutomation("/home/me/My Project");
    assert.equal(spec.name, "harness-autosync");
    assert.equal(spec.directory, "/home/me/My Project");
    assert.deepEqual(spec.trigger, { type: "every", every: "5 minutes" });
    assert.equal(spec.action.type, "shell");
    assert.match(spec.action.command, /--root '\/home\/me\/My Project'/);
    assert.match(spec.action.command, /models sync --auto/);
    assert.match(spec.action.command, /usage ingest --quiet/);
    assert.equal(spec.timeout, "2 minutes");
  });

  it("reconciles absent, matching, paused and stale active automations", () => {
    const spec = autosyncAutomation("/proj");
    assert.deepEqual(automationReconcile([], spec), { action: "create", deleteIds: [] });
    const matching = { id: "aut_1", name: spec.name, status: "active", ...spec };
    assert.deepEqual(automationReconcile([matching], spec), { action: "none", deleteIds: [] });
    const paused = { id: "aut_2", name: spec.name, status: "paused", ...spec, action: { type: "shell", command: "old" } };
    assert.deepEqual(automationReconcile([paused], spec), { action: "none", deleteIds: [] });
    const stale = { id: "aut_3", name: spec.name, status: "active", ...spec, trigger: { type: "every", every: "1 hour" } };
    assert.deepEqual(automationReconcile([stale], spec), { action: "recreate", deleteIds: ["aut_3"] });
    const other = { ...spec, id: "aut_4", name: "user-timer", status: "active" };
    assert.deepEqual(automationReconcile([other], spec), { action: "create", deleteIds: [] });
  });
});

describe("native job status mapping", () => {
  it("maps terminal and running statuses, ignores the rest", () => {
    assert.equal(jobWorkerStatus("completed"), "done");
    assert.equal(jobWorkerStatus("error"), "error");
    assert.equal(jobWorkerStatus("cancelled"), "error");
    assert.equal(jobWorkerStatus("running"), "running");
    assert.equal(jobWorkerStatus("queued"), "");
    assert.equal(jobWorkerStatus(""), "");
  });
});

describe("permission review candidates", () => {
  it("accepts only simple shell commands on an ask decision", () => {
    assert.deepEqual(
      permissionShellCandidates("shell", "ask", ["HARNESS_MOCK=1 python -m pytest -q", "nl -ba README.md"]),
      ["HARNESS_MOCK=1 python -m pytest -q", "nl -ba README.md"],
    );
    assert.equal(permissionShellCandidates("shell", "allow", ["ls"]), null);
    assert.equal(permissionShellCandidates("shell", "deny", ["ls"]), null);
    assert.equal(permissionShellCandidates("edit", "ask", ["ls"]), null);
  });

  it("leaves composite, redirected or empty resources to the host scanner", () => {
    for (const r of [
      "ls && rm -rf /", "cat a > b", "echo $(rm x)",
      "for f in *; do echo $f; done", "awk '{print $1}' f | sort", "ls (x)",
    ]) {
      assert.equal(permissionShellCandidates("shell", "ask", [r]), null, r);
    }
    assert.equal(permissionShellCandidates("shell", "ask", []), null);
    assert.equal(permissionShellCandidates("shell", "ask", [42]), null);
    assert.equal(permissionShellCandidates("shell", "ask", ["   "]), null);
  });
});

describe("agent_reach read-only argv validation", () => {
  it("builds argv for channels and version", () => {
    assert.deepEqual(agentReachArgv({ action: "channels" }), { ok: true, argv: ["agent-reach", "channels"] });
    assert.deepEqual(agentReachArgv({ action: "version" }), { ok: true, argv: ["agent-reach", "version"] });
  });

  it("builds argv for read and search without a shell", () => {
    assert.deepEqual(
      agentReachArgv({ action: "read", url: "https://example.com/path?q=1" }),
      { ok: true, argv: ["agent-reach", "read", "https://example.com/path?q=1"] },
    );
    assert.deepEqual(
      agentReachArgv({ action: "read", url: "http://example.com/a b" }),
      { ok: true, argv: ["agent-reach", "read", "http://example.com/a b"] },
    );
    assert.deepEqual(
      agentReachArgv({ action: "search", channel: "reddit", query: "rust async", limit: 5 }),
      { ok: true, argv: ["agent-reach", "reddit", "search", "rust async", "--limit", "5"] },
    );
    assert.deepEqual(
      agentReachArgv({ action: "search", channel: "hacker-news", query: "sqlite" }),
      { ok: true, argv: ["agent-reach", "hacker-news", "search", "sqlite"] },
    );
  });

  it("rejects invalid URLs, channels, queries and limits", () => {
    for (const url of ["", "   ", "ftp://example.com/x", "file:///etc/passwd",
      "javascript:alert(1)", "not a url", "-https://example.com", " -https://example.com"]) {
      assert.equal(agentReachArgv({ action: "read", url }).ok, false, url);
    }
    assert.equal(agentReachArgv({ action: "read", url: 123 }).ok, false);
    assert.equal(agentReachArgv({ action: "read" }).ok, false);

    for (const channel of ["", "Reddit", "reddit/top", "-reddit", "9gag", "a_b", "reddit search"]) {
      assert.equal(agentReachArgv({ action: "search", channel, query: "x" }).ok, false, channel);
    }
    assert.equal(agentReachArgv({ action: "search", channel: 42, query: "x" }).ok, false);
    for (const query of ["", "   ", "-flag", " -flag", "line\nbreak", 12]) {
      assert.equal(agentReachArgv({ action: "search", channel: "reddit", query }).ok, false, String(query));
    }
    for (const limit of [0, 21, -1, 1.5, "5", NaN, Infinity, null]) {
      assert.equal(agentReachArgv({ action: "search", channel: "reddit", query: "x", limit }).ok, false, String(limit));
    }
    assert.equal(agentReachArgv({ action: "search", channel: "reddit", query: "x", limit: 1 }).ok, true);
    assert.equal(agentReachArgv({ action: "search", channel: "reddit", query: "x", limit: 20 }).ok, true);
  });

  it("only permits read-only actions and rejects flag-like values", () => {
    for (const action of ["setup", "add", "remove", "login", "logout", "update", "configure",
      "uninstall", "browser", "skill", "check", "install", "-version", ""]) {
      assert.equal(agentReachArgv({ action }).ok, false, action);
    }
    assert.equal(agentReachArgv({ action: 1 }).ok, false);
    assert.equal(agentReachArgv(null).ok, false);
    assert.equal(agentReachArgv([]).ok, false);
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
