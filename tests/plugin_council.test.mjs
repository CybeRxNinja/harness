import { describe, it } from "node:test";
import assert from "node:assert/strict";

const { councilLines, councilArgs, councilAnswers } = await import(
  "../harness/plugin/harness.ts"
);

const DOC = {
  topic: "plan-auth",
  round: 2,
  model: "kilo/nvidia/nemotron-3-ultra-550b-a55b:free",
  seats: [
    {
      role: "panel-lead",
      pin: "kilo/nvidia/nemotron-3-ultra-550b-a55b:free#max",
      model: "kilo/nvidia/nemotron-3-ultra-550b-a55b:free",
      variant: "max",
      tier: "strong",
      free: true,
      strengths: ["reasoning", "code"],
      released: "2026-08-01",
      wins: 2,
      losses: 0,
      streak: 2,
      health: "ok",
    },
    {
      role: "panel-skeptic",
      pin: "kilo/nvidia/nemotron-3-ultra-550b-a55b:free#medium",
      model: "kilo/nvidia/nemotron-3-ultra-550b-a55b:free",
      variant: "medium",
      tier: "strong",
      strengths: ["review"],
      released: "",
      wins: 0,
      losses: 2,
      streak: -2,
      health: "failed",
      reason: "provider.quota: no credits",
    },
  ],
  verdict: {
    round: 2, role: "panel-lead", pin: "kilo/nvidia/nemotron-3-ultra-550b-a55b:free#max",
    wins: 2, ballots: 3, voters: 3,
  },
  warnings: ["ignored vote 'x': no seat"],
};

describe("council formatting", () => {
  it("shows the model, variant, profile and vote record", () => {
    const text = councilLines(DOC);
    assert.match(text, /council plan-auth · round 2 · 2 variant seat\(s\) of kilo\/nvidia\/nemotron-3-ultra-550b-a55b:free/);
    assert.match(text, /round 2 verdict: panel-lead \(kilo\/nvidia\/nemotron-3-ultra-550b-a55b:free#max\) took 2\/3 win\(s\) from 3 voter\(s\)/);
    assert.match(text, /variant max/);
    assert.match(text, /variant medium/);
    assert.match(text, /reasoning\+code/);
    assert.match(text, /released 2026-08-01/);
    assert.match(text, /W2\/L0/);
    assert.match(text, /W0\/L2/);
    assert.match(text, /NOT WORKING: provider\.quota/);
    assert.match(text, /warning: ignored vote/);
    assert.doesNotMatch(text, /undefined/);
    assert.doesNotMatch(text, /retired|collusion|swapped/);
  });

  it("tells the orchestrator to cross-check the variants blind", () => {
    const text = councilLines(DOC);
    assert.match(text, /same question independently/);
    assert.match(text, /scores the others anonymously/);
    assert.match(text, /never judges its own answer/);
    assert.match(text, /voter>target=win\|loss\|tie/);
    assert.match(text, /fewer than two voters/);
  });

  it("answers instead of throwing on an empty roster", () => {
    assert.match(councilLines({ seats: [] }), /council has no seats/);
    assert.match(councilLines({}), /council has no seats/);
    assert.match(councilLines({ seats: [] }), /models\.model/);
  });
});

describe("council argv", () => {
  it("passes votes and puts the nargs=* roles flag last", () => {
    const args = councilArgs("/repo", {
      topic: "plan-auth",
      size: 2,
      votes: ["panel-lead>panel-peer=win", " "],
      roles: ["panel-lead", "panel-peer"],
    });
    assert.deepEqual(args.slice(0, 7),
      ["python3", "-m", "harness", "--root", "/repo", "models", "council"]);
    assert.ok(args.includes("--topic") && args.includes("plan-auth"));
    assert.ok(args.includes("--size") && args.includes("2"));
    assert.deepEqual(args.slice(args.indexOf("--vote"), args.indexOf("--vote") + 2),
      ["--vote", "panel-lead>panel-peer=win"]);
    assert.equal(args.at(-3), "--roles");
    assert.deepEqual(args.slice(-2), ["panel-lead", "panel-peer"]);
    assert.equal(args.filter((a) => a === "--vote").length, 1, "blank votes are dropped");
  });

  it("omits roles when none are asked for", () => {
    const args = councilArgs("/repo", { topic: "x" });
    assert.equal(args.includes("--roles"), false);
  });

  it("sends judge answers on stdin and keeps --roles last", () => {
    const args = councilArgs("/repo", {
      topic: "x",
      answers: [{ role: "panel-lead", text: "a plan" }],
      roles: ["panel-lead", "panel-peer"],
    });
    const at = args.indexOf("--answers");
    assert.deepEqual(args.slice(at, at + 2), ["--answers", "-"]);
    assert.ok(at < args.indexOf("--roles"), "--answers takes one value, roles last");
    assert.deepEqual(args.slice(-3), ["--roles", "panel-lead", "panel-peer"]);
  });

  it("serializes only well-formed answers for the judge pass", () => {
    const payload = councilAnswers({
      answers: [
        { role: "panel-lead", text: "a" },
        { role: "", text: "no seat" },
        { role: "panel-peer", text: "" },
      ],
    });
    assert.deepEqual(JSON.parse(payload), [{ role: "panel-lead", text: "a" }]);
    assert.equal(councilAnswers({}), "");
    assert.equal(councilAnswers({ answers: [] }), "");
  });
});
