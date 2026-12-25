import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BUN = shutil.which("bun")
if not BUN:  # the official installer's location, not on every PATH
    _bun = Path.home() / ".bun" / "bin" / "bun"
    BUN = str(_bun) if _bun.exists() else None
NODE = shutil.which("node")

# The native-tool surface the plugin registers, in registration order. One list,
# used by both the smoke test and the degradation matrix, so adding a tool never
# leaves a stale count behind (the suite skipped without bun and drifted).
ALL_TOOLS = [
    "skills_list", "skill_view", "memory_recall", "models_status",
    "pipeline", "risk_check",
    "secret_exec", "manage", "todowrite", "todoread", "agent_reach"]

# Loads the plugin exactly like opencode's plugin host does (default export +
# setup(ctx)) against a recording stub context, then exercises the executors.
SMOKE = r"""
const file = process.argv[2]
const mod: any = await import(file)
const plug = mod.default

const fail = (m: string): never => {
  throw new Error(m)
}
if (typeof plug !== "object" || plug === null) fail("default export is not an object")
if (typeof plug.id !== "string" || plug.id.length === 0) fail("default export has no id")
if (typeof plug.setup !== "function") fail("default export has no setup function")
if ("effect" in plug) fail("default export must use setup, not effect")

// The live server lists built-in skills whose `path` is a virtual /builtin/*.md
// that does not exist on disk — their body only exists in the inline `content`.
const BUILTIN = {
  id: "opencode",
  name: "OpenCode",
  description: "builtin skill",
  path: "/builtin/opencode.md",
  content: "# OpenCode\n\nBuiltin body.",
}

const skills: any[] = [BUILTIN]
const tools: any[] = []
const hooks: string[] = []
const condensed: any[] = []

const ctx: any = {
  location: { directory: process.cwd() },
  options: {},
  skill: {
    list: async () => skills,
    transform: async (cb: any) => {
      await cb({ list: () => skills, add: (s: any) => skills.push(s) })
    },
  },
  tool: {
    transform: async (cb: any) => {
      await cb({ add: (t: any) => tools.push(t) })
    },
    hook: async (name: string, fn: any) => {
      hooks.push(`tool:${name}`)
      // condense probes target the execute.after hook only: execute.before
      // tracks worker rows and must not see tool-result shapes
      if (name !== "execute.after") return
      const big = Array.from({ length: 400 }, (_, i) => `line ${i % 2} ${"x".repeat(40)}`)
      const ok = { status: "completed", result: { content: [{ type: "text", text: big.join("\n") }] } }
      await fn(ok)
      condensed.push(ok.result.content[0].text.length < big.join("\n").length)
      const err = "Traceback (most recent call last):\n" + "y".repeat(9000)
      const bad = { status: "error", result: { content: [{ type: "text", text: err }] } }
      await fn(bad)
      condensed.push(bad.result.content[0].text.length === err.length)
    },
  },
  session: {
    hook: async (name: string, fn: any) => {
      hooks.push(`session:${name}`)
      await fn({ sessionID: "ses_smoke", system: [] })
    },
  },
}

const returned = await plug.setup(ctx)
if (returned !== undefined && typeof returned !== "function") {
  fail(`setup returned ${typeof returned}; the host would call it as a cleanup function`)
}

// every registered tool must be callable and answer with a content string
const seeds = skills.filter((s: any) => s.id !== "opencode")
const execs: any = {}
for (const t of tools) {
  const input =
    t.name === "skill_view" ? { id: seeds[0]?.id ?? "missing" } : t.name === "memory_recall" ? { query: "smoke" } : {}
  // no sessionID on purpose: nothing here may write to a real project store
  const out = await t.execute(input, {})
  execs[t.name] = typeof out?.content
}

// skill_view must never surface a raw ENOENT: a virtual builtin path falls back
// to the inline content, and a missing reference file answers with text.
const sv = tools.find((t: any) => t.name === "skill_view")
const tryExec = async (input: any): Promise<any> => {
  try {
    const out = await sv.execute(input, {})
    return { ok: true, text: String(out?.content ?? "") }
  } catch (e: any) {
    return { ok: false, text: String(e?.message ?? e) }
  }
}
const views = {
  builtin: await tryExec({ id: "opencode" }),
  builtinRef: await tryExec({ id: "opencode", path: "references/nope.md" }),
  unknown: await tryExec({ id: "does-not-exist" }),
  noId: await tryExec({}),
}

console.log(
  JSON.stringify({
    id: plug.id,
    returned: returned === undefined ? null : "function",
    skills: seeds.map((s: any) => ({ id: s.id, path: typeof s.path, content: typeof s.content })),
    views,
    tools: tools.map((t: any) => ({
      name: t.name,
      input: t.input?.type,
      execute: typeof t.execute,
      direct: t.options?.codemode === false,
    })),
    execs,
    hooks,
    condensed,
  }),
)
"""


# Feature matrix: drives every registered feature against a stub ctx backed by a
# real .opencode/harness/sessions.db (facts) and a virtual builtin skill, then
# prints what each feature did.
FEATURES = r"""
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs"
import { join, resolve } from "node:path"
import { Database } from "bun:sqlite"

const file = process.argv[2]
const plug: any = (await import(file)).default

// Scratch confinement: every fixture dir lives in the PROJECT under
// .opencode/temp/ (cwd is REPO_ROOT — the runner sets it), never the
// system temp, where these used to pile up unmanaged. fixture() tracks them
// so the reaper at the end can remove all of them even though `drift` is
// block-scoped; a crashed run is swept by tests/conftest.py.
const SCRATCH = (() => {
  const base = resolve(process.cwd(), ".opencode", "temp")
  mkdirSync(base, { recursive: true })
  return base
})()
const scratchDirs: string[] = []
const fixture = (prefix: string): string => {
  const d = mkdtempSync(join(SCRATCH, prefix))
  scratchDirs.push(d)
  // Opted-in project: the plugin is inert without `.opencode/harness.jsonc`
  // (or the state dir), and these fixtures exercise the active path.
  mkdirSync(join(d, ".opencode"), { recursive: true })
  writeFileSync(join(d, ".opencode", "harness.jsonc"), "{}\n")
  return d
}

const BUILTIN = {
  id: "opencode",
  name: "OpenCode",
  description: "Built in. " + "word ".repeat(80),
  path: "/builtin/opencode.md",
  content: "BUILTIN BODY",
}

function makeCtx(dir: string, skillList?: any) {
  const skills: any[] = skillList === undefined ? [BUILTIN] : []
  const tools: any[] = []
  const hooks: any = {}
  const ctx: any = {
    location: { directory: dir },
    options: {},
    skill: {
      list: skillList ?? (async () => skills),
      transform: async (cb: any) => { await cb({ list: () => skills, add: (s: any) => skills.push(s) }) },
    },
    tool: {
      transform: async (cb: any) => { await cb({ add: (t: any) => tools.push(t) }) },
      hook: async (n: string, fn: any) => { hooks[`tool:${n}`] = fn },
    },
    session: { hook: async (n: string, fn: any) => { hooks[`session:${n}`] = fn } },
  }
  return { ctx, skills, tools, hooks }
}

function makeDb(dir: string, rows: string[][]) {
  mkdirSync(join(dir, ".opencode", "harness"), { recursive: true })
  const db = new Database(join(dir, ".opencode", "harness", "sessions.db"))
  db.run("CREATE TABLE facts(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, source TEXT, ts INTEGER)")
  rows.forEach(([text, source], i) => db.run("INSERT INTO facts(text,source,ts) VALUES(?,?,?)", text, source, i + 1))
  db.close()
}

const dir = fixture("harness-plugin-")
makeDb(dir, [
  ["The plugin loader needs codemode false or the tool stays invisible", "chat"],
  ["unrelated fact about socks", "chat"],
])

const s = makeCtx(dir)
const tmpdirBefore = String(process.env.TMPDIR ?? "")
await plug.setup(s.ctx)
// executable proof of temp confinement: setup() must retarget the process
// tree's TMPDIR into a .opencode/temp/ path (children inherit it)
const tmpdirConfined =
  String(process.env.TMPDIR ?? "") !== tmpdirBefore &&
  String(process.env.TMPDIR ?? "").includes(join(".opencode", "temp"))
const tools: any = Object.fromEntries(s.tools.map((t: any) => [t.name, t]))
const call = async (name: string, input?: any, context?: any): Promise<string> => {
  try {
    const o = await tools[name].execute(input ?? {}, context ?? {})
    return String(o?.content ?? "")
  } catch (e: any) {
    return `THREW ${e?.message ?? e}`
  }
}

const out: any = {}
out.tmpdirConfined = tmpdirConfined
// the full registration list: the degradation cases assert against THIS
// instead of a hard-coded number, so a new tool cannot silently skew them
out.toolCount = s.tools.length
out.toolNames = s.tools.map((t: any) => t.name)
// temp redirect: opencode's shell tool runs the SAME input object the
// execute.before hook received, so the hook rewrites a system temp path in
// place — the exact /tmp/scratchpad case that defeated TMPDIR confinement
{
  const before = s.hooks["tool:execute.before"]
  const probe: any = { tool: "shell", sessionID: "ses_probe", id: "call_redirect",
    input: { command: "mkdir -p /tmp/opencode/scratchpad && cd /tmp/opencode/scratchpad" } }
  await before(probe)
  out.tempRedirect = String(probe.input.command)
  // a NAME that merely starts with /tmp is not the temp dir: leave it alone
  const keep: any = { tool: "shell", sessionID: "ses_probe", id: "call_keep",
    input: { command: "cat /tmpfile && echo ok" } }
  await before(keep)
  out.tempKeep = String(keep.input.command)
  // and another tool's input is never rewritten
  const rd: any = { tool: "read", sessionID: "ses_probe", id: "call_read",
    input: { filePath: "/tmp/notes.txt" } }
  await before(rd)
  out.tempReadUntouched = String(rd.input.filePath)
}
out.seedCount = s.skills.filter((x: any) => String(x.id).startsWith("harness-")).length
// activation is idempotent: a reload must not duplicate the seeds
const before = s.skills.length
await plug.setup(s.ctx)
out.seedIdempotent = s.skills.length === before && s.skills.length === out.seedCount + 1

// A skill the host already advertises from its own directory must not be
// registered again under the harness- namespace: that duplicate was the second
// row skills_list showed for every host skill (`ponytail` + `harness-ponytail`).
{
  const host = makeCtx(fixture("harness-plugin-host-"))
  const arr: any[] = [BUILTIN, {
    id: "ponytail", name: "ponytail", description: "host copy of ponytail",
    path: "builtin/ponytail/SKILL.md", content: "HOST COPY",
  }]
  host.ctx.skill = {
    list: async () => arr,
    transform: async (cb: any) => { await cb({ list: () => arr, add: (x: any) => arr.push(x) }) },
  }
  await plug.setup(host.ctx)
  out.hostSeedDupes = arr.filter((x: any) => x.id === "harness-ponytail").length
  const ht: any = Object.fromEntries(host.tools.map((t: any) => [t.name, t]))
  out.hostList = String((await ht.skills_list.execute({}, {})).content)
}

// The same skill under two ids is listed once, and the host's own id wins.
{
  const dup = makeCtx(dir, async () => [
    { id: "harness-ponytail", name: "ponytail", description: "seed copy", path: "seed/ponytail/SKILL.md", content: "" },
    { id: "ponytail", name: "ponytail", description: "host copy", path: "host/ponytail/SKILL.md", content: "" },
  ])
  await plug.setup(dup.ctx)
  const dt: any = Object.fromEntries(dup.tools.map((t: any) => [t.name, t]))
  const listed = String((await dt.skills_list.execute({}, {})).content)
  out.dedupeRows = listed.split("\n").filter((l: string) => l.includes("ponytail")).length
  out.dedupeHarnessId = /harness-ponytail/.test(listed)
  out.dedupeFirst = listed.split("\n")[0]
}

out.listed = await call("skills_list")
out.firstLine = out.listed.split("\n")[0]
out.hasCount = /\(\d+ skills/.test(out.listed)

out.recallHit = await call("memory_recall", { query: "plugin loader" })
out.recallMiss = await call("memory_recall", { query: "zebra" })
out.recallNoTerms = await call("memory_recall", { query: "a b" })
out.recallEmpty = await call("memory_recall", {})
out.recallNull = await call("memory_recall", { query: null })

// A fact already visible in this session's messages is not recalled again;
// an unrelated fact still is.
{
  const ctxHook = s.hooks["session:context"]
  out.recallCtxHook = typeof ctxHook
  if (ctxHook) {
    await ctxHook({ sessionID: "ses_ctx", messages: [
      { role: "user", content: "we already covered: unrelated fact about socks" },
    ] })
    const rt: any = s.tools.find((t: any) => t.name === "memory_recall")
    out.recallInContext = String((await rt.execute({ query: "socks" }, { sessionID: "ses_ctx" }))?.content ?? "")
    out.recallNotInContext = String((await rt.execute({ query: "codemode" }, { sessionID: "ses_ctx" }))?.content ?? "")
  }
}

out.viewBuiltin = await call("skill_view", { id: "opencode" })
out.viewByname = await call("skill_view", { id: "OpenCode" })
out.viewNoId = await call("skill_view", {})
out.viewUnknown = await call("skill_view", { id: "nope" })
out.viewMissingRef = await call("skill_view", { id: "opencode", path: "references/x.md" })
out.viewTraversal = await call("skill_view", { id: "opencode", path: "../../../../etc/passwd" })

// skill.list() unusable -> both tools fall back to the bundled seeds on disk
const f = makeCtx(dir, async () => { throw new Error("boom") })
await plug.setup(f.ctx)
const ftools: any = Object.fromEntries(f.tools.map((t: any) => [t.name, t]))
out.seedList = await (async () => {
  try { return String((await ftools.skills_list.execute({}, {})).content) } catch (e: any) { return `THREW ${e?.message ?? e}` }
})()
out.seedView = await (async () => {
  try { return String((await ftools.skill_view.execute({ id: "harness-using-agent-skills" }, {})).content).slice(0, 40) } catch (e: any) { return `THREW ${e?.message ?? e}` }
})()

// condensing: oversized success shrinks, errors and small bodies pass through
const cond = s.hooks["tool:execute.after"]
const mk = (text: string, status = "completed") => ({ status, result: { content: [{ type: "text", text }] } })
const big = Array.from({ length: 300 }, (_, i) => `row ${i} ${"y".repeat(30)}`).join("\n")
const ok = mk(big)
await cond(ok)
out.condenseShrank = ok.result.content[0].text.length < big.length
out.condenseMarker = ok.result.content[0].text.slice(-130)
out.condenseKeepsHeadTail = ok.result.content[0].text.startsWith("row 0 ") && ok.result.content[0].text.includes("row 299 ")
const err = mk(`${big}\nTraceback (most recent call last):`)
await cond(err)
out.condenseKeepsError = err.result.content[0].text === `${big}\nTraceback (most recent call last):`
const small = mk("tiny")
await cond(small)
out.condenseKeepsSmall = small.result.content[0].text === "tiny"
const errored = mk(big, "error")
await cond(errored)
out.condenseKeepsErrorStatus = errored.result.content[0].text === big
let threw: string | null = null
for (const e of [undefined, null, {}, { status: "completed" }, { status: "completed", result: {} }, { status: "completed", result: { content: "x" } }]) {
  try { await cond(e) } catch (x: any) { threw = String(x?.message ?? x) }
}
out.condenseTolerant = threw

// compaction brief: newest durable facts ride into the compaction system prompt
const comp = s.hooks["session:compaction"]
const ev: any = { sessionID: "ses_abcdef123456", model: {}, system: [], messages: [] }
await comp(ev)
out.briefCount = ev.system.length
out.brief = String(ev.system[0]?.text ?? "")
await comp(ev)
out.briefIdempotent = ev.system.length
for (const bad of [undefined, null, {}, { sessionID: "ses_x", system: "nope" }]) {
  try { await comp(bad) } catch (e: any) { out.briefThrew = String(e?.message ?? e) }
}
out.briefThrew = out.briefThrew ?? null

// ---- the todo space: opencode 2.x ships no todo tool, so the plan lives in the
// HARNESS store (the table the sidebar panel reads) instead of a tool-private
// copy that nothing else can see. ----
const TODO_SID = "ses_todo_smoke"
const tctx = { sessionID: TODO_SID }
out.todoNoSession = await call("todowrite", { todos: [{ content: "x", status: "pending" }] })
out.todoWrite = await call("todowrite", { todos: [
  { content: "first thing", status: "completed" },
  { content: "second thing", status: "in_progress" },
  { content: "third thing", status: "pending" },
] }, tctx)
out.todoRead = await call("todoread", {}, tctx)
out.todoReadEmpty = await call("todoread", {}, { sessionID: "ses_no_todos_yet" })
out.todoGarbage = await call("todowrite", { todos: ["nope", null, { status: "pending" }] }, tctx)
// the write REPLACES the list, drops blank rows, and ignores a stranger's session
out.todoReplace = await (async () => {
  await tools.todowrite.execute({ todos: [
    { content: "only this", status: "pending" },
    { content: "   ", status: "pending" },
  ] }, tctx)
  await call("todowrite", { todos: [{ content: "other session row", status: "pending" }] }, { sessionID: "ses_other" })
  return call("todoread", {}, tctx)
})()
// rows really are in the harness store, keyed by the opencode session id
{
  const tdb = new Database(join(dir, ".opencode", "harness", "sessions.db"))
  out.todoRows = tdb.query("SELECT session, text, status FROM todos ORDER BY id").all()
  tdb.close()
}
// open todos ride into the compaction brief: a compaction destroys the
// transcript, and a plan that only lives in the transcript goes with it
{
  const evT: any = { sessionID: TODO_SID, system: [] }
  await s.hooks["session:compaction"](evT)
  out.briefWithTodos = String(evT.system[0]?.text ?? "")
}
// a todo tool with no session at all must answer, not write or throw
out.todoBare = await call("todoread", {})

// no facts yet -> no brief, no throw
const emptyDir = fixture("harness-plugin-empty-")
const e2 = makeCtx(emptyDir)
await plug.setup(e2.ctx)
const ev2: any = { sessionID: "ses_none", system: [] }
await e2.hooks["session:compaction"](ev2)
out.briefWithoutFacts = ev2.system.length

// ---- future-host degradation: every ctx.* API may be renamed/removed by an
// opencode upgrade. setup must NEVER throw, and each loss must cost only its
// own feature. ----
const baseCtx = (over: any) => {
  const s = makeCtx(dir)
  const merged: any = { ...s.ctx, ...over }
  return { s, ctx: merged }
}
const setupOk = async (ctx: any): Promise<boolean> => {
  try { await plug.setup(ctx); return true } catch { return false }
}

// missing skill.transform: tools + hooks still register
{
  const { s, ctx } = baseCtx({ skill: { list: async () => [] } })
  out.degradeNoSkillTransform = await setupOk(ctx)
  out.degradeNoSkillTransformTools = s.tools.length
  out.degradeNoSkillTransformHooks = Object.keys(s.hooks).length
}
// missing tool.transform: seeding + hooks still register
{
  const { s, ctx } = baseCtx({ tool: { hook: async (n: string, fn: any) => { s.hooks[`tool:${n}`] = fn } } })
  out.degradeNoToolTransform = await setupOk(ctx)
  out.degradeNoToolTransformSeeds = s.skills.filter((x: any) => String(x.id).startsWith("harness-")).length
  out.degradeNoToolTransformHooks = Object.keys(s.hooks).length
}
// missing tool.hook: seeding + tools still register, no condense hook
{
  const { s, ctx } = baseCtx({})
  ctx.tool = { transform: async (cb: any) => { await cb({ add: (t: any) => s.tools.push(t) }) } }
  out.degradeNoToolHook = await setupOk(ctx)
  out.degradeNoToolHookTools = s.tools.length
  out.degradeNoToolHookCondense = "tool:execute.after" in s.hooks
}
// missing session.hook: seeding + tools still register, no brief hook
{
  const { s, ctx } = baseCtx({ session: {} })
  out.degradeNoSessionHook = await setupOk(ctx)
  out.degradeNoSessionHookTools = s.tools.length
  out.degradeNoSessionHookBrief = "session:compaction" in s.hooks
}
// one editor.add failing must not kill the other two tools
{
  const { s, ctx } = baseCtx({})
  ctx.tool = { transform: async (cb: any) => {
    await cb({ add: (t: any) => { if (t.name === "skill_view") throw new Error("host rejects skill_view"); s.tools.push(t) } })
  }, hook: async () => {} }
  out.degradePartialAdd = await setupOk(ctx)
  out.degradePartialAddTools = s.tools.map((t: any) => t.name).sort()
}
// editor.list unusable (missing / non-array): seeds still added, no dedupe, no throw
{
  const { s, ctx } = baseCtx({})
  ctx.skill = {
    list: async () => [],
    transform: async (cb: any) => { await cb({ add: (x: any) => s.skills.push(x) }) },
  }
  out.degradeNoList = await setupOk(ctx)
  out.degradeNoListSeeds = s.skills.filter((x: any) => String(x.id).startsWith("harness-")).length
}
// facts DB exists but with a drifted schema (no `facts` table): recall answers,
// nothing throws, no brief
{
  const drift = fixture("harness-plugin-drift-")
  mkdirSync(join(drift, ".opencode", "harness"), { recursive: true })
  const db = new Database(join(drift, ".opencode", "harness", "sessions.db"))
  db.run("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
  db.close()
  const d3 = makeCtx(drift)
  await plug.setup(d3.ctx)
  const dt: any = Object.fromEntries(d3.tools.map((t: any) => [t.name, t]))
  out.degradeSchemaDrift = await (async () => {
    try { return String((await dt.memory_recall.execute({ query: "anything" }, {})).content) } catch (e: any) { return `THREW ${e?.message ?? e}` }
  })()
  const ev3: any = { sessionID: "ses_drift", system: [] }
  await d3.hooks["session:compaction"](ev3)
  out.degradeSchemaDriftBrief = ev3.system.length
}

// A directory nobody opted into: setup registers no tools, seeds no skills —
// the plugin must not touch an unrelated opencode project. HOME is pinned at
// the scratch root here so an ancestor harness project (the repo itself, once
// enabled) cannot opt this fixture in through the config chain.
{
  const prevHome = process.env.HOME
  const off = mkdtempSync(join(SCRATCH, "harness-plugin-off-"))
  scratchDirs.push(off)
  process.env.HOME = SCRATCH
  try {
    const o = makeCtx(off)
    const ret = await plug.setup(o.ctx)
    out.offTools = o.tools.length
    out.offSeeds = o.skills.filter((x: any) => String(x.id).startsWith("harness-")).length
    out.offHooks = Object.keys(o.hooks).length
    out.offReturnedNull = ret === undefined
  } finally {
    process.env.HOME = prevHome
  }
}

// agent_reach: read-only guard, no flag/Scheme smuggling, and a one-line
// missing-binary hint instead of a throw (PATH points at an empty dir).
{
  out.agentReachSetup = await call("agent_reach", { action: "setup" })
  out.agentReachLogin = await call("agent_reach", { action: "login" })
  out.agentReachFlagQuery = await call("agent_reach", { action: "search", channel: "reddit", query: "-x" })
  out.agentReachBadUrl = await call("agent_reach", { action: "read", url: "file:///etc/passwd" })
  const prevPath = process.env.PATH
  const emptyBin = mkdtempSync(join(SCRATCH, "harness-plugin-nobin-"))
  scratchDirs.push(emptyBin)
  process.env.PATH = emptyBin
  try {
    out.agentReachMissing = await call("agent_reach", { action: "version" })
  } finally {
    process.env.PATH = prevPath
  }
}

// reaper: remove every fixture dir created above (project-local by
// construction), so a passing run leaves nothing even behind
for (const d of scratchDirs) {
  try { rmSync(d, { recursive: true, force: true }) } catch {}
}

console.log(JSON.stringify(out))
"""


def test_plugin_release_selection():
    """`latest` must mean newest `plugin-v*`, not whatever GitHub calls latest.

    The repo also publishes TUI binary releases (`tui-v*`) with no plugin
    assets; `releases/latest` follows publication order, so blindly trusting it
    makes `--from-release latest` resolve to a release that has no plugin files.
    """
    from harness.cli import (_pick_plugin_release, _plugin_asset_urls,
                             _plugin_release_tag, _tag_version)

    rels = [
        {"tag_name": "tui-v0.25", "published_at": "2026-09-21T00:00:00Z", "assets": []},
        {"tag_name": "plugin-v0.2", "assets": []},
        {"tag_name": "plugin-v0.9", "assets": []},
        {"tag_name": "plugin-v0.10", "assets": []},
        {"tag_name": "plugin-v0.11", "draft": True, "assets": []},
    ]
    assert _pick_plugin_release(rels)["tag_name"] == "plugin-v0.10"
    assert _pick_plugin_release([{"tag_name": "tui-v0.25", "assets": []}]) is None
    assert _tag_version("plugin-v0.10") > _tag_version("plugin-v0.9")

    # asset names: current release ships server.ts + tui.tsx; releases from
    # before the TUI entrypoint shipped harness.ts alone
    assert _plugin_asset_urls({"server.ts": "s", "tui.tsx": "t"}) == ("s", "t")
    assert _plugin_asset_urls({"harness.ts": "s", "tui.ts": "t"}) == ("s", "t")
    assert _plugin_asset_urls({}) == (None, None)

    # tag spellings users type by hand
    assert _plugin_release_tag("latest") is None and _plugin_release_tag("") is None
    for spelling in ("0.3", "v0.3", "plugin-v0.3"):
        assert _plugin_release_tag(spelling) == "plugin-v0.3"


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _fake_release_http(monkeypatch, rel: dict, bodies: dict) -> list:
    """Serve the release list / tag lookup + asset downloads from memory."""
    import copy
    import hashlib
    import urllib.request
    rel = copy.deepcopy(rel)
    for asset in rel.get("assets", []):
        name = asset.get("name")
        body = bodies.get(name)
        if body is not None and not asset.get("digest"):
            asset["digest"] = "sha256:" + hashlib.sha256(body).hexdigest()
    seen: list[str] = []

    def fake_urlopen(url, timeout=None):
        url = str(url)
        seen.append(url)
        if "/releases?" in url:
            return _FakeResp(json.dumps([rel]).encode())
        if "/releases/latest" in url or "/releases/tags/" in url:
            return _FakeResp(json.dumps(rel).encode())
        for name, body in bodies.items():
            if url.endswith(name):
                return _FakeResp(body)
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return seen


def test_plugin_download_writes_both_entrypoints(tmp_path, monkeypatch):
    """The release install must land server.ts AND tui.tsx.

    tui.tsx is what sets features.tui; a server-only install is exactly the
    "harness only shows under Server in the Plugins panel" symptom.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    rel = {"tag_name": "plugin-v9.9", "assets": [
        {"name": "server.ts", "browser_download_url": "https://x/server.ts"},
        {"name": "tui.tsx", "browser_download_url": "https://x/tui.tsx"},
    ]}
    seen = _fake_release_http(monkeypatch, rel, {
        "server.ts": b"// server entrypoint",
        "tui.tsx": b"// tui entrypoint",
    })
    from harness.cli import download_plugin
    dest = download_plugin("latest")
    assert (dest / "server.ts").read_text() == "// server entrypoint"
    assert (dest / "tui.tsx").read_text() == "// tui entrypoint"
    assert dest.name == "harness" and dest.parent.name == "plugins"
    assert any("/releases?" in u for u in seen), "latest must list releases, not trust /latest"


def test_plugin_download_legacy_release_and_missing_tui(tmp_path, monkeypatch, capsys):
    """An old release (harness.ts only) installs the server entrypoint and says
    plainly that the TUI entrypoint is missing instead of failing silently."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    rel = {"tag_name": "plugin-v0.2", "assets": [
        {"name": "harness.ts", "browser_download_url": "https://x/harness.ts"},
    ]}
    _fake_release_http(monkeypatch, rel, {"harness.ts": b"// legacy server"})
    from harness.cli import download_plugin
    dest = download_plugin("0.2")
    assert (dest / "server.ts").read_text() == "// legacy server"
    assert not (dest / "tui.tsx").exists()
    assert "no tui.tsx" in capsys.readouterr().err


def test_plugin_download_verifies_digest_before_writing(tmp_path, monkeypatch):
    """A tampered asset must not replace the working plugin."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    rel = {"tag_name": "plugin-v9.9", "assets": [
        {"name": "server.ts", "browser_download_url": "https://x/server.ts",
         "digest": "sha256:" + "0" * 64},
        {"name": "tui.tsx", "browser_download_url": "https://x/tui.tsx",
         "digest": "sha256:" + "0" * 64},
    ]}
    _fake_release_http(monkeypatch, rel, {
        "server.ts": b"// tampered server",
        "tui.tsx": b"// tampered tui",
    })
    from harness.cli import download_plugin
    dest = tmp_path / "cfg" / "opencode" / "plugins" / "harness"
    dest.mkdir(parents=True)
    (dest / "server.ts").write_text("// working server")
    with pytest.raises(ValueError, match="checksum mismatch"):
        download_plugin("latest")
    assert (dest / "server.ts").read_text() == "// working server"
    assert not (dest / "tui.tsx").exists()


def test_plugin_download_rejects_assetless_release(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    rel = {"tag_name": "plugin-v9.9", "assets": [
        {"name": "Harness_TUI-x86_64.AppImage", "browser_download_url": "https://x/app"},
    ]}
    _fake_release_http(monkeypatch, rel, {})
    from harness.cli import download_plugin
    with pytest.raises(ValueError, match="no server.ts/harness.ts asset"):
        download_plugin("latest")


def test_plugin_files_exist():
    from harness.cli import _plugin_files
    files = _plugin_files()
    assert len(files) == 2 and all(Path(f).exists() for f in files)
    text = Path(files[0]).read_text()
    # Loader contract lock (opencode v2.0.8 PluginModule.load): the default
    # export must be an object with id + (effect | setup). `setup(ctx)` may
    # return a cleanup function or nothing — the host calls any other returned
    # value as a cleanup function, which kills plugin activation
    # ("TypeError: … is not a function"), leaves the plugin invisible under
    # /plugins and stalls request handling that waits on plugin activation.
    assert "export default HarnessPlugin" in text
    assert 'id: "harness"' in text
    assert "setup(ctx" in text and "effect:" not in text
    # v1 hook objects are NOT read in v2: tools, skills and hooks must go
    # through the ctx transforms/hooks.
    assert "ctx.tool.transform" in text and "ctx.skill.transform" in text
    assert "codemode: false" in text, "tools must be direct (codemode:false), not Code-Mode-only"
    assert 'ctx.tool.hook("execute.after"' in text
    assert 'ctx.session.hook("compaction"' in text
    assert '"tool.execute.after"' not in text
    assert '"experimental.session.compacting"' not in text
    # No static imports: the server resolves plugin specifiers before Bun
    # strips types, so `import type … from "@opencode-ai/plugin"` fails the
    # load with ResolveMessage (err_51f4c6d8). Dynamic node:/bun: imports and
    # Bun globals are fine.
    assert not re.search(r"^\s*import\s+(type\s+)?[{\*\w]", text, re.M), "plugin must not use static imports"
    # TUI entrypoint (tui.tsx): its presence is what makes the TUI plugin list
    # include harness (features.tui is set only for plugins with a tui
    # entrypoint; a bare server.ts shows only under the panel's Server section).
    tui = Path(files[1]).read_text()
    assert 'id: "harness"' in tui and "setup(ctx" in tui
    assert 'ui.slot' in tui, "TUI plugin must register a slot"
    assert not re.search(r"^\s*import\s+(type\s+)?[{\*\w]", tui, re.M), "TUI plugin must not use static imports"


def test_plugin_auto_memory_context_hook_registered():
    """Live sessions never run through the Python loop, so durable facts need
    the session `context` hook: it fires before each generation with the full
    message history, and the previous assistant message is always visible.
    The hook must be registered alongside the compaction brief, in its own
    guard block so a host that rejects `context` loses only auto-memory."""
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[0]).read_text()
    assert 'ctx.session.hook("compaction"' in text
    assert 'ctx.session.hook("context"' in text, "auto-memory capture needs the session context hook"
    assert text.count('await ctx.session.hook(') == 2, "compaction brief + auto-memory, nothing else"
    assert "captureMemory(" in text, "the context hook must capture into the state DB"
    # independent degrade: a host that accepts compaction but rejects context
    # loses only auto-memory, never the brief (and never activation)
    assert "compaction hook failed" in text
    assert "auto-memory hook failed" in text
    assert "auto-memory capture failed" in text, "a capture throw must never break generation"


def test_plugin_history_feed_uses_high_water_mark():
    """Live sessions never run through the headless writer, so the session
    `context` hook (which already sees the full message history) appends only
    the unseen tail into messages/messages_fts with the same 20k/8k
    truncation — tracked by a persistent per-session high-water-mark
    (context_mark) so a restart does not re-append everything. A rewritten
    (shorter) history re-baselines from zero so a compaction summary still
    gets captured."""
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[0]).read_text()
    assert "async function captureHistory" in text
    assert "messages_fts" in text and "HIST_MAX_CONTENT" in text and "HIST_MAX_FTS" in text
    assert "SELECT seen FROM context_mark WHERE session = ?" in text
    assert "INSERT OR REPLACE INTO context_mark(session,seen) VALUES(?,?)" in text
    assert "if (start > messages.length) start = 0" in text
    assert "await captureHistory(db, sessionID, messages)" in text


def test_plugin_memory_capture_skips_narration_like_python():
    """Capture quality has two writers; both must draw the same line.

    harness/memory.py's important_lines()/headline() now drop deliberation
    ("I'll check the log") and truncated fragments; the server half mirrors
    that so a live session does not fill the store with rows the Python writer
    would have refused. Parity is pinned as one regex + one tail list, used by
    both the durable-line scan and the headline.
    """
    srv = _srv_text()
    assert "const MEM_NARRATION =" in srv
    assert 'const MEM_FRAGMENT_TAIL = ["…", "..."]' in srv
    assert srv.count("MEM_NARRATION.test(line) || MEM_FRAGMENT_TAIL.some((t) => line.endsWith(t))") == 2, (
        "both the fact scan and the headline apply the same filter"
    )


def test_plugin_lesson_loop_needs_two_distinct_excerpts():
    """Each durable assistant line stages one evidence excerpt into `pending`;
    a lesson promotes into the project state dir's MEMORY.md only at >=2
    DISTINCT excerpts (the same line staged twice is one piece of evidence,
    not two). Staged rows are consumed on promotion; mock echoes and secrets
    never stage; the entry keeps the writer's cap/dupe/secret guarantees."""
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[0]).read_text()
    assert "function memStageLesson" in text and "async function memAutoRefine" in text
    assert "MEM_MIN_EVIDENCE = 2" in text
    assert "ev.length < Math.max(2, minEvidence)" in text
    assert "SELECT diff FROM pending WHERE kind='lesson'" in text
    assert "DELETE FROM pending WHERE kind='lesson' AND name=?" in text
    # The resolved path, not a truthiness check: lessons land where
    # memory_file() puts them (<project>/.opencode/harness/MEMORY.md), the dir
    # is created before the write, and the old project-root literal is gone.
    assert re.search(
        r'function stateDir\(projectDir: string\): string \{\s*'
        r'return `\$\{projectDir\}/\.opencode/harness`\s*\}',
        text,
    ), "stateDir() must resolve to <project>/.opencode/harness"
    assert 'mkdirSync(dir, { recursive: true })' in text
    assert "`${dir}/MEMORY.md`" in text
    assert "`${projectDir}/MEMORY.md`" not in text
    assert "if (memNormalize(memHeadline(t)).startsWith(\"[mock:\")) continue" in text
    assert "if (memSecret(line)) continue" in text


def test_plugin_generic_lessons_stage_but_never_auto_promote():
    """Status chatter must never become a lesson on its own.

    Ordinary progress lines stage under generic buckets (outcome/lesson/note/
    todo/fixed/verified/added, or anything shorter than 4 chars such as fix):
    promoting those at 2 excerpts filled MEMORY.md with noise. The stoplist +
    memPromotable gate keeps such rows staged for manual memory approve (never
    promoted, never consumed), while specific buckets still promote at >=2
    distinct excerpts through the unchanged evidence path.
    """
    srv = _srv_text()
    assert 'const MEM_GENERIC_LESSONS = ["outcome", "lesson", "note", "todo", "fixed", "verified", "added"]' in srv
    assert "function memPromotable(name: string): boolean" in srv
    prom = srv[srv.index("function memPromotable"):srv.index("function memStageLesson")]
    assert "trim().toLowerCase()" in prom
    assert "n.length >= 4" in prom
    assert "!MEM_GENERIC_LESSONS.includes(n)" in prom
    generic_line = srv[srv.index("const MEM_GENERIC_LESSONS"):srv.index("const MEM_GENERIC_LESSONS") + 200]
    for specific in ("decision", "root cause", "migration", "blocker", "gotcha"):
        assert specific not in generic_line, specific
    body = srv[srv.index("async function memAutoRefine"):srv.index("async function captureLessons")]
    assert "if (!memPromotable(name)) continue" in body
    guard = body.index("if (!memPromotable(name)) continue")
    assert guard < body.index("const ev = memEvidence(db, name)")
    assert guard < body.index("DELETE FROM pending WHERE kind=")
    assert guard < body.index("ev.length < Math.max(2, minEvidence)")
    assert "memAddLesson(memoryPath, name, text, capLines)" in body


def test_plugin_promoted_lesson_is_gist_only_not_excerpt_soup():
    """A promoted lesson is ONE gist line, never gist + excerpts spliced in.

    The plugin used to write `${gist} :: <excerpt> | <excerpt>` with each
    excerpt cut mid-word, so every durable line was unreadable. memAutoRefine
    now mirrors memory.py's headline(gist, limit=200): the gist alone, cut on
    a word boundary. Excerpts stay in the DB as evidence and the >=2
    distinct-evidence gate is unchanged.
    """
    srv = _srv_text()
    body = srv[srv.index("async function memAutoRefine"):srv.index("async function captureLessons")]
    assert '" :: "' not in body and 'join(" | ")' not in body
    assert "const text = `${gist} ::" not in body
    assert "const text = (sp > 100 ? head.slice(0, sp) : head).trimEnd() || gist" in body
    assert "memHeadline(gist, 200)" in body
    # gist alone, no excerpt splice: the gate still reads evidence
    assert "if (ev.length < Math.max(2, minEvidence)) continue" in body
    assert "const ev = memEvidence(db, name)" in body


def test_plugin_condense_keeps_error_lines_and_budgets_by_command():
    """Oversized success output shrinks through filler-strip plus per-command
    head/tail budgets — but mid-window ERROR_LINEs are hoisted into the elided
    output instead of being cut, and error-status results (or bodies that
    already contain an error line) pass through untouched."""
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[0]).read_text()
    assert "function stripFillers" in text and "function condenseBudget" in text
    assert "CONDENSE_BUDGETS" in text and "CONDENSE_DEFAULT" in text
    assert "CONDENSE_MIN_SAVED" in text and "CONDENSE_MIN_PCT" in text, "small trims must not pay a marker"
    assert "CONDENSE_ALREADY" in text, "an already-truncated body is never cut twice"
    assert "CONDENSE_EVIDENCE" in text, "search/diff evidence keeps every line"
    assert "STALE_GATE_MARK" in text and "installGateLine" in text, "a stale install must surface at session start"
    assert "structuredSummary" in text and "diffSummary" in text and "jsonSummary" in text
    assert "const sacred = mid.filter((ln) => ERROR_LINE.test(ln))" in text
    assert "if (!event || event.status === \"error\") return" in text
    assert "if (ERROR_LINE.test(part.text)) continue" in text


def test_plugin_worker_rows_track_subagent_calls():
    """Every model tool call runs through the one Tool.execute dispatch, so
    `execute.before` on a subagent call INSERTs the queued worker row, and the
    call's `execute.after` records the child sessionID. opencode 2.3 subagents
    are background, so the row stays running until that child reports idle;
    both tool names match (live `subagent` plus the legacy `task` alias); only
    queued/running rows transition so a terminal row is never clobbered; the
    before hook has its own guard block so losing it costs only the queued
    rows, never condensing.
    """
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[0]).read_text()
    assert 'await ctx.tool.hook("execute.before"' in text
    assert 'new Set(["subagent", "task"])' in text
    assert "async function workerStarted" in text and "async function workerFinished" in text
    assert "INSERT OR IGNORE INTO workers(id,session,name,category,model,status,cost,updated)" in text
    assert "UPDATE workers SET status=?, updated=? WHERE id=? AND status IN ('queued','running')" in text
    assert "function childSessionId(event: Rec): string" in text
    assert "ctx.session.wait({ sessionID: child })" in text, "background child owns the terminal row"
    assert 'Promise.resolve(ctx.session.wait({ sessionID: child }))' in text, "the wait is bounded"
    assert 'Promise.race([' in text and 'setTimeout(() => resolve("timeout"), timeoutMs)' in text
    assert "clearTimeout(timer)" in text, "the timeout timer is cleared when the child settles"
    assert 'status = outcome' in text and 'finishWorkerRow(projectDir, id, status, event)' in text
    assert "UPDATE workers SET status='running', child=?, updated=?" in text
    assert "worker hook failed" in text


def test_plugin_worker_sweep_retires_stale_rows():
    """An aborted call never fires execute.after, so its queued/running row —
    and the TUI's `N active` count over it — would linger forever. Every touch
    of the workers table (start AND finish) therefore also retires rows still
    queued/running past budgets.worker_timeout_s to `timeout`: the terminal
    state the old pool wrote (TERMINAL in harness/rlm.py), never `stale`
    (that stays `harness doctor`'s computed rule). `updated` is kept so the
    panel keeps the stuck age, and terminal rows never match. A row watching
    a background child is not retired at the normal timeout (its detached
    wait owns that transition) but the restart-safe sweep retires it after
    twice the timeout so a lost/hung child cannot leave `running` forever.
    """
    srv = _srv_text()
    assert "const WORKER_TIMEOUT_DEFAULT_S = 600" in srv, "default parity with rlm.worker_timeout"
    assert "function sweepStaleWorkers(db: any, timeoutS: number): void" in srv
    sweep = srv[srv.index("function sweepStaleWorkers"):srv.index("function workerName")]
    assert "UPDATE workers SET status='timeout' WHERE status IN ('queued','running') AND ((child IS NULL OR child='') AND updated < ? OR (child IS NOT NULL AND child <> '' AND updated < ?))" in sweep
    assert "now - gap" in sweep and "now - gap * 2" in sweep, "child rows get the generous threshold"
    assert "updated=?" not in sweep and "updated = ?" not in sweep, "the flip keeps the stuck age"
    assert "if (gap <= 0) return" in sweep, "a non-positive timeout retires nothing"
    assert "table missing or busy" in sweep, "best-effort: a lost table never breaks tool execution"
    assert "status='stale'" not in srv and 'status="stale"' not in srv, "stale is computed, never written"
    # config-layered through the same chain as the memory block (nearest
    # wins): a non-positive value would retire even a just-inserted row.
    assert "workerTimeoutS: number" in srv and "let workerTimeoutS = WORKER_TIMEOUT_DEFAULT_S" in srv
    assert '"worker_timeout_s"' in srv and "if (Number.isFinite(n) && n > 0) workerTimeoutS = n" in srv
    # the config layer is shared with the skill-nudge flag, so the return
    # shape carries one extra field — the worker fields themselves are pinned above.
    assert "return { enabled, maxFacts, capLines, workerTimeoutS, skillNudge }" in srv
    # both touches reconcile (finish, child launch) plus the start path, and
    # the fresh row lands first so it is never swept.
    assert srv.count("sweepStaleWorkers(db, (await memoryConfig(projectDir)).workerTimeoutS)") == 3
    started = srv[srv.index("async function workerStarted"):srv.index("async function workerFinished")]
    assert started.index("INSERT OR IGNORE INTO workers") < started.index("sweepStaleWorkers")
    # `timeout` is terminal in the old pool too, so the flip leaves the pool.
    import re
    rlm = (REPO_ROOT / "harness" / "rlm.py").read_text()
    assert re.search(r"^TERMINAL = \(.*\"timeout\".*\)", rlm, re.M), "the old pool's terminal set owns timeout"
    assert 'get("worker_timeout_s", 600)' in rlm, "same default on the Python side"
    # TUI half (same HARNESS_TUI_PATH override convention as test_tui.py):
    # the occupancy count matches only queued/running — so a flipped row
    # drops out of `N active` — while the retired row keeps its stuck age.
    import os
    tui_override = os.environ.get("HARNESS_TUI_PATH")
    if tui_override:
        tui = Path(tui_override).read_text()
    else:
        from harness.cli import _plugin_files
        tui = Path(_plugin_files()[1]).read_text()
    assert "SELECT count(*) AS n FROM workers WHERE status IN ('queued','running')" in tui
    assert 'WORKER_LIVE.has(status) || status === "timeout"' in tui, "a retired row keeps `· timeout 21m`"


NATIVE = r"""
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs"
import { join, resolve } from "node:path"
import { Database } from "bun:sqlite"

const file = process.argv[2]
const mod: any = await import(file)
const plug = mod.default
const harnessPy = await mod.harnessPython()
const SCRATCH = (() => {
  const base = resolve(process.cwd(), ".opencode", "temp")
  mkdirSync(base, { recursive: true })
  return base
})()
const scratchDirs: string[] = []
const fixture = (prefix: string): string => {
  const d = mkdtempSync(join(SCRATCH, prefix))
  scratchDirs.push(d)
  mkdirSync(join(d, ".opencode"), { recursive: true })
  writeFileSync(join(d, ".opencode", "harness.jsonc"), "{}\n")
  return d
}

function makeBaseCtx(dir: string) {
  const skills: any[] = []
  const tools: any[] = []
  const hooks: any = {}
  return {
    skills, tools, hooks,
    ctx: {
      location: { directory: dir },
      options: {},
      skill: {
        list: async () => skills,
        transform: async (cb: any) => { await cb({ list: () => skills, add: (s: any) => skills.push(s) }) },
      },
      tool: {
        transform: async (cb: any) => { await cb({ add: (t: any) => tools.push(t) }) },
        hook: async (n: string, fn: any) => { hooks[`tool:${n}`] = fn },
      },
      session: {
        hook: async (n: string, fn: any) => { hooks[`session:${n}`] = fn },
        wait: async () => {},
      },
    } as any,
  }
}

const out: any = {}

// 1. absent automation/event APIs (older host): setup still activates
{
  const s = makeBaseCtx(fixture("harness-native-none-"))
  const ret = await plug.setup(s.ctx)
  out.noApisReturned = ret === undefined
  out.noApisTools = s.tools.length
  out.noApisContextHook = typeof s.hooks["session:context"]
}

// 2. native automation reconcile cases
async function autoSetup(existing: any[] | ((dir: string) => any[]), opts: any = {}) {
  const dir = fixture("harness-native-auto-")
  const s = makeBaseCtx(dir)
  const created: any[] = []
  const deleted: any[] = []
  const listed: any[] = []
  const rows = typeof existing === "function" ? existing(dir) : existing
  s.ctx.experimental = {
    automation: {
      list: async (q: any) => { listed.push(q); return rows },
      delete: async (q: any) => { deleted.push(q); return { id: q?.automationID, removed: true } },
      create: async (spec: any) => {
        created.push(spec)
        if (opts.failCreate) throw new Error("automations disabled or rejected")
        return { id: "aut_created", status: "active", ...spec }
      },
    },
  }
  if (opts.disabled) s.ctx.config = { get: async () => ({ automations: false }) }
  let ret: any
  let threw = ""
  try { ret = await plug.setup(s.ctx) } catch (e: any) { threw = String(e?.message ?? e) }
  return { dir, created, deleted, listed, ret, threw }
}

{
  const a = await autoSetup([])
  out.autoCreated = a.created.length
  out.autoListedWithDir = a.listed[0]?.directory === a.dir
  out.autoSpec = a.created[0] ?? null
  out.autoReturned = a.ret === undefined
  out.autoThrew = a.threw
  out.expectedDir = a.dir
}
{
  const a = await autoSetup((dir) => [{ id: "aut_keep", status: "active", ...mod.autosyncAutomation(dir, harnessPy) }])
  out.autoMatchCreated = a.created.length
  out.autoMatchDeleted = a.deleted.length
}
{
  const a = await autoSetup((dir) => [{
    id: "aut_paused", status: "paused", ...mod.autosyncAutomation(dir, harnessPy),
    trigger: { type: "every", every: "1 hour" }, action: { type: "shell", command: "old" },
  }])
  out.autoPausedCreated = a.created.length
  out.autoPausedDeleted = a.deleted.length
}
{
  const a = await autoSetup((dir) => [{
    id: "aut_stale", status: "active", ...mod.autosyncAutomation(dir, harnessPy),
    trigger: { type: "every", every: "1 hour" }, action: { type: "shell", command: "old" },
  }])
  out.autoStaleCreated = a.created.length
  out.autoStaleDeleted = a.deleted.map((q: any) => q?.automationID)
}
{
  const a = await autoSetup([], { disabled: true })
  out.autoDisabledCreated = a.created.length
  out.autoDisabledThrew = a.threw
}
{
  const a = await autoSetup([], { failCreate: true })
  out.autoFailCreatedAttempt = a.created.length
  out.autoFailThrew = a.threw
  out.autoFailReturned = a.ret === undefined
}

// 3. native job observation + pending race + fallback skip
{
  const dir = fixture("harness-native-jobs-")
  const s = makeBaseCtx(dir)
  let waitCalls = 0
  s.ctx.session.wait = async () => { waitCalls++ }
  const queue: any[] = []
  const waiters: any[] = []
  const subscribeCalls: any[] = []
  const stream = {
    [Symbol.asyncIterator]() {
      return {
        next() {
          if (queue.length) return Promise.resolve({ value: queue.shift(), done: false })
          return new Promise((resolve) => waiters.push(resolve))
        },
        return() { return Promise.resolve({ value: undefined, done: true }) },
      }
    },
  }
  const push = (ev: any) => {
    if (waiters.length) waiters.shift()({ value: ev, done: false })
    else queue.push(ev)
  }
  s.ctx.event = {
    subscribe: (opts: any) => {
      subscribeCalls.push(opts)
      return stream
    },
  }
  const ret = await plug.setup(s.ctx)
  out.jobReturned = ret === undefined
  out.jobSubscribeCalls = subscribeCalls.length
  out.jobSubscribeTypes = subscribeCalls[0]?.types
  out.jobHasSignal = Boolean(subscribeCalls[0]?.signal)

  const dbPath = join(dir, ".opencode", "harness", "sessions.db")
  const rows = () => {
    const db = new Database(dbPath, { readonly: true })
    try { return db.query("SELECT id, status, child FROM workers ORDER BY id").all() as any[] }
    finally { db.close() }
  }
  const row = (id: string) => rows().find((r: any) => r.id === id)
  const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))
  const waitFor = async (check: () => boolean, ms = 2000) => {
    const end = Date.now() + ms
    while (Date.now() < end) {
      try { if (check()) return true } catch {}
      await sleep(10)
    }
    return false
  }
  const before = s.hooks["tool:execute.before"]
  const after = s.hooks["tool:execute.after"]

  // event after execute.after: terminal event finishes the row by child id
  await before({ tool: "subagent", id: "call_1", sessionID: "ses_parent1", input: { description: "worker one" } })
  await after({
    tool: "subagent", id: "call_1", sessionID: "ses_parent1", status: "completed",
    input: { description: "worker one" },
    result: { metadata: { sessionID: "ses_childone" } },
  })
  out.jobAfterStatus = row("call_1")?.status
  out.jobAfterChild = row("call_1")?.child
  out.jobAfterWaitCalls = waitCalls
  push({ type: "experimental.job.updated", data: { info: {
    kind: "subagent", id: "job_1", sessionID: "ses_parent1", childSessionID: "ses_childone",
    status: "completed", title: "worker one",
  } } })
  out.jobDone = await waitFor(() => row("call_1")?.status === "done")

  // duplicate / late terminal events never clobber a terminal row
  push({ type: "experimental.job.updated", data: { info: {
    kind: "subagent", id: "job_1", sessionID: "ses_parent1", childSessionID: "ses_childone",
    status: "cancelled", title: "worker one",
  } } })
  await sleep(60)
  out.jobDuplicateStaysDone = row("call_1")?.status === "done"

  // event-before-execute: pending terminal result is applied by workerFinished
  push({ type: "experimental.job.updated", data: { info: {
    kind: "subagent", id: "job_2", sessionID: "ses_parent1", childSessionID: "ses_childtwo",
    status: "cancelled", title: "worker two",
  } } })
  await sleep(80)
  await before({ tool: "subagent", id: "call_2", sessionID: "ses_parent1", input: { description: "worker two" } })
  await after({
    tool: "subagent", id: "call_2", sessionID: "ses_parent1", status: "completed",
    input: { description: "worker two" },
    result: { metadata: { sessionID: "ses_childtwo" } },
  })
  out.jobRaceStatus = row("call_2")?.status
  out.jobRaceChild = row("call_2")?.child
  out.jobWaitCallsTotal = waitCalls
}

for (const d of scratchDirs) {
  try { rmSync(d, { recursive: true, force: true }) } catch {}
}
console.log(JSON.stringify(out))
"""


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_plugin_native_automation_and_jobs(tmp_path):
    """v2.6.7 native surfaces: setup reconciles the one owned autosync
    automation, leaves matching/paused automations alone, recreates only a stale
    active one, never falls back when disabled/failing, subscribes to
    experimental.job.updated, finishes worker rows by childSessionID, and
    applies a terminal job event that arrived before execute.after without
    calling ctx.session.wait."""
    from harness.cli import _plugin_files
    script = tmp_path / "native.ts"
    script.write_text(NATIVE)
    env = {**os.environ, "HOME": str(tmp_path)}
    r = subprocess.run([BUN, "run", str(script), _plugin_files()[0]],
                       capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT), env=env)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["noApisReturned"] is True, out
    assert out["noApisTools"] >= 10 and out["noApisContextHook"] == "function", out

    assert out["autoCreated"] == 1, out
    assert out["autoListedWithDir"] is True, out
    assert out["autoReturned"] is True and out["autoThrew"] == "", out
    spec = out["autoSpec"]
    assert spec["name"] == "harness-autosync" and spec["directory"] == out["expectedDir"], spec
    assert spec["trigger"] == {"type": "every", "every": "5 minutes"}, spec
    assert spec["action"]["type"] == "shell", spec
    assert "models sync --auto" in spec["action"]["command"], spec
    assert "usage ingest --quiet" in spec["action"]["command"], spec
    assert spec["timeout"] == "2 minutes", spec

    assert out["autoMatchCreated"] == 0 and out["autoMatchDeleted"] == 0, out
    assert out["autoPausedCreated"] == 0 and out["autoPausedDeleted"] == 0, out
    assert out["autoStaleCreated"] == 1 and out["autoStaleDeleted"] == ["aut_stale"], out
    assert out["autoDisabledCreated"] == 0 and out["autoDisabledThrew"] == "", out
    assert out["autoFailCreatedAttempt"] == 1 and out["autoFailThrew"] == "", out
    assert out["autoFailReturned"] is True, out

    assert out["jobReturned"] is True, out
    assert out["jobSubscribeCalls"] == 1, out
    assert out["jobSubscribeTypes"] == ["experimental.job.updated"], out
    assert out["jobHasSignal"] is True, out
    assert out["jobAfterStatus"] == "running" and out["jobAfterChild"] == "ses_childone", out
    assert out["jobAfterWaitCalls"] == 0, "native job events replace ctx.session.wait"
    assert out["jobDone"] is True, out
    assert out["jobDuplicateStaysDone"] is True, out
    assert out["jobRaceStatus"] == "error" and out["jobRaceChild"] == "ses_childtwo", out
    assert out["jobWaitCallsTotal"] == 0, out

    # static pins: no new session hooks, the guard keeps kickAutosync out when
    # native automations exist, and the native job path is wired
    text = _srv_text()
    assert "await ensureNativeAutomations(ctx, directory, log)" in text
    assert "if (!nativeAutomations)" in text
    assert "NATIVE_JOBS_ACTIVE" in text
    assert "experimental.job.updated" in text
    assert "UPDATE workers SET status=?, updated=? WHERE child=? AND status IN ('queued','running')" in text
    assert "pendingJobs" in text
    assert text.count('await ctx.session.hook(') == 2, "native automation/jobs add no session hooks"


def _srv_text():
    """Read the server entrypoint under test.

    HARNESS_SRV_PATH overrides the path so the fusion tests can run
    unmodified against a pristine copy (e.g. `git show HEAD:` output staged
    in .opencode/temp/) for failing-first proof; the product tree is
    never touched. Mirrors test_tui.py's _tui_text().
    """
    import os
    from pathlib import Path
    override = os.environ.get("HARNESS_SRV_PATH")
    if override:
        return Path(override).read_text()
    from harness.cli import _plugin_files
    return Path(_plugin_files()[0]).read_text()


def _tui_text():
    """Read the TUI entrypoint under test.

    HARNESS_TUI_PATH overrides the path so the cold-scan pins can run
    unmodified against a pristine copy (e.g. `git show HEAD:` output staged
    in .opencode/temp/) for failing-first proof; the product tree is
    never touched. Mirrors _srv_text() and test_tui.py's _tui_text().
    """
    import os
    from harness.cli import _plugin_files
    override = os.environ.get("HARNESS_TUI_PATH")
    if override:
        return Path(override).read_text()
    return Path(_plugin_files()[1]).read_text()


def test_plugin_compaction_brief_uses_single_open_helper():
    """The compaction brief comes from ONE read-only open, not two.

    The hook used to call facts() then readTodos() — two opens of the same
    DB per compaction fire for one text. compactionBrief() runs the same
    facts + open-todos queries behind a single connection; each half is
    still guarded alone so a drifted table costs only its own section.
    """
    srv = _srv_text()
    assert "async function compactionBrief" in srv
    body = srv[srv.index("async function compactionBrief"):srv.index("async function mirrorOpencodeTodos")]
    assert body.count("new Database(") == 1, "one open per compaction fire, not one per section"
    assert "readonly: true" in body, "the brief never writes"
    assert "SELECT text, source FROM facts ORDER BY id DESC LIMIT ?" in body
    assert "SELECT text, status FROM todos WHERE session = ? ORDER BY id" in body
    assert "await compactionBrief(directory" in srv, "the hook routes through the helper"
    hook = srv[srv.index('await ctx.session.hook("compaction"'):srv.index('await ctx.session.hook("context"')]
    assert "compactionBrief" in hook
    assert "await facts(" not in hook and "readTodos(" not in hook, "no second open beside the helper"


def test_plugin_worker_finished_writes_memory_note():
    """A finished subagent is a verified outcome, so workerFinished also drops
    one memory note through the existing writer — done→done, error→blocked.
    Same guarantees as the context hook: opt-out honored, secrets refused,
    dupe-checked (a repeat fire writes the identical text, which the writer
    drops). Best-effort: the worker row above is the record."""
    srv = _srv_text()
    body = srv[srv.index("async function finishWorkerRow"):srv.index("async function workerFinished")]
    assert 'const noteStatus = status === "done" ? "done" : "blocked"' in body, "done→done, error/timeout→blocked"
    assert "await finishWorkerRow(projectDir, id" in srv, "workerFinished routes through the note writer"
    assert "SELECT name, session FROM workers WHERE id=?" in body
    assert "worker ${wname" in body and 'status === "timeout" ? "timed out"' in body
    assert '? "errored" : "finished"' in body
    assert "if (note && !memSecret(note))" in body, "secret pre-check before the write"
    assert "const cfg = await memoryConfig(projectDir)" in body
    assert "if (cfg.enabled) memSaveFact(db, note" in body, "opt-out honored"
    assert 'memSaveFact(db, note, "progress", cfg.maxFacts)' in body, "existing writer, capped"
    note = body[body.index("const note ="):body.index("memSaveFact(db, note")]
    assert "Date.now" not in note and "Math.random" not in note, "repeat fires write identical text (writer dupes it)"
    assert "memory note best-effort" in body


def test_plugin_memo_caches_parse_once():
    """One context fire walks the same history objects twice and derives
    lines+headline over the same fresh texts twice — each object/text parses
    once. Keys are exact (limit + full text), so a hit is bit-identical
    output, never approximate; the text cache dies with its message objects
    (WeakMap) and the parse cache is bounded (oldest first)."""
    srv = _srv_text()
    assert "const memTextCache = new WeakMap<object, string>()" in srv
    assert "const memParseCache = new Map<string, any>()" in srv
    assert "function memCachePut" in srv and "if (memParseCache.size > 200)" in srv
    assert "const hit = memTextCache.get(m)" in srv and "memTextCache.set(m, out)" in srv
    assert "const ck = `lines:${limit}:${text}`" in srv
    assert "const ck = `head:${limit}:${text}`" in srv
    assert "if (Array.isArray(hit)) return hit" in srv
    assert 'if (typeof hit === "string") return hit' in srv
    # Both pure functions memoize their result. memHeadline now caches the
    # FALLBACK line too (`res || first…`), so the call shape, not the literal
    # `res`, is what stays pinned.
    assert srv.count("memCachePut(ck, ") == 2, "both pure functions memoize their result"


def test_tui_plugin_is_a_sidebar_panel_not_a_layout_change():
    """The TUI entrypoint fills opencode's EXISTING sidebar with the stats panel.

    Contract notes these lock (all probed live against opencode v2.0.8):
      * `sidebar.content` renders only plugin contributions — an install that
        registers nothing there leaves the sidebar empty.
      * `keymap.layer` throws "Keymap.Provider is missing" unless it is called
        from inside a slot's render component, so commands register from the
        `app` slot.
      * Data stores are lazy: `sync()` must be called before `list()` yields
        anything, and session stats come from `data.session.get(sid)`.
      * state comes from `ctx.storage.memory` (a reactive store); importing
        solid-js would load a second instance and break reactivity.
      * `require` and `Bun` are NOT defined in the TUI plugin scope, so file and
        sqlite access must go through dynamic `import()`.
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()

    # the panel lives in the sidebar the TUI already has
    assert 'append: "sidebar.content"' in tui
    assert 'append: "sidebar.footer"' in tui

    # and nothing here rearranges opencode: no docked session panel (host-owned
    # overlay), no routes, no slot replacement
    assert "session.panel" not in tui, "the stats panel must not dock an overlay"
    assert "router.register" not in tui, "no custom routes"
    assert not re.search(r"\breplace:\s*\"", tui), "append only; never take over a slot"

    # footer chip: headline stats, click toggles the sidebar it lives in
    assert 'append: "home.footer.status"' in tui
    assert "onMouseDown" in tui
    assert 'dispatch?.("session.sidebar.toggle")' in tui

    # commands: palette + slash, registered from a slot (keymap needs the Provider)
    assert "keymap?.layer" in tui and 'bind: "ctrl+g"' in tui
    assert 'slash: { name: "harness", aliases: ["hp"] }' in tui
    assert 'slash: { name: "harness-refresh", aliases: ["hr"] }' in tui

    # the stat rows, all of them — and deliberately NO "Context" row: opencode's
    # own sidebar already renders one, and a second copy is what made the panel
    # look like a foreign overlay rather than part of the app
    for row in ("window", "tokens", "models", "todo", "workers", "skills", "agents", "memory"):
        assert f'id="{row}"' in tui, row
    assert 'label="Context"' not in tui, "opencode already renders Context"

    # several rows can be open at once (`open` is a list of row ids), and a
    # click toggles exactly the row it landed on
    assert "const isOpen = (name: string) => (Array.isArray(view.open) ? view.open : []).includes(name)" in tui
    assert "if (open.has(props.id)) open.delete(props.id)" in tui
    assert "d.open = [...open]" in tui
    assert 'view.open === name' not in tui, "expansion is no longer single-select"
    # every detail closure must read a tracked value (see the Row docstring)
    assert tui.count("void view.rev") >= 8, tui.count("void view.rev")

    # native row geometry, copied from opencode's own sidebar rows: the label
    # takes flexGrow and the value flexShrink 0, so the value pins to the right
    # edge at any panel width without a hard-coded width constant
    assert 'flexGrow={1} wrapMode="none" truncate' in tui
    assert 'flexShrink={0} wrapMode="none"' in tui
    # Kilo side-panel grammar: section headers are chevron + bold title with a
    # box gap and a spacer pinning the muted value right; details are justified
    # label/value pairs full-bleed from the left edge (paddingLeft 0), split
    # at the separators the data already uses — never a padded label column
    # or a literal indent
    assert 'gap={1}' in tui
    assert tui.count('justifyContent="space-between"') >= 2, "both detail branches justify (metric + dot/status)"
    assert 'paddingLeft={0}' in tui
    assert 'paddingLeft={2}' not in tui, "detail rows start at column 0, full-bleed"
    assert "function splitRow(" in tui
    assert "padEnd(18)" not in tui, "space-between owns Models alignment, not table padding"
    assert '<box flexDirection="row" flexGrow={1} minWidth={0}>' in tui, "dot/status LEFT group spans the full line"
    assert "LABEL_W" not in tui, "no label-width column in the Kilo header"
    assert "padEnd(LABEL_W)" not in tui
    assert '{"  "}' not in tui, "no literal two-space detail indent"
    # theme keys opencode actually exposes (text.base/muted/action/feedback);
    # text.default/text.subdued are from a different version and resolve to
    # undefined, which renders rows in a fallback colour — i.e. "foreign"
    assert "theme?.text?.base" in tui and "theme?.text?.muted" in tui
    assert "theme?.text?.default" not in tui and "theme?.text?.subdued" not in tui
    assert "theme?.text?.feedback?.warning" in tui

    # the context window comes from the provider's model limits
    assert "provEntry?.models?.[modelName]" in tui and "limit?.context" in tui

    # stat sources: session tokens/cost, messages for the model step rows, the
    # lazily-synced location stores, todos from the HARNESS space, facts from ours
    assert "data_?.session?.get?.(sessionID)" in tui
    assert "data_?.session?.message?.list?.(sessionID)" in tui
    for store in ("model", "provider", "agent", "skill"):
        assert f"store?.{store}?.sync?.(loc)" in tui and f"store?.{store}?.list?.(loc)" in tui, store
    assert "SELECT text, status FROM todos WHERE session = ?" in tui
    assert "FROM todo WHERE session_id" not in tui, "opencode 2.x writes no todos"
    assert "SELECT text, ts FROM facts ORDER BY id DESC" in tui
    assert 'await import("node:fs")' in tui and 'await import("bun:sqlite")' in tui

    # reactive view state without a signal import, and a cleanup function
    assert "storage?.memory" in tui
    assert "return () => {" in tui
    assert not re.search(r"^\s*import\s+(type\s+)?[{\*\w]", tui, re.M), "TUI plugin must not use static imports"


def test_tui_panel_counts_and_repaints():
    """Three bugs found by reading the rendered screen:

    1. The header counted every skill in the store (13, including opencode's
       builtins) above the 11 harness rows actually listed — so the count is
       filtered to harness-* at load time.
    2. The stats rows live in a plain object, so a store update that changed no
       tracked value did not repaint the panel: it kept the snapshot painted
       before the first load ("no tokens reported yet") even after the data
       arrived. A revision counter the render reads fixes that.
    3. The in-flight placeholder read the plain `loading` guard from inside a
       tracked expression, so it reported whatever that variable held at the
       last repaint — leaving "scanning…" on screen next to loaded stats. The
       placeholder is now driven by a reactive `scanning` flag that is cleared
       in the same update that bumps `rev`.
    """
    tui = _tui_text()
    assert "s.startsWith(HARNESS_PREFIX)" in tui, "count harness skills only"
    assert "d.rev = Number(d.rev ?? 0) + 1" in tui, "loads must notify the store"
    assert "view.rev === 0 || loading" not in tui, (
        "the placeholder must not read the non-reactive loading guard"
    )
    assert "{view.scanning ?" in tui
    assert "d.scanning = true" in tui and "d.scanning = false" in tui, "cleared per load"
    # the slow sources (location-store syncs, the message walk, the context
    # limit) must not re-run on the cheap poll: a blocking provider.sync()
    # every few seconds is what kept the placeholder on screen. An unlatched
    # panel still re-enters, but on the 2s retry floor, not on every tick.
    assert "const scanSlow = async (loc: any, data_: Rec)" in tui
    assert "if (full || (!scanned && Date.now() >= slowNext)) {" in tui
    assert "await settle(scanSlow(loc, data_), SCAN_MS)" in tui
    assert "void load(true)" in tui and "await load(true)" in tui
    # the poll stands down when nothing has been drawn: the same entrypoint is
    # loaded in the long-lived server process, where no slot ever renders
    assert "lastRender === 0 || Date.now() - lastRender > POLL_MS * 4" in tui
    assert tui.count("rendered(props)") == 3, "every slot render marks the panel on-screen"
    # skill rows drop the shared namespace — the sidebar is 46 columns wide and
    # "harness-" repeats on every one of the 11 rows
    assert 'replace(/^harness-/, "")' in tui
    # ...and the detail list is the session's USAGE, not the installed catalogue
    # (the inventory lives in the value: `3 used · 19 installed`).
    assert "data.skillsUsed.map((s, i) =>" in tui
    assert "data.skills.map((s) =>" not in tui
    # Solid re-runs tracked JSX expressions, not the render body: detail rows must
    # be built inside the JSX expression, or they freeze at the first paint
    # a truncated list always says how many more exist: "11 available" over
    # five rows was the count/list mismatch users called inaccurate
    assert "rows: string[] = all.length ? all.slice(0, DETAIL_LIMIT) : [props.empty]" in tui
    assert "if (all.length > DETAIL_LIMIT) rows.push(`… +${all.length - DETAIL_LIMIT} more`)" in tui
    # a failed load surfaces in the panel (cli-side console.error is not logged)
    assert 'd.note = notes[0] ?? ""' in tui
    assert "cut(view.note, 40)" in tui


def test_tui_panel_never_wedges_and_reads_like_opencode():
    """Driving the real TUI on 2.0.11 showed the panel stuck on
    `harness · no session` with every stat at zero and `scanning…` on screen at
    the end of a 26s run — while a live probe proved `sidebar.content` DOES
    receive the active `sessionID` and `data.session.get(sid)` returns real
    tokens. The wedge was the load mutex: the setup-time load (no session id
    yet) was still in flight inside a store `sync()`, so the load that the first
    slot render triggered returned early and the panel never got a second turn.

    Contracts that keep that from coming back — plus the ones that stop the
    panel from reading as a foreign overlay rather than part of opencode.
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()

    # 1. every scan is time-boxed, so the panel always settles
    assert "const SCAN_MS" in tui
    assert "function settle(p: any, ms: number)" in tui
    assert "await settle(scanSlow(loc, data_), SCAN_MS)" in tui
    for store in ("model", "provider", "agent", "skill"):
        assert f"settle(store?.{store}?.sync?.(loc), SCAN_MS)" in tui, store
    assert "settle(data_?.session?.sync?.(sessionID, { children: true }), SCAN_MS)" in tui

    # 2. a `full` load requested while one is in flight is queued, not dropped
    assert "if (loading) {" in tui and "pendingFull = pendingFull || full" in tui
    assert "if (pendingFull) {" in tui and "pendingFull = false" in tui

    # 3. the header never names a missing session: the id is shown or omitted
    assert 'view.sessionID || "no session"' not in tui
    assert 'view.sessionID || ""' in tui

    # 4. opencode's own numbers, so the panel agrees with the app's readout:
    #    total tokens = input+output+reasoning+cache read+write, cost from the
    #    session store's cost accessor rather than a re-derived sum
    assert "function totalTokens(tokens: Rec | null): number" in tui
    for field in ("input", "output", "reasoning"):
        assert f"Number(tokens.{field} ?? 0)" in tui, field
    assert "Number(cache.read ?? 0)" in tui and "Number(cache.write ?? 0)" in tui
    assert "data_?.session?.cost?.(sessionID)" in tui

    # 5. a usage bar must never read as "unused": 1% of 8 cells rounds to zero
    assert "if (clamped > 0 && filled < 1) filled = 1" in tui

    # 6. the in-flight marker is a glyph in the header, not a sentence that can
    #    be left behind by a load that never finishes
    assert "scanning skills · memory · todos" not in tui
    assert '{view.scanning ?' in tui

    # 7. a load must ASK for a repaint. The rows come from a plugin store and
    #    from plain reads, so nothing tells opencode to redraw the sidebar: on a
    #    real session the store updates landed (rev 0 -> 4, session id, 14
    #    skills) while the screen kept its all-zero first paint. Verified fixed
    #    by reading the painted text out of the pty stream, which then contained
    #    `harness ses_… · 11 available` and `Tokens 11.8k · $0.0000`.
    assert "const repaint = () =>" in tui
    assert "r?.requestRender" in tui and 'typeof fn === "function"' in tui
    assert "setTimeout(() => {" in tui, "the repaint request must be deferred"
    # every state write repaints (that is the only path a load's data takes out)
    assert "      repaint()\n    }" in tui, "patch() must request the repaint"


def test_tui_models_rows_are_computed_on_every_load():
    """The Models row was built only inside the once-per-session slow scan, from
    a message store that is EMPTY until its own sync lands — so it sat at
    "0 used" for a whole session unless the session changed or the user ran
    /harness-refresh, and the detail rows claimed "1 step" regardless.

    The message walk is a local read, so it runs on every load; the store syncs
    stay on the slow half; and one nudge per session picks the rows up with the
    session instead of up to POLL_MS later.
    """
    tui = _tui_text()

    assert "const scanModels = (data_: Rec): void => {" in tui
    assert "scanSlow = async (loc: any, data_: Rec)" in tui
    assert "        scanModels(data_)\n" in tui, "the walk must run on every load"
    # ...and outside the slow gate, not behind its `scanned` flag (the gate now
    # carries the retry floor, so the walk must not sit behind that either)
    gate = tui.index("if (full || (!scanned && Date.now() >= slowNext)) {")
    assert "scanModels" not in tui[gate:tui.index("\n        }\n", gate)]
    assert "warmedFor = sessionID" in tui and "warmTimer = setTimeout(() => {" in tui
    # real step counts, not a hard-coded "1 step", justified left/right via
    # space-between: model left, steps right, split by a `·`
    # separator so the name can never glue to the count (`…2 steps`).
    # Step rows carry the FULL model id — no pre-truncation: a full name
    # (~30ch) + ` · N steps` (~12ch) fits the ~46-col panel, and both Row()
    # value cells truncate, so a narrow panel clips instead of overlapping.
    assert 'e.steps === 1 ? "" : "s"' in tui
    assert "`${name} · ${e.steps} step" in tui, "step rows carry the full model id"
    assert "cut(name, 18)" not in tui, "no pre-truncation on step rows"
    assert "padEnd(18)" not in tui, "space-between owns the alignment, not table padding"
    scan = tui[tui.index("const scanModels = (data_: Rec): void => {"):tui.index("const load = async")]
    assert "shortModel" not in scan, "step rows group and render the full model id"
    assert "splitModel(modelId(m?.model) || data.model)[1]" in scan, (
        "grouping key is the full model part (provider prefix stripped, never cut)"
    )
    assert "`${data.model} · selected`" in scan, "fallback shows the full selected model"
    # a session that has sent nothing still shows the selected model — as a
    # "fallback" row that is NOT counted as usage ("1 used" before the first
    # message was the old lie)
    assert "· selected`" in tui
    assert 'kind: "fallback"' in tui
    # provider lines are plain grouping headers: the catalog count ("kilo ·
    # 392 models") was inventory trivia and its source shape drifts (a
    # Provider.Info row has no models map on 2.0.14), so it is gone entirely
    assert "modelList" not in tui
    assert "`${cut(prov, 20)}:`" in tui
    # the value counts providers the session ROUTED through, not the ones
    # installed ("3 used · 6 providers" was the wrong data users saw)
    assert "data.provsUsed = byProv.size" in tui
    assert "d.providers = data.provsUsed" in tui
    assert "provEntries" not in tui


def test_tui_workers_row_shows_the_rlm_pool():
    """The RLM pool is project state, so it belongs in the panel next to the
    todos: the row reports how many workers are unfinished right now and lists
    the newest rows. The COUNT comes from SQL rather than the displayed window
    (a long worker can fall outside the newest rows while short ones finish),
    and the row deliberately does NOT re-derive `stale` — `harness doctor` owns
    that rule (`budgets.worker_timeout_s` × 2) and a second copy would drift, so
    the age is printed instead (`◐ build:panel · running 42m`).
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()

    # same DB as the todos/facts, one read-only open for all three
    assert "const readProjectState = async (directory: string, sid: string)" in tui
    assert tui.count("await import(\"bun:sqlite\")") == 1, "one connection for the state DB"
    assert "SELECT name, status, updated FROM workers ORDER BY rowid DESC LIMIT ?" in tui
    assert "SELECT count(*) AS n FROM workers WHERE status IN ('queued','running')" in tui

    # the pool's own vocabulary and the honest age, in epoch seconds
    assert 'done: "●", running: "◐", queued: "○", error: "✕", timeout: "!", stale: "~"' in tui
    assert 'const WORKER_LIVE = new Set(["queued", "running"])' in tui
    assert "function age(updated: unknown): string" in tui
    assert "/ 1000" in tui, "rlm writes epoch seconds, not milliseconds"
    assert "STALE_MS" not in tui and '= "stale"' not in tui, "the stale rule stays doctor's"

    # the value is the live occupancy of a pool that EXISTS; an empty pool
    # hides the row (a permanent "Workers none" was panel clutter, not state).
    # The value is segmented now so the live dot can breathe (valueParts); the
    # words are unchanged: "N active" / "idle".
    assert 'n ? `${n} active` : "idle"' in tui
    assert "return !view.workers" in tui
    assert '(no workers in this project)' in tui


def test_tui_todo_row_reads_the_harness_space_without_auto_expanding():
    """The Todo row is backed by the HARNESS todo space — the table the server
    half's `todowrite` writes — not by opencode's `todo` table, which nothing
    past 2.0.13 writes (the row was permanently empty).

    It deliberately does NOT open itself: opencode ships its own todo UI, and
    two expanded lists at once were the reported bug. The count is shown until
    the user opens the row.
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()

    # this session's list, else the newest list in the project (the plan the
    # project is actually following) — both from the harness store
    assert "SELECT text, status FROM todos WHERE session = ?" in tui
    assert "SELECT text, status FROM todos ORDER BY id DESC LIMIT ?" in tui
    assert "stateDb(directory)" in tui
    assert "opencode.db" not in tui, "the panel must not read opencode's dead todo table"
    # the glyphs match what todowrite reports back
    assert 'completed: "●", in_progress: "◐", cancelled: "✕", pending: "○"' in tui

    # a fallback list is labelled as the project's, never passed off as this
    # session's
    assert "out.todosFallback = !mine.length && rows.length > 0" in tui
    assert 'view.todosProject ? " · project" : ""' in tui

    # no auto-expand: opencode's own todo row is the one that opens
    assert 'open.add("todo")' not in tui
    assert "if (todoSig !== (d.todoSig ?? \"\")) {" not in tui

    # several rows may be open, so the footer reports how many
    assert "${openCount()} expanded" in tui


def test_plugin_has_no_model_routing_or_council_tools():
    """Model choice is opencode's; the plugin must not route it.

    A `models_route`/`panel_route`/`council` tool would re-introduce per-role
    pins the owner did not ask for. Only model awareness (`models_status`)
    remains, and no dispatch carries a `model` field.
    """
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[0]).read_text()
    for gone in ('"models_route"', '"panel_route"', '"council"'):
        assert gone not in text, gone
    assert '"models_status"' in text
    assert "model#variant" not in text
    assert "Pass each pin as the `model` field" not in text


def test_tui_memory_row_digests_facts_by_kind():
    """The Memory list is a briefing, not the newest six rows.

    It used to print each fact bare, cut at 30 cols: a decision, a blocker and
    a stray note all read as the same unlabelled fragment (`Posted both.
    Updating the…`), and 70 progress notes buried the handful of facts that
    matter. digestFacts() now labels each fact by kind, ages it, and shows one
    line per kind (blocked first). Behaviour is covered by
    tests/test_tui_memory.py; this pins the wiring.
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()
    assert "function digestFacts(rows: Rec[], total = rows.length, slots = FACT_SLOTS): string[]" in tui
    assert "const FACT_KINDS: Array<{ kind: string; label: string; mark: string }>" in tui
    assert "function factKind(text: unknown): string" in tui
    assert "out.facts = digestFacts(" in tui
    assert "SELECT text, ts FROM facts ORDER BY id DESC LIMIT ?" in tui


# Parses each entrypoint with Bun's transpiler (JSX-aware, no module
# resolution). A broken tui.tsx is otherwise only visible as a WARN in
# opencode's log ("plugin operation failed … stage=read") with nothing in the
# UI — the plugin simply does not load and the sidebar/panel stay empty.
TRANSPILE = r"""
const results: any[] = []
for (const p of process.argv.slice(2)) {
  try {
    const code = await Bun.file(p).text()
    const js = new Bun.Transpiler({ loader: "tsx" }).transformSync(code)
    results.push({ file: p, ok: true, bytes: js.length, error: null })
  } catch (e: any) {
    results.push({ file: p, ok: false, bytes: 0, error: String(e?.message ?? e) })
  }
}
console.log(JSON.stringify(results))
"""


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_plugin_entrypoints_parse(tmp_path):
    """Both entrypoints must parse: the TUI compiles tui.tsx with its own
    pipeline, so a syntax error takes the whole TUI half of the plugin down."""
    from harness.cli import _plugin_files
    script = tmp_path / "transpile.ts"
    script.write_text(TRANSPILE)
    r = subprocess.run([BUN, "run", str(script), *_plugin_files()],
                       capture_output=True, text=True, timeout=120, cwd=str(REPO_ROOT))
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert len(out) == 2, out
    for entry in out:
        assert entry["ok"], f"{entry['file']} failed to parse: {entry['error']}"
        assert entry["bytes"] > 500, entry


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_plugin_features(tmp_path):
    from harness.cli import _plugin_files
    script = tmp_path / "features.ts"
    script.write_text(FEATURES)
    # HOME is pointed at tmp so nothing here can reach the developer's real
    # fact DB (facts come from <project>/.opencode/harness/sessions.db only)
    env = {**os.environ, "HOME": str(tmp_path)}
    r = subprocess.run([BUN, "run", str(script), _plugin_files()[0]],
                       capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT), env=env)
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])

    # temp confinement: plugin setup() must point the process tree's TMPDIR
    # at a .opencode/temp/ path so children (bun/node caches, LSP
    # servers, agent tools) write inside the project, never the system temp
    assert out["tmpdirConfined"] is True, out.get("tmpdirConfined")
    # ...and a command that hardcodes the system temp is redirected into that
    # same project dir before the shell runs (TMPDIR cannot reach a typed path)
    assert "/tmp/" not in out["tempRedirect"], out["tempRedirect"]
    assert out["tempRedirect"].endswith(".opencode/temp/opencode/scratchpad"), out["tempRedirect"]
    # two occurrences of the path in the command, each re-rooted once into the
    # project temp -- a second rewrite would nest the root again and show 6+
    assert out["tempRedirect"].count(".opencode/temp") == 4, out["tempRedirect"]
    assert out["tempKeep"] == "cat /tmpfile && echo ok", out["tempKeep"]
    assert out["tempReadUntouched"] == "/tmp/notes.txt", out["tempReadUntouched"]

    # seeding registers every bundled skill once, and reload does not duplicate
    assert out["seedCount"] >= 11, out["seedCount"]
    assert out["seedIdempotent"], (out["seedCount"], out["seedIdempotent"])
    # ...and it never re-registers a skill the host already advertises
    assert out["hostSeedDupes"] == 0, out["hostSeedDupes"]
    assert "\n- harness-ponytail:" not in "\n" + out["hostList"], out["hostList"][:300]
    # two ids for one skill are one row, under the host's id
    assert out["dedupeRows"] == 1, out["dedupeFirst"]
    assert out["dedupeHarnessId"] is False, out["dedupeFirst"]
    # a project that never opted in keeps its own default agent and tool list
    assert out["offTools"] == 0, out["offTools"]
    assert out["offSeeds"] == 0, out["offSeeds"]
    assert out["offHooks"] == 0, out["offHooks"]
    assert out["offReturnedNull"] is True

    # skills_list: word-boundary descriptions, count, builtin + seeds
    assert out["firstLine"].startswith("- opencode: Built in."), out["firstLine"]
    assert "…" in out["firstLine"] and len(out["firstLine"]) < 260, out["firstLine"]
    assert out["hasCount"], out["listed"][-80:]

    # memory_recall: matches keyword facts, never dumps unrelated rows
    assert "codemode false" in out["recallHit"], out["recallHit"]
    assert "socks" not in out["recallHit"], out["recallHit"]
    for key in ("recallMiss", "recallNoTerms", "recallEmpty", "recallNull"):
        assert out[key] == "(nothing recalled — verify from the transcript instead)", (key, out[key])
    # a fact the session's own messages already carry is not recalled again,
    # while a fact the transcript does not hold still comes back
    assert out["recallCtxHook"] == "function", out["recallCtxHook"]
    assert out["recallInContext"].startswith("(no new facts"), out["recallInContext"]
    assert "codemode false" in out["recallNotInContext"], out["recallNotInContext"]

    # skill_view: virtual builtin bodies, both id and name, clear misses
    assert out["viewBuiltin"] == "BUILTIN BODY"
    assert out["viewByname"] == "BUILTIN BODY"
    assert "needs an id" in out["viewNoId"]
    assert out["viewUnknown"] == "skill not found: nope"
    assert out["viewMissingRef"].startswith("not found: references/x.md")
    assert "path escapes" in out["viewTraversal"], out["viewTraversal"]

    # seeding + reads still work when the server's skill list is unusable
    assert out["seedList"].count("harness-") >= 11 and out["hasCount"], out["seedList"][:120]
    assert out["seedView"].startswith("---\nname: using-agent-skills"), out["seedView"]

    # condensing
    assert out["condenseShrank"] and out["condenseKeepsHeadTail"]
    assert "harness: condensed" in out["condenseMarker"], out["condenseMarker"]
    assert out["condenseKeepsError"] and out["condenseKeepsSmall"] and out["condenseKeepsErrorStatus"]
    assert out["condenseTolerant"] is None, out["condenseTolerant"]

    # compaction brief: newest facts first, idempotent, tolerant, silent with no facts
    assert out["briefCount"] == 1, out["briefCount"]
    assert out["brief"].startswith("Harness memory brief"), out["brief"][:120]
    assert out["brief"].index("socks") < out["brief"].index("codemode"), out["brief"]
    assert out["briefIdempotent"] == 1
    assert out["briefThrew"] is None, out["briefThrew"]
    assert out["briefWithoutFacts"] == 0

    # the todo space opencode 2.x lacks: todowrite/todoread persist into the
    # harness store under the OPENCODE session id, and the write replaces the
    # list rather than appending to it
    assert out["todoNoSession"].startswith("todowrite needs an active session"), out["todoNoSession"]
    assert "3 todos in this session" in out["todoWrite"], out["todoWrite"]
    assert out["todoRead"] == "● first thing\n◐ second thing\n○ third thing", out["todoRead"]
    assert out["todoReadEmpty"].startswith("(no todos in this session"), out["todoReadEmpty"]
    assert out["todoBare"].startswith("(no todos in this session"), out["todoBare"]
    # junk input (strings, nulls, missing content) writes nothing and never throws
    assert "0 todos in this session" in out["todoGarbage"], out["todoGarbage"]
    assert out["todoReplace"] == "○ only this", out["todoReplace"]
    assert out["todoRows"] == [
        {"session": "ses_todo_smoke", "text": "only this", "status": "pending"},
        {"session": "ses_other", "text": "other session row", "status": "pending"},
    ], out["todoRows"]
    # open todos ride into the compaction brief, completed ones do not, and the
    # facts are still there alongside them
    assert "Harness memory brief" in out["briefWithTodos"], out["briefWithTodos"]
    assert "Open todos (harness todo space):" in out["briefWithTodos"], out["briefWithTodos"]
    assert "only this" in out["briefWithTodos"], out["briefWithTodos"]
    assert "first thing" not in out["briefWithTodos"], out["briefWithTodos"]
    assert "codemode false" in out["briefWithTodos"], out["briefWithTodos"]

    # future-host degradation: an opencode upgrade that renames/removes a ctx
    # API costs only its own feature — activation never throws, tools that do
    # not depend on the lost API still register, one bad editor.add does not
    # sink the other tools, and a drifted DB schema degrades to an answer.
    assert out["degradeNoSkillTransform"] is True
    assert out["degradeNoSkillTransformTools"] == out["toolCount"] and out["degradeNoSkillTransformHooks"] == 4
    assert out["degradeNoToolTransform"] is True
    assert out["degradeNoToolTransformSeeds"] >= 11 and out["degradeNoToolTransformHooks"] == 4
    assert out["degradeNoToolHook"] is True
    assert out["degradeNoToolHookTools"] == out["toolCount"] and out["degradeNoToolHookCondense"] is False
    assert out["degradeNoSessionHook"] is True
    assert out["degradeNoSessionHookTools"] == out["toolCount"] and out["degradeNoSessionHookBrief"] is False
    assert out["degradePartialAdd"] is True
    assert out["degradePartialAddTools"] == sorted(set(ALL_TOOLS) - {"skill_view"})
    assert out["degradeNoList"] is True and out["degradeNoListSeeds"] >= 11
    assert out["degradeSchemaDrift"] == "(nothing recalled — verify from the transcript instead)", out["degradeSchemaDrift"]
    assert out["degradeSchemaDriftBrief"] == 0

    # agent_reach: management verbs never reach the CLI, leading '-' values are
    # rejected before spawn, non-http(s) URLs are refused, and a missing
    # optional binary answers with the one-line docs hint
    assert "only read-only actions" in out["agentReachSetup"], out["agentReachSetup"]
    assert "only read-only actions" in out["agentReachLogin"], out["agentReachLogin"]
    assert "must not start with '-'" in out["agentReachFlagQuery"], out["agentReachFlagQuery"]
    assert "valid http:// or https:// URL" in out["agentReachBadUrl"], out["agentReachBadUrl"]
    assert out["agentReachMissing"] == "optional agent-reach not installed — see docs/agent-reach.md", out["agentReachMissing"]


def test_plugin_registers_permission_review_hook():
    """opencode asks for shell commands the generated allowlist missed (and
    env-prefixed ones whose saved pattern cannot match); the hook settles only
    ask decisions on simple commands with risk.py's verdict, fail-closed."""
    srv = _srv_text()
    assert "export function permissionShellCandidates" in srv
    assert 'typeof ctx?.permission?.hook !== "function"' in srv
    assert 'ctx.permission.hook("evaluate"' in srv
    block = srv[srv.index('ctx.permission.hook("evaluate"'):]
    assert "permissionShellCandidates(event.action, event.effect, event.resources)" in block
    assert '"risk", "check", cmd, "--kind", "shell", "--json"' in block
    assert 'parsed.ask === false && parsed.risk !== "destructive"' in block
    assert 'event.effect = "allow"' in block
    assert "event.effect = \"deny\"" not in block


def test_plugin_agent_reach_tool_is_guarded():
    """agent_reach exposes only the four read-only Agent-Reach actions through
    no-shell argv built by the pure validator, with timeout/cap via run()."""
    srv = _srv_text()
    assert "export function agentReachArgv" in srv
    assert 'const AGENT_REACH_ACTIONS = ["channels", "version", "read", "search"] as const' in srv
    assert 'name: "agent_reach"' in srv
    block = srv[srv.index('name: "agent_reach"'):]
    assert "const built = agentReachArgv(input)" in block
    assert "run(built.argv, undefined, 30000)" in block
    assert "optional agent-reach not installed — see docs/agent-reach.md" in block
    assert "Bun.spawn(" not in block and "spawn(" not in block
    assert not re.search(r"^\s*import\s+(type\s+)?[{\*\w]", srv, re.M), "plugin must not use static imports"


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_plugin_setup_registers_through_ctx(tmp_path):
    from harness.cli import _plugin_files
    smoke = tmp_path / "smoke.ts"
    smoke.write_text(SMOKE)
    r = subprocess.run([BUN, "run", str(smoke), _plugin_files()[0]],
                       capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT))
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["id"] == "harness"
    assert out["returned"] is None, "setup must not return a hooks object"
    assert out["hooks"] == ["tool:execute.after", "session:compaction", "session:context", "tool:execute.before"]
    assert [t["name"] for t in out["tools"]] == ALL_TOOLS
    for t in out["tools"]:
        assert t["input"] == "object" and t["execute"] == "function"
        # codemode:false == exposed as a direct tool (the v2 default hides it
        # in the Code Mode catalog, where calling it by name fails)
        assert t["direct"] is True, f"{t['name']} is not a direct tool"
    # every executor answers with a content string (the v2 tool result shape)
    assert set(out["execs"]) == set(ALL_TOOLS)
    assert all(v == "string" for v in out["execs"].values()), out["execs"]
    # bundled seeds are registered in opencode's skill shape
    assert out["skills"], "no skills seeded"
    for s in out["skills"]:
        assert s["id"].startswith("harness-") and s["path"] == "string" and s["content"] == "string"
    # a virtual builtin skill (path on no real file) resolves from inline content
    assert out["views"]["builtin"] == {"ok": True, "text": "# OpenCode\n\nBuiltin body."}, out["views"]
    # a missing reference file (and an unknown id) answer with text, never throw
    assert out["views"]["builtinRef"]["ok"] is True, out["views"]
    assert "references/nope.md" in out["views"]["builtinRef"]["text"]
    assert out["views"]["unknown"] == {"ok": True, "text": "skill not found: does-not-exist"}, out["views"]
    assert out["views"]["noId"]["ok"] is True and "needs an id" in out["views"]["noId"]["text"]
    # condensing shrinks oversized success output and leaves errors untouched
    assert out["condensed"] == [True, True]


def test_plugin_install_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    from harness.cli import _opencode_config_path
    r = subprocess.run([sys.executable, "-m", "harness", "plugin", "install"],
                       capture_output=True, text=True, timeout=60,
                       cwd=str(REPO_ROOT))
    assert r.returncode == 0, r.stderr[:300]
    plugdir = Path(os.environ["XDG_CONFIG_HOME"]) / "opencode" / "plugins"
    # directory layout: server entrypoint + TUI entrypoint (the tui one is what
    # makes the TUI plugin list include harness)
    assert (plugdir / "harness" / "server.ts").exists()
    assert (plugdir / "harness" / "tui.tsx").exists()
    r = subprocess.run([sys.executable, "-m", "harness", "plugin", "install"],
                       capture_output=True, text=True, timeout=60,
                       cwd=str(REPO_ROOT))
    assert r.returncode == 0
    # native managed agents are installed too, not opencode.json mutation
    agents_dir = Path(os.environ["XDG_CONFIG_HOME"]) / "opencode" / "agents"
    assert (agents_dir / "harness-orchestrator.md").exists()
    assert not _opencode_config_path().exists()
    # a legacy single-file install is superseded, not left behind to double-load
    legacy = plugdir / "harness.ts"
    legacy.write_text("// stale single-file install")
    r = subprocess.run([sys.executable, "-m", "harness", "plugin", "install"],
                       capture_output=True, text=True, timeout=60,
                       cwd=str(REPO_ROOT))
    assert r.returncode == 0 and not legacy.exists(), "legacy harness.ts must be removed"
    r = subprocess.run([sys.executable, "-m", "harness", "plugin", "uninstall"],
                       capture_output=True, text=True, timeout=60,
                       cwd=str(REPO_ROOT))
    assert r.returncode == 0 and "removed plugin dir" in r.stdout
    assert not (plugdir / "harness").exists()
    assert not (agents_dir / "harness-orchestrator.md").exists()


def test_plugin_records_last_skill_compaction_and_risk():
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[0]).read_text()
    assert "async function writeUiState" in text
    assert 'name: "risk_check"' in text
    assert 'await writeUiState(directory, {' in text
    assert 'last_skill: { id:' in text
    assert 'last_compaction:{'.replace(" ", "") in text.replace(" ", "")
    assert 'last_risk:' in text


def test_tui_reads_ui_state_and_vcs():
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[1]).read_text()
    assert "ui-state.json" in text
    assert "data.lastCompaction" in text
    assert "data.lastSkill" in text
    assert "data.lastRisk" in text
    assert "data.vcsKnown" in text
    assert "ctx.vcs.status" in text


def test_tui_vcs_falls_back_to_git_when_host_lacks_status():
    """Hosts without ctx.vcs.status must still fill the Files row: the TUI
    spawns git itself (porcelain + numstat) and only then marks the data as
    known. A git failure leaves vcsKnown false so the row stays 'unavailable'.
    """
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[1]).read_text()
    assert "--porcelain=v1" in text
    assert "--numstat" in text
    assert '"git"' in text
    assert "Bun.spawn" in text
    assert "data.vcsKnown = true" in text


def test_tui_rows_pad_columns():
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[1]).read_text()
    assert ".padEnd(" in text
    assert ".padStart(" in text


def test_tui_feedback_colors_have_literal_fallbacks():
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[1]).read_text()
    assert "feedback?.success" in text
    assert "feedback?.error" in text


def test_tui_tokens_row_shows_children_split():
    """Tokens details are one label/value pair per line.

    Packed pairs (`input 897,811 · output 60,762`) truncated into each other
    ("input 897,811output 60,762") because splitRow() justifies at the FIRST
    " · " — so each metric gets its own line, the subagent note folds onto
    the output line, and the workers split is one field per line.
    """
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[1]).read_text()
    for line in (
        "`input · ${numfmt(t.input)}`",
        "`output · ${numfmt(t.output)}${incl}`",
        "`reasoning · ${numfmt(t.reasoning)}`",
        "`cache · ${kfmt(cache.read)}`",
        "`cache write · ${numfmt(cache.write)}`",
        "`↳ workers input · ${numfmt(data.subSplit.input)}`",
        "`↳ workers output · ${numfmt(data.subSplit.output)}`",
        "`+ ${subN} subagent",
    ):
        assert line in text, line
    # the packed pairs are gone: no line may carry two metrics
    assert "`input ${numfmt(t.input)} · output" not in text
    assert "`reasoning ${numfmt(t.reasoning)} · cache" not in text
    assert "↳ workers:" not in text
    # ...while the subagent note survives, folded onto the output line
    assert "incl." in text


def test_tui_window_value_shows_tokens_per_sec():
    """The last turn's tokens/sec rides the Window header, not Models rows.

    A `· rate` suffix on the step row jammed name, steps and tok/s together on
    narrow panels (the right value cell had flexShrink 0 with no truncate, so
    the cells collided instead of clipping). Step rows are back to
    `name · N steps` for clean splitRow() justification; the rate prefixes the
    Window header value ahead of the bar (`1,234 tok/s █░░░░░░░ 5%`) — and only
    when it is a real measurement, so an unmeasurable window renders exactly
    as before. No new store sync, fetch or host call: scanModels still reads
    only the already-listed messages.

    The rate IS opencode's own definition (its `$a` beside the assistant
    footer in the shipped binary): the turn's output+reasoning tokens over
    its summed streamed−created durations — never input/cache tokens, never
    a wall span. The old wall-span rate counted both and read ~36x high live.
    """
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[1]).read_text()
    assert "function lastTurn(msgs: Rec[]): Rec[]" in text
    assert "function turnRate(turn: Rec[]): string" in text
    assert "tok/s" in text
    assert '"—/s"' not in text, "unmeasurable renders as no prefix, never a sentinel"
    assert "function modelRate" not in text and "function msgSpan" not in text, (
        "the wall-span machinery is gone"
    )
    # opencode's numerator/denominator (its $a): output+reasoning over summed
    # streamed−created — never input/cache totals, never a completed stamp.
    rate = text[text.index("function turnRate"):text.index("function asArray")]
    assert "m?.tokens?.output" in rate and "m?.tokens?.reasoning" in rate
    assert "t?.streamed" in rate
    assert "totalTokens" not in rate, "input+cache must not enter the rate"
    assert "t?.completed" not in rate, "tool-wait gaps (completed−streamed) must not enter the denominator"
    # Models rows carry no rate: no suffix on the step row, no rate-only row.
    assert "` · ${rate}`" not in text, "no rate suffix on Models step rows"
    assert "`tok/s · —/s`" not in text, "no rate-only Models row either"
    assert "`${name} · ${e.steps} step" in text, "rows are back to name · N steps"
    scan = text[text.index("const scanModels = (data_: Rec): void => {"):text.index("const load = async")]
    assert "turnRate(lastTurn(mine))" in scan, "this session's last turn, like the Window number itself"
    assert "msgSpan" not in scan and "modelRate" not in scan and "firstTs" not in scan
    assert "{ steps: 0, cost: 0 }" in scan, "model groups keep steps+cost only — the rate left them"
    assert "data.currentRate" in scan, "the measured rate travels to the Window value"
    for banned in ("sync?.(", "fetch(", "import("):
        assert banned not in scan, f"scanModels must not gain a data source: {banned}"
    # Window header: `<rate> ` ahead of the bar when real, byte-identical shape
    # when not (no placeholder, no sentinel noise).
    win = text[text.index("const windowValue = "):text.index("const windowFg = ")]
    assert "data.currentRate" in win
    assert "${prefix}${bar(pct())} ${pct()}%" in win, "rate + bar + pct stay one value string"
    assert "${bar(pct())} ${pct()}%" in win
    assert '"—/s"' not in win, "an unmeasurable window shows no rate noise"
    # Flex priority: the right stat NEVER clips (flexShrink 0, no truncate,
    # pinned right) while the left name yields (flexGrow 1, minWidth 0,
    # truncate). Clipping the value side cut the IMPORTANT side
    # (`muse-spark-1.3-contributor-free414…`, `fledge-alpha-free44 steps`).
    assert '<text fg={rightFg} flexShrink={0} wrapMode="none">' in text
    assert '<text fg={rightFg} flexShrink={0} wrapMode="none" truncate>' not in text
    assert '<text fg={fg} flexGrow={1} minWidth={0} wrapMode="none" truncate>' in text
    assert '<text fg={fg} flexShrink={0} wrapMode="none">' in text
    assert '<text fg={fg} flexShrink={0} wrapMode="none" truncate>' not in text
    # step rows carry the full `N steps` stat, so e.g. `383 steps` renders whole
    assert '`${name} · ${e.steps} step' in text


# Drives the REAL helpers sliced out of tui.tsx (type Rec … HarnessTui —
# pure functions, no imports, no JSX; node strips the types natively) with a
# small fixed message fixture, proving the Window rate equals opencode's own
# figure for the same fixture and NOT the old wall-span figure.
RATE_CHECK = r"""
const C = 1791348000000
const msgs = [
  // stale assistant from BEFORE the turn: lastTurn must stop at the user
  // message, so its 99999 output tokens never enter the numerator.
  { role: "assistant", tokens: { input: 1, output: 99999, reasoning: 0, cache: { read: 0, write: 0 } },
    time: { created: C - 100000, streamed: C - 99000, completed: C - 98000 } },
  { role: "user", text: "go" },
  // turn message 1: 132 output+reasoning tokens in 2.0s of generation, then
  // a 7s tool wait (completed−streamed) that must NOT enter the denominator.
  { role: "assistant", tokens: { input: 5000, output: 120, reasoning: 12, cache: { read: 20000, write: 0 } },
    time: { created: C, streamed: C + 2000, completed: C + 9000 } },
  // turn message 2: 120 output+reasoning tokens in 2.0s.
  { role: "assistant", tokens: { input: 8000, output: 108, reasoning: 12, cache: { read: 40000, write: 0 } },
    time: { created: C + 12000, streamed: C + 14000, completed: C + 15000 } },
]
const turn = lastTurn(msgs)
// The OLD wall-span figure for the same turn, for contrast: every token
// kind (input+cache included) over last−first.
const tot = (t) => (t?.input ?? 0) + (t?.output ?? 0) + (t?.reasoning ?? 0) + (t?.cache?.read ?? 0) + (t?.cache?.write ?? 0)
const oldToks = turn.reduce((n, m) => n + tot(m.tokens), 0)
const oldSecs = (Math.max(...turn.map((m) => m.time.completed)) - Math.min(...turn.map((m) => m.time.created))) / 1000
const check = (label, got, want) => {
  if (got !== want) throw new Error(`${label}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`)
}
check("turn", turn.length, 2)
check("rate", turnRate(turn), "63 tok/s")
check("old wall-span figure", `${Math.round(oldToks / oldSecs).toLocaleString("en-US")} tok/s`, "4,883 tok/s")
check("empty", turnRate([]), "")
check("no streamed", turnRate([{ role: "assistant", tokens: { output: 10 }, time: { created: C } }]), "")
check("no output", turnRate([{ role: "assistant", tokens: { input: 5 }, time: { created: C, streamed: C + 1000 } }]), "")
check("zero duration", turnRate([{ role: "assistant", tokens: { output: 10 }, time: { created: C, streamed: C } }]), "")
console.log(JSON.stringify({ rate: turnRate(turn), oldStyle: `${Math.round(oldToks / oldSecs).toLocaleString("en-US")} tok/s` }))
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_tui_window_rate_matches_opencodes_definition(tmp_path):
    """Executable proof that the Window rate is opencode's tok/s, not ours.

    Fixture: two turn assistants carrying (120+12) and (108+12)
    output+reasoning tokens over 2.0s + 2.0s of streamed−created generation
    (252 tokens / 4s = 63 tok/s), alongside input/cache.read in the tens of
    thousands and a 7s tool wait after the first stream. opencode's own
    definition — the `$a` beside the assistant footer in the shipped
    `~/.opencode/bin/opencode` binary (v2.0.24: T = sum of tokens.output +
    tokens.reasoning over the assistant tail since the previous user message,
    P = sum of time.streamed − time.created in ms, rate = T / (P / 1000),
    undefined unless every tail message carries streamed with T > 0, P > 0;
    ms units verified against ~/.local/share/opencode/opencode.db, where
    time.created/streamed/completed read ~1.79e12) — gives "63 tok/s" for
    this fixture, while the old wall-span figure (every token kind over
    last−first) gives "4,883 tok/s". The test asserts both, plus the guards.
    """
    from harness.cli import _plugin_files
    src = Path(_plugin_files()[1]).read_text()
    start = src.index("type Rec = Record<string, any>")
    end = src.index("const HarnessTui = {")
    assert 0 <= start < end, "helper slice markers missing from tui.tsx"
    script = tmp_path / "rate.ts"
    script.write_text(src[start:end] + RATE_CHECK)
    r = subprocess.run([NODE, str(script)],
                       capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT))
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["rate"] == "63 tok/s", out
    assert out["oldStyle"] == "4,883 tok/s" and out["oldStyle"] != out["rate"], out


# Drives the real splitRow/wcut sliced out of tui.tsx (same helper-slice
# technique as RATE_CHECK above: type Rec … HarnessTui, no imports, no JSX;
# node strips the types natively), proving the stat side survives a long
# model name that used to be cut before the split.
SPLITROW_CHECK = r"""
const check = (label, got, want) => {
  const g = JSON.stringify(got)
  const w = JSON.stringify(want)
  if (g !== w) throw new Error(`${label}: got ${g}, want ${w}`)
}
// 43ch row: pre-split wcut(l, 40) mangled this into a `500…` stat
const NAME = "muse-spark-1.3-contributor-free"
const [k, v] = splitRow(`${NAME} · 500 steps`)
check("stat intact", v, "500 steps")
const bare = k.replace(/…$/, "")
if (!bare.length || !NAME.startsWith(bare)) throw new Error(`left not a name prefix: ${JSON.stringify(k)}`)
// short rows pass through untouched, on both separators
check("short dot", splitRow("kilo · 3 steps"), ["kilo", "3 steps"])
check("short colon", splitRow("prov: 3 used"), ["prov:", "3 used"])
// no separator: current behavior (one left-aligned line, cut at 40)
check("single short", splitRow("hello"), ["hello", ""])
console.log(JSON.stringify({ k, v }))
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_tui_splitrow_never_clips_the_stat(tmp_path):
    """splitRow() splits the RAW line first, then budgets truncation.

    wcut(l, 40) ran BEFORE the split, so any `name · N steps` row over 40
    cols (`muse-spark-1.3-contributor-free · 500 steps` = 43ch) was cut
    before justification and the stat rendered `500…` no matter what the
    flex cells did. Now the right side is never cut while the left name
    yields with `max(10, 40 - v.length - 3)`.
    """
    tui = _tui_text()
    assert "function splitRow(l: string): [string, string] {" in tui
    assert "const cut40 = wcut(l, 40)" not in tui, "no pre-truncation before the split"
    assert "Math.max(10, 40 - v.length - 3)" in tui
    from harness.cli import _plugin_files
    src = Path(_plugin_files()[1]).read_text()
    start = src.index("type Rec = Record<string, any>")
    end = src.index("const HarnessTui = {")
    assert 0 <= start < end, "helper slice markers missing from tui.tsx"
    script = tmp_path / "splitrow.ts"
    script.write_text(src[start:end] + SPLITROW_CHECK)
    r = subprocess.run([NODE, str(script)],
                       capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT))
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["v"] == "500 steps", out
    bare = out["k"].rstrip("…")
    assert bare and "muse-spark-1.3-contributor-free".startswith(bare), out


def test_tui_worker_names_are_width_capped():
    from harness.cli import _plugin_files
    text = Path(_plugin_files()[1]).read_text()
    assert "wcut(r?.name, 26)" in text
    assert "padEnd(26)" in text


def test_tui_window_bar_is_the_last_message_not_the_session_total():
    """The Window row summed the session's lifetime tokens against the context
    window, so the bar pinned at 100% early in a real session: the aggregate
    only grows, but a window is filled by what is currently in it. opencode's
    own header computes the gauge from the LAST assistant message
    (`usage.Output > 0`; a compaction summary counts its output only).
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()
    # the last-message walk, exactly as opencode's header does it
    assert "Number(t.output ?? 0) <= 0" in tui
    assert "ctxUsed = m?.summary ? Number(t.output ?? 0) : totalTokens(t)" in tui
    assert "data.contextUsed = ctxUsed" in tui
    # the bar and its detail read the last message; the Tokens row keeps the total
    assert "return Number(data.contextUsed ?? 0) || 0" in tui
    assert "Math.round((used() / data.contextLimit) * 100)" in tui
    assert "`${numfmt(used())} / ${numfmt(data.contextLimit)} in context`" in tui
    # the value tints itself once the window is actually filling up
    assert "pct() >= 80 ? th.warn" in tui
    assert "return totalTokens(data.tokens)" in tui
    assert "Math.round((total() / data.contextLimit) * 100)" not in tui, (
        "the percentage must not divide the session total by the window"
    )


def test_tui_window_model_and_agent_are_two_lines():
    """The Window model/agent detail clipped both halves on narrow panels
    (`muse-spark-1.3-contribu…agent…`): the full model id gets its own line
    and `agent <name>` the next, both separator-free so Row() renders each
    full-width instead of justifying them into one clipped line.
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()
    assert '`${data.model || "model —"}`' in tui
    assert '`agent ${data.agent || "—"}`' in tui
    assert "shortModel(data.model)" not in tui
    assert "`${numfmt(used())} / ${numfmt(data.contextLimit)} in context`" in tui
    assert "`brief: ${data.lastCompaction} retained`" in tui


def test_tui_panel_shows_only_thoughtful_accurate_rows():
    """The panel's job is the information you want at a glance; the render
    carried noise and numbers that disagreed with their own lists:

    * "Agents 11 available" listed 5 rows — opencode's internal compaction and
      title agents were advertised as spawnable work roles (now filtered at
      load, active agent marked first);
    * empty Todo/Workers/Memory rows ("Workers none", "0 facts") narrated
      their own emptiness — they hide instead;
    * the facts count never reached the view state (and the raw query was
      LIMIT-capped), so header and Memory printed 0 with facts on disk — it
      now comes from `count(*)`;
    * the Todo value repeated the row count — it is progress now (`1/4 done`);
    * the footer chip led with the lifetime total, a number that only ever
      grows — window pressure comes first.
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()

    # internal plumbing agents are never advertised as available work roles
    assert 'INTERNAL_AGENTS = new Set(["compaction", "title"' in tui
    assert "!INTERNAL_AGENTS.has(a.toLowerCase())" in tui
    # the active agent leads the list and is marked; only the agents this
    # session actually ran are listed (the roster count stays in the value)
    assert "sort((a, b) => Number(b === cur) - Number(a === cur))" in tui
    assert '${a === cur ? "●" : "◆"} ${a}' in tui
    assert "[...data.agentsUsed]" in tui
    assert "[...data.agents]" not in tui, "the full roster is not the session's usage"

    # empty sections disappear instead of narrating their emptiness
    for needle in ("return !(view.todos ?? 0)", "return !view.workers", "return !(view.facts ?? 0)"):
        assert needle in tui, needle

    # a REAL facts count reaches the view state, and todo progress with it.
    # The count query also classifies turn notes in the SAME scan (`AS notes`),
    # so the Memory value can say "11 facts · 70 notes" and explain why four
    # lines print out of eighty-one rows.
    assert "SELECT count(*) AS n, " in tui
    assert "AS notes " in tui
    assert "d.facts = data.factsCount" in tui
    assert "d.notes = data.notesCount" in tui
    assert "out.todosDone = rows.filter" in tui
    assert "d.todosDone = data.todosDone" in tui

    # chip leads with context pressure; the lifetime total is demoted
    assert "`${p}% ctx · `" in tui
    # panel header shows the FULL session id and nothing else:
    # `harness · <full-ses-id>` (the <text> truncates at the
    # panel edge, so no mid-string mangling is needed)
    assert "d.sessionID = sessionID" in tui
    assert "sessionID.slice(0, 12)" not in tui
    header = tui[tui.index('append: "sidebar.content"'):tui.index('id="window"')]
    assert 'view.sessionID || ""' in header
    assert "view.note ? cut(view.note, 40) : view.sessionID" in header
    assert "skills" not in header, "the panel header carries no skills element"
    assert "facts" not in header, "the panel header carries no facts element"
    # the footer chip still drops zero counts instead of printing "0 facts"
    chip = tui[tui.index("const headline = () => {"):]
    assert '(view.facts ?? 0) > 0 ? `${view.facts} facts` : ""' in chip


def test_tui_usage_counts_subagent_sessions():
    """`session.get(sid)` returns ONE Session.Info — the `subagent` tool's children
    run as separate opencode sessions with their own `tokens`/`cost` rows, so
    the Tokens row, the Models steps and the footer chip all under-reported
    everything the workers spent ("the token stats do not account for the
    sub-agents").

    The panel now discovers the family the same way opencode's own
    `session.cost` does (`session.sync(sid, {children:true})` +
    `session.family(sid)`) and merges the rows field by field. The Window
    number deliberately stays this-session-only: a context window belongs to
    one session, never to the whole family.
    """
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()

    # discovery: children arrive with the session row, from the local API
    assert "sync?.(sessionID, { children: true })" in tui
    assert "function familyIds(data_: Rec, sid: string): string[]" in tui
    assert "data_?.session?.family?.(sid)" in tui
    # a new/finished subagent is picked up within ~0.5s, not a full 8s poll —
    # one bounded nudge, guarded so it cannot become a load storm
    assert "const famCount = familyIds(data_, sessionID).length" in tui
    assert "famSeen = famCount" in tui and "famTimer = setTimeout" in tui

    # the merge: every family member's tokens summed field by field, and the
    # old single-row read (the bug) is gone
    assert "data.tokens = merged" in tui
    assert "data.tokens = session?.tokens" not in tui
    for field in ("merged.input +=", "merged.output +=", "merged.reasoning +=",
                  "merged.cache.read +=", "merged.cache.write +="):
        assert field in tui, field
    assert "data.subCount = subCount" in tui and "data.subTokens = subTokens" in tui
    # cost: opencode's family-summing accessor, with a hand-rolled fallback for
    # when that accessor drifts away
    assert "data_?.session?.cost?.(sessionID)" in tui
    assert "Number(session?.cost ?? 0) + subCost" in tui

    # Models steps count the whole family; the Window walk does NOT (one
    # session = one context window)
    assert "const mine = sessionID ? asArray(data_?.session?.message?.list?.(sessionID))" in tui
    assert "const msgs = [...mine]" in tui
    assert "for (const m of mine) {" in tui
    assert "for (const id of familyIds(data_, sessionID).slice(1))" in tui
    # the Tokens detail says what the workers contributed, so the total is
    # traceable instead of mysteriously bigger than the visible messages
    assert "+ ${subN} subagent" in tui


# Runs the pure helpers sliced out of tui.tsx (asArray … stateDb, everything
# before the plugin object — no imports, no JSX) to prove the FAMILY SCOPE:
# this session plus its own children, never siblings, never nothing.
FAMILY_IDS = r"""
const file = process.argv[2]
const src = await Bun.file(file).text()
// start at the module constant the helpers close over: slicing from asArray
// left FAM_CAP undefined and the executable check died on the extraction, not
// on the code
const start = src.indexOf("const FAM_CAP = 24")
const end = src.indexOf("const HarnessTui = {")
if (start < 0 || end <= start) throw new Error("helper slice markers missing from tui.tsx")
// the helpers are TypeScript: runtime eval parses JS, so transpile the slice
// first — same loader the TUI itself uses to compile tui.tsx
const js = new Bun.Transpiler({ loader: "ts" }).transformSync(src.slice(start, end))
const fns: any = eval(js + "\n; ({ asArray, familyIds })")

const check = (label: string, got: unknown, want: string[]) => {
  const g = JSON.stringify(got)
  const w = JSON.stringify(want)
  if (g !== w) throw new Error(`${label}: got ${g}, want ${w}`)
}
const info = (id: string, parentID: string | null) => ({ id, parentID })
const data = {
  session: {
    // the store answers for the TREE ROOT, whatever id you ask with
    family: (_sid: string) => ["root", "c1", "c2"],
    get: (id: string) =>
      id === "root" ? info("root", null) : info(id, "root"),
  },
}
check("root sees its subagents", fns.familyIds(data, "root"), ["root", "c1", "c2"])
// a subagent session opened in the TUI must NOT inherit its siblings' usage
check("child never inherits siblings", fns.familyIds(data, "c1"), ["c1"])
// discovery not run yet: the session itself still counts (never "0 tokens")
check("pre-discovery", fns.familyIds({ session: { family: () => [] } }, "root"), ["root"])
// API drift: no family accessor at all -> solo session, no throw
check("drift", fns.familyIds({}, "root"), ["root"])
check("no session id", fns.familyIds(data, ""), [])
console.log("familyIds OK")
"""


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_family_ids_scope_is_the_session_and_its_children(tmp_path):
    """Executable check for the one piece of new logic in the usage fix: which
    sessions a token total is allowed to span (see FAMILY_IDS)."""
    from harness.cli import _plugin_files
    script = tmp_path / "family_ids.ts"
    script.write_text(FAMILY_IDS)
    r = subprocess.run([BUN, "run", str(script), _plugin_files()[1]],
                       capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT))
    assert r.returncode == 0, r.stderr[-2000:]
    assert "familyIds OK" in r.stdout


# Drives the real plugin (setup -> registered todowrite) against a FAKE opencode
# data dir, so the write-through is proven against opencode's actual `todo`
# schema rather than pinned as a string: both stores get the list, priority
# travels, an empty replace clears the foreign rows, and a missing foreign DB
# is never created on disk.
MIRROR = r"""
const file = process.argv[2]
const dir = process.argv[3]
import { mkdirSync, existsSync } from "node:fs"
import { join } from "node:path"
import { Database } from "bun:sqlite"

const plug: any = (await import(file)).default

const fail = (m: string): never => { throw new Error(m) }

// a fake opencode data dir holding opencode's OWN todo schema
const xdg = join(dir, "xdg")
mkdirSync(join(xdg, "opencode"), { recursive: true })
process.env.XDG_DATA_HOME = xdg
const foreign = join(xdg, "opencode", "opencode.db")
{
  const db = new Database(foreign)
  db.run("CREATE TABLE todo (session_id text NOT NULL, content text NOT NULL, " +
    "status text NOT NULL, priority text NOT NULL, position integer NOT NULL, " +
    "time_created integer NOT NULL, time_updated integer NOT NULL, " +
    "CONSTRAINT todo_pk PRIMARY KEY(session_id, position))")
  db.close()
}

// recording ctx, same shape the FEATURES smoke uses
const skills: any[] = []
const tools: any[] = []
const ctx: any = {
  location: { directory: dir },
  options: {},
  skill: {
    list: async () => skills,
    transform: async (cb: any) => { await cb({ list: () => skills, add: (s: any) => skills.push(s) }) },
  },
  tool: {
    transform: async (cb: any) => { await cb({ add: (t: any) => tools.push(t) }) },
    hook: async () => {},
  },
  session: { hook: async () => {} },
}
await plug.setup(ctx)
const T: any = Object.fromEntries(tools.map((t: any) => [t.name, t]))
if (!T.todowrite) fail("todowrite was not registered")

const sid = "ses_mirror_check"
const localRows = () => {
  const db = new Database(join(dir, ".opencode", "harness", "sessions.db"), { readonly: true })
  try { return db.query("SELECT text, status FROM todos WHERE session = ? ORDER BY id").all(sid) as any[] }
  finally { db.close() }
}
const foreignRows = () => {
  const db = new Database(foreign, { readonly: true })
  try {
    return db.query("SELECT content, status, priority, position FROM todo WHERE session_id = ? ORDER BY position").all(sid) as any[]
  } finally { db.close() }
}

// 1. one call lands in BOTH stores, priority and order intact
await T.todowrite.execute({ todos: [
  { content: "wire the mirror", status: "in_progress", priority: "high" },
  { content: "write the docs", status: "pending" },
  { content: "ship it", status: "pending", priority: "low" },
] }, { sessionID: sid })
const local = localRows()
if (local.length !== 3) fail(`harness space has ${local.length}, want 3`)
const foreign1 = foreignRows()
if (foreign1.length !== 3) fail(`opencode todo table has ${foreign1.length}, want 3`)
if (foreign1[0].content !== "wire the mirror" || foreign1[0].priority !== "high") fail("row 0 wrong: " + JSON.stringify(foreign1[0]))
if (foreign1[1].priority !== "medium") fail("missing priority must default to medium, got " + foreign1[1].priority)
if (foreign1[2].priority !== "low" || foreign1[2].position !== 2) fail("row 2 wrong: " + JSON.stringify(foreign1[2]))
if (foreign1[0].status !== "in_progress") fail("status did not travel")

// 2. replace with an empty list clears BOTH stores (opencode's too)
await T.todowrite.execute({ todos: [] }, { sessionID: sid })
if (localRows().length !== 0) fail("harness space not cleared")
if (foreignRows().length !== 0) fail("opencode todo rows left behind by an empty replace")

// 3. a missing foreign DB is never created (nothing invented on disk)
const empty = join(dir, "no-opencode-here")
process.env.XDG_DATA_HOME = empty
await T.todowrite.execute({ todos: [{ content: "x", status: "pending" }] }, { sessionID: sid })
if (existsSync(empty)) fail("mirror must not create opencode's data dir")

console.log("mirror OK")
"""


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_todowrite_mirror_runs_against_opencodes_own_schema(tmp_path):
    """Executable proof for the write-through: drive the registered tool and
    check BOTH stores, including the priority column only opencode has."""
    from harness.cli import _plugin_files
    script = tmp_path / "mirror.ts"
    script.write_text(MIRROR)
    # HOME pointed at tmp: setup must not reach the developer's real fact DB
    env = {**os.environ, "HOME": str(tmp_path)}
    proj = tmp_path / "proj"
    (proj / ".opencode").mkdir(parents=True)
    (proj / ".opencode" / "harness.jsonc").write_text("{}\n")
    r = subprocess.run([BUN, "run", str(script), _plugin_files()[0], str(proj)],
                       capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT), env=env)
    assert r.returncode == 0, r.stderr[-2000:]
    assert "mirror OK" in r.stdout


def test_todowrite_mirrors_into_opencodes_own_todo_store():
    """opencode's `todo` table (session_id, content, status, priority, position,
    time_*) is opencode's OWN todo storage — its pre-2.0.14 `todowrite` wrote
    it and anything reading opencode's database still expects it. The harness
    tool keeps its project space as the source of truth (the sidebar and the
    Python core read it) but writes THROUGH to opencode's store, so the plan
    lives in opencode's own data instead of only a private copy.

    The mirror must stay best-effort: never CREATE a foreign app's database,
    never fail the tool call because another process holds it busy.
    """
    from harness.cli import _plugin_files
    srv = Path(_plugin_files()[0]).read_text()

    assert "async function mirrorOpencodeTodos" in srv
    assert "INSERT INTO todo(session_id, content, status, priority, position" in srv
    assert "DELETE FROM todo WHERE session_id = ?" in srv
    # resolves the DB the way opencode itself does (env override, then XDG data)
    assert "process.env.OPENCODE_DB" in srv
    assert "opencode/opencode.db" in srv
    # never invents opencode's database on disk
    assert "if (!(await Bun.file(dbPath).exists())) return" in srv
    # the local write is the contract; the mirror runs after it, best-effort
    assert "await mirrorOpencodeTodos(sessionID, rows)" in srv
    assert "todo mirror skipped" in srv
    # the native schema's optional priority is accepted, not rejected
    assert 'enum: ["high", "medium", "low"]' in srv


def test_tui_footer_chip_yields_so_opencode_keeps_showing_its_version():
    """opencode's home footer renders the `home.footer.status` slot BETWEEN its
    context items and its own version text (`flexShrink 0`, pinned right). The
    chip was a non-shrinking box: past a certain headline width its intrinsic
    size pushed opencode's version off the right edge — the app stopped showing
    its own actual version while harness's chip stayed. The chip must be the
    thing that truncates; harness never renders a version of its own."""
    from harness.cli import _plugin_files
    tui = Path(_plugin_files()[1]).read_text()
    assert "<box flexGrow={1} flexShrink={1} minWidth={0} onMouseDown={toggleSidebar}>" in tui
    assert "the version stays" in tui, "the comment states why the chip shrinks"


def test_plugin_skill_roots_project_overlay():
    """Project-local skills shadow bundled ones without forking the package.

    skillRoots(projectDir) inserts `<project>/.opencode/harness/skills` after
    the HARNESS_SKILLS_DIR env override and before package data, so a project
    overrides one skill by dropping a same-named SKILL.md in the overlay; the
    HOST's `<project>/.opencode/skills` (where `harness skills add` installs
    and opencode discovers packs by itself) joins the same project tier right
    after it, and the host's global skills dir joins the global tier. Every
    seedSkills call site passes the project directory (setup seeding + both
    skills_list/skill_view fallbacks); first-root-wins dedupe is what makes
    the earlier overlay entry stick.
    """
    srv = _srv_text()
    assert "async function skillRoots(projectDir?: string)" in srv
    assert "async function seedSkills(projectDir?: string)" in srv
    assert "skillRoots(projectDir)" in srv, "seeds must resolve through the project-aware roots"
    roots = srv[srv.index("async function skillRoots"):srv.index("async function seedSkills")]
    order = [
        roots.index("process.env.HARNESS_SKILLS_DIR"),
        roots.index("${projectDir}/.opencode/harness/skills"),
        roots.index("${projectDir}/.opencode/skills"),
        roots.index("harness.__file__"),
        roots.index("${cfg}/opencode/skills"),
        roots.index("${home}/.harness/skills"),
    ]
    assert order == sorted(order), f"roots must order env → project → package data → global: {order}"
    # the nudge joins the two tool fallbacks and the seeding call, so four
    # call sites now resolve through the project-aware roots.
    assert srv.count("seedSkills(directory)") == 4, "setup + skills_list + skill_view + nudgeSkills fallback"
    assert "seedSkills()" not in srv, "no call site may seed without the project directory"
    seeds = srv[srv.index("async function seedSkills"):srv.index("async function readSkill")]
    assert "const seen = new Set<string>()" in seeds
    assert "if (seen.has(name)) continue" in seeds, "first root wins: the overlay shadows package data"


def _skill_src():
    """Seed-skill root under test.

    HARNESS_SKILLS_SRC overrides the dir so this pin can run unmodified
    against a pristine copy (e.g. `git archive HEAD harness/data/skills`
    staged in .opencode/temp/) for failing-first proof; the product
    tree is never touched. Mirrors _srv_text()/test_tui.py's _tui_text().
    """
    import os
    override = os.environ.get("HARNESS_SKILLS_SRC")
    if override:
        return Path(override)
    return REPO_ROOT / "harness" / "data" / "skills"


def _frontmatter(path):
    """The seed skill's frontmatter as a dict, or {} when there is no block."""
    text = Path(path).read_text()
    if not text.startswith("---\n"):
        return {}
    fm = {}
    for line in text.split("---", 2)[1].splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            fm[k.strip()] = v.strip()
    return fm


def test_plugin_apk_reverse_skill_seed():
    """security/apk-reverse ships as a seed: valid frontmatter naming it,
    picked up by the `**/SKILL.md` seed glob alongside the other 18."""
    src = _skill_src()
    md = src / "security" / "apk-reverse" / "SKILL.md"
    assert md.is_file(), "seed skill missing from package data"
    text = md.read_text()
    assert text.startswith("---\n"), "frontmatter block must lead the file"
    fm = _frontmatter(md)
    assert fm.get("name") == "apk-reverse", fm
    assert fm.get("description"), "seeds need the one-line description skills_list shows"
    found = sorted(src.rglob("SKILL.md"))
    assert len(found) == 19, [p.parent.name for p in found]
    assert md in found


def test_plugin_ui_craft_skills_ship_with_flat_frontmatter_and_references():
    """build/ui-ux-craft and build/frontend-craft-floor are the two UI seeds.

    Three ways they could ship broken while still passing a count check: a
    folded `description: >-` (a line-based frontmatter parser reads the literal
    ">-", so the L0 index shows a one-character description), a description long
    enough to be cut by the 120-char cap in scan() and lose its trigger words,
    and a SKILL.md that documents a references/ file it does not ship. All three
    are pinned here.
    """
    src = _skill_src()
    for name, ref in (("ui-ux-craft", "references/quick-reference.md"),
                      ("frontend-craft-floor", "references/craft-floor.md")):
        md = src / "build" / name / "SKILL.md"
        assert md.is_file(), f"build/{name} missing from package data"
        assert md.parent.name == name, "seed sits at build/<name>/SKILL.md"
        raw = next(l for l in md.read_text().splitlines() if l.startswith("description:"))
        assert ">" not in raw and "|" not in raw, f"{name}: not one flat line: {raw}"
        fm = _frontmatter(md)
        assert fm.get("name") == name, f"{name}: frontmatter name must match the seed dir ({fm})"
        desc = fm.get("description", "")
        assert 0 < len(desc) <= 120, f"{name}: {len(desc)} chars, the L0 cap is 120"
        assert ">" not in desc, f"{name}: description reads as a block header, not text"
        assert fm.get("license"), f"{name}: adaptation needs its license recorded"
        assert fm.get("source", "").startswith("https://"), f"{name}: adaptation needs its source"
        # the reference has to exist, and the skill has to name it
        r = md.parent / ref
        assert r.is_file(), f"{name} documents {ref} but does not ship it"
        assert len(r.read_text()) > 500, f"{name}: {ref} is a stub"
        assert ref in md.read_text(), f"{name} ships {ref} but never points at it"


def test_plugin_ui_craft_skills_are_routed_in_the_l0_indexes():
    """The L0 index is the only place a model learns a skill exists, so a seed
    nobody routes to is dead weight. Each UI skill is routed in exactly one place
    per index — one line, naming it with its build/ path and restating the bare
    name in the tie-break, so a second copy could only ever drift — and both
    indexes spell out the tie-break: a changed UI surface is the craft floor,
    "does this look right" is ui-ux-craft, and the floor pulls it.
    """
    src = _skill_src()
    for rel in ("meta/using-agent-skills/SKILL.md", "meta/find-skills/SKILL.md"):
        assert (src / rel).is_file(), f"{rel} missing from package data"
        text = (src / rel).read_text()
        lines = text.splitlines()
        for name in ("frontend-craft-floor", "ui-ux-craft"):
            hits = [i for i, l in enumerate(lines) if name in l]
            assert len(hits) == 1, f"{name} routed on {len(hits)} lines in {rel}, expected once"
            rule = lines[hits[0]]
            assert f"build/{name}" in rule, f"{rel}: the rule must name the seed's path"
            assert f"`{name}`" in rule, f"{rel}: the rule must name the skill id"
        assert "does this look right" in text, f"{rel}: no discriminating question"
        assert "pull" in text, f"{rel}: no precedence rule between the two skills"


def test_plugin_find_skills_ships_as_a_seed():
    """meta/find-skills must be reachable the same way as every other seed.

    seedSkills globs `**/SKILL.md` two levels under each root, so a seed is only
    "shipped" if it sits at <category>/<name>/SKILL.md AND declares a frontmatter
    name matching its directory (seedKeys falls back to the dir name, and a
    mismatch makes skills_list show one id while a model asks for another).
    """
    src = _skill_src()
    md = src / "meta" / "find-skills" / "SKILL.md"
    assert md.is_file(), "find-skills missing from package data"
    assert md.read_text().startswith("---\n"), "frontmatter block must lead the file"
    fm = _frontmatter(md)
    assert fm.get("name") == "find-skills", fm
    assert fm.get("name") == md.parent.name, "frontmatter name must match the seed dir"
    assert fm.get("description"), "seeds need the one-line description skills_list shows"
    # and it is in the glob seedSkills actually scans, next to the other 18
    assert md in sorted(src.rglob("SKILL.md"))


def _srv_path():
    """Absolute path of the server entrypoint under test (HARNESS_SRV_PATH aware).

    The bun stubs below import the plugin by PATH, so failing-first proof against
    a pristine copy (`git show HEAD:` staged in .opencode/temp/) has to go
    through the same override _srv_text() reads. The product tree is never touched.
    """
    override = os.environ.get("HARNESS_SRV_PATH")
    if override:
        return override
    from harness.cli import _plugin_files
    return _plugin_files()[0]


def test_plugin_brief_budget_is_measured_whole_items():
    """The brief is budgeted in CHARS of rendered text, and pays for pressure
    with WHOLE items dropped in a fixed order — never a cut line.

    Past BRIEF_HARD_CAP the host hook's stdout is turned into a stub, so the
    whole point of the brief is that it survives the compaction. A fact cut
    mid-sentence reads as a claim the model cannot check, so the give-up order
    is: the oldest facts, then the open-todos block down to a bare `open todos:
    N` count (the plan's SIZE survives; its prose is re-readable from the todo
    tool), and never anything mid-line.
    """
    srv = _srv_text()
    assert "const BRIEF_TARGET_CHARS = 4000" in srv
    assert "const BRIEF_HARD_CAP = 10000" in srv
    assert "const FACT_CANDIDATES = 50" in srv
    assert 'const TODO_BLOCK_MARK = "Open todos (harness todo space):"' in srv
    body = srv[srv.index("function fitBrief"):srv.index("async function compactionBrief")]
    # 1. facts: walk forward, stop at the first item that does not fit (a suffix
    #    drop, never a swap) — the ranked head keeps the needles
    assert "for (const f of factItems) {" in body and "items.push(f)" in body
    facts_cut = body.index("if (measured([...items, f]) > BRIEF_TARGET_CHARS) break")
    # 2. the todo block rides whole, else degrades to a whole count line
    block_whole = body.index("if (measured([...items, block]) <= BRIEF_TARGET_CHARS) items.push(block)")
    block_count = body.index("else items.push(`open todos: ${todos.length}`)")
    # 3. never mid-line, and the cap is a backstop that pops WHOLE items
    assert "slice(" not in body and "substring(" not in body, "no item may be cut"
    cap = body.index("while (items.length > 1 && measured(items) > BRIEF_HARD_CAP) items.pop()")
    assert facts_cut < block_whole < block_count < cap, "give up facts, then todos, never a line"
    # ONE selection, shared: the brief and memory_recall can never disagree
    assert srv.count("fitBrief(") == 2, "definition + the one call site"
    assert srv.count("rankFacts(rows") == 3, "definition + memory_recall + the brief"
    assert srv.count("factLine(r)") == 2, "one rendered line, used by both surfaces"
    # a wide pool to rank FROM: search has a query to choose with, the brief does
    assert 'const take = mode === "search" ? FACT_CANDIDATES : limit' in srv
    assert ".all(FACT_CANDIDATES)" in srv, "the brief pulls the same wide pool"
    assert 'if (mode === "search" && !patterns.length) return []' in srv, (
        "a query with no searchable term still recalls nothing"
    )


RANKING = r"""
const file = process.argv[2]
const root = process.argv[3]
import { mkdirSync, mkdtempSync } from "node:fs"
import { join } from "node:path"
import { Database } from "bun:sqlite"

const plug: any = (await import(file)).default
const fail = (m: string): never => { throw new Error("ranking stub: " + m) }

function makeCtx(dir: string) {
  const skills: any[] = []
  const tools: any[] = []
  const hooks: any = {}
  const ctx: any = {
    location: { directory: dir },
    options: {},
    skill: {
      list: async () => skills,
      transform: async (cb: any) => { await cb({ list: () => skills, add: (s: any) => skills.push(s) }) },
    },
    tool: {
      transform: async (cb: any) => { await cb({ add: (t: any) => tools.push(t) }) },
      hook: async (n: string, fn: any) => { hooks[`tool:${n}`] = fn },
    },
    session: { hook: async (n: string, fn: any) => { hooks[`session:${n}`] = fn } },
  }
  return { ctx, skills, tools, hooks }
}

function seed(dir: string, facts: string[], todos: string[]) {
  mkdirSync(join(dir, ".opencode", "harness"), { recursive: true })
  const db = new Database(join(dir, ".opencode", "harness", "sessions.db"))
  db.run("CREATE TABLE facts(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, source TEXT, ts INTEGER)")
  facts.forEach((t, i) => db.run("INSERT INTO facts(text,source,ts) VALUES(?,'turn',?)", t, i + 1))
  db.run("CREATE TABLE todos(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, text TEXT, status TEXT, ts INTEGER)")
  todos.forEach((t, i) => db.run("INSERT INTO todos(session,text,status,ts) VALUES('ses_probe',?,'pending',?)", t, i + 1))
  db.close()
}

const recall = async (s: any, query: string) => {
  const tool: any = s.tools.find((t: any) => t.name === "memory_recall")
  if (!tool) fail("memory_recall was not registered")
  return String((await tool.execute({ query }, { sessionID: "ses_probe" }))?.content ?? "")
}
const brief = async (s: any) => {
  const comp = s.hooks["session:compaction"]
  if (!comp) fail("session:compaction was not registered")
  const ev: any = { sessionID: "ses_probe", system: [] }
  await comp(ev)
  return String(ev.system[0]?.text ?? "")
}
const lines = (t: string) => t.split("\n")
// the rendered line, mirrored here so the probe can name whole items
const rendered = (t: string) => `- [turn] ${t.slice(0, 200)}`
// 226 chars: over the 200-char slice, so a mid-line cut would be visible
const longFact = (n: number) => `fact${n} ` + "body ".repeat(44)
const longTodo = (n: number) => `todo step ${n} ` + "detail ".repeat(24)

const out: any = {}

// ---- ONE fact selection, two surfaces ---------------------------------------
// id1 is a decision-grade needle and the OLDEST row; id2 is the newest row and
// pure progress chatter. A needle has to outrank it on BOTH surfaces.
const NEEDLE = "root cause of the sidebar repaint hang: the store sync timed out"
const CHATTER = "the sidebar footer shows the session title"
const RELEVANT = "the payload budget is enforced by the writer"   // 2 query terms, older
const VAGUE = "a per-session cap on stored lines"                  // 1 query term, newer
const dirA = mkdtempSync(join(root, "rank-a-"))
seed(dirA, [NEEDLE, CHATTER, RELEVANT, VAGUE], [])
const A = makeCtx(dirA)
await plug.setup(A.ctx)
out.recallNeedle = lines(await recall(A, "sidebar repaint timeout"))[0] ?? ""
out.briefNeedle = lines(await brief(A))[1] ?? ""
out.recallRelevance = lines(await recall(A, "payload writer cap"))[0] ?? ""
out.recallBlank = await recall(A, "??")

// ---- the brief pays for pressure with WHOLE items ----------------------------
const twenty = Array.from({ length: 20 }, (_, i) => longFact(i + 1))
const dirB = mkdtempSync(join(root, "rank-b-"))
seed(dirB, twenty, Array.from({ length: 25 }, (_, i) => longTodo(i + 1)))
const B = makeCtx(dirB)
await plug.setup(B.ctx)
const briefB = await brief(B)
out.rankedB = twenty.map(rendered).reverse()   // newest first, no needle among them
out.briefBHead = lines(briefB)[0] ?? ""
out.briefBFacts = lines(briefB).slice(1, -1)
out.briefBTail = lines(briefB)[lines(briefB).length - 1] ?? ""
out.briefBLen = briefB.length

// ---- and the todo block still rides WHOLE when the facts leave room ----------
const dirC = mkdtempSync(join(root, "rank-c-"))
seed(dirC, Array.from({ length: 8 }, (_, i) => longFact(i + 1)),
  ["wire the mirror", "write the docs", "ship it"])
const C = makeCtx(dirC)
await plug.setup(C.ctx)
out.briefC = await brief(C)

console.log(JSON.stringify(out))
"""


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_plugin_fact_ranking_is_needle_first_and_relevance_first(tmp_path):
    """The brief and memory_recall must never disagree about which facts matter.

    Both render off ONE ranking (rankFacts) over a wide candidate pool:
      needles first — a decision/root cause/blocker/security fact outranks a
        generic "verified the suite" note of ANY age;
      relevance first (search only) — distinct query terms present in the row,
        recency merely the tiebreak, so an older 2-term fact beats a newer
        1-term one and an unranked query still reads newest-first.
    And the brief is budgeted in measured chars, giving up WHOLE items: the
    newest facts, then the todos degrade to a bare `open todos: N` count.
    """
    script = tmp_path / "ranking.ts"
    script.write_text(RANKING)
    (tmp_path / "probe").mkdir()
    # HOME points at tmp: neither the developer's real fact DB nor ~/.harness
    # config can reach in and change what the plugin recalls.
    env = {**os.environ, "HOME": str(tmp_path)}
    r = subprocess.run([BUN, "run", str(script), _srv_path(), str(tmp_path / "probe")],
                       capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT), env=env)
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])

    NEEDLE = "- [turn] root cause of the sidebar repaint hang: the store sync timed out"
    RELEVANT = "- [turn] the payload budget is enforced by the writer"
    VAGUE = "- [turn] a per-session cap on stored lines"

    # a needle outranks the newer generic row on BOTH surfaces
    assert out["recallNeedle"] == NEEDLE, out["recallNeedle"]
    assert out["briefNeedle"] == NEEDLE, out["briefNeedle"]
    # relevance beats recency: the older 2-term row, not the newer 1-term one
    assert out["recallRelevance"] == RELEVANT, out["recallRelevance"]
    assert VAGUE not in out["recallRelevance"], "recency is only the tiebreak"
    # a query with no searchable term still recalls nothing
    assert "session title" not in out["recallBlank"], out["recallBlank"]
    assert "payload" not in out["recallBlank"], out["recallBlank"]

    # budget: the whole tail is dropped, the brief fits, and the todos degrade
    # to a count line — the plan's SIZE survives, its prose does not
    assert "Harness memory brief" in out["briefBHead"], out["briefBHead"]
    assert len(out["rankedB"]) == 20, out["rankedB"]
    assert 0 < len(out["briefBFacts"]) < 20, f"no pressure, nothing was given up: {len(out['briefBFacts'])}"
    assert out["briefBLen"] <= 4000, out["briefBLen"]
    assert out["briefBFacts"] == out["rankedB"][:len(out["briefBFacts"])], (
        "give-ups come off the tail as whole lines, never a swap or a cut"
    )
    assert out["briefBFacts"][0] == out["rankedB"][0], "the newest fact survives"
    assert out["briefBTail"] == "open todos: 25", out["briefBTail"]
    assert "Open todos (harness todo space):" not in out["briefBTail"]

    # ... and the todos still ride whole when the facts leave room for them
    assert "Open todos (harness todo space):" in out["briefC"]
    for todo in ("wire the mirror", "write the docs", "ship it"):
        assert todo in out["briefC"], todo


EPOCH = r"""
const file = process.argv[2]
const root = process.argv[3]
import { mkdtempSync } from "node:fs"
import { join } from "node:path"
import { Database } from "bun:sqlite"

const plug: any = (await import(file)).default
const fail = (m: string): never => { throw new Error("epoch stub: " + m) }

const dir = mkdtempSync(join(root, "epoch-"))
const skills: any[] = []
const hooks: any = {}
const ctx: any = {
  location: { directory: dir },
  options: {},
  skill: {
    list: async () => skills,
    transform: async (cb: any) => { await cb({ list: () => skills, add: (s: any) => skills.push(s) }) },
  },
  tool: {
    transform: async (cb: any) => { await cb({ add: () => {} }) },
    hook: async (n: string, fn: any) => { hooks[`tool:${n}`] = fn },
  },
  session: { hook: async (n: string, fn: any) => { hooks[`session:${n}`] = fn } },
}
await plug.setup(ctx)
const fire = hooks["session:context"]
if (typeof fire !== "function") fail("session:context hook was not registered")

const dbPath = join(dir, ".opencode", "harness", "sessions.db")
const rows = () => {
  const db = new Database(dbPath, { readonly: true })
  try { return db.query("SELECT role, content FROM messages ORDER BY id").all() as any[] }
  finally { db.close() }
}
const mark = () => {
  const db = new Database(dbPath, { readonly: true })
  try { return (db.query("SELECT seen, last_hash FROM context_mark").get() ?? null) as any }
  finally { db.close() }
}
// the SAME FNV-1a/32 the epoch half of the dedupe key must use
const fnv = (t: string) => {
  let h = 0x811c9dc5
  for (let i = 0; i < t.length; i++) { h ^= t.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0 }
  return h.toString(16)
}
const msg = (role: string, content: string) => ({ role, content })
const sid = "ses_epoch_probe"
const fire1 = (tail: string) =>
  fire({ sessionID: sid, agent: "build", messages: [msg("user", "u1"), msg("assistant", tail)] })

const out: any = {}
await fire1("a1")
out.first = rows()
out.mark1 = mark()
// the tail is untouched: the epoch matches, so nothing is written twice
await fire1("a1")
out.again = rows()
// the host rewrites the LAST message in place — same length, different text.
// The count-only key cannot see this, and `start >= messages.length` returns
// long before the tail grows again, so the hash has to be the thing that
// re-baselines the mark.
await fire1("a1 EDITED")
out.edited = rows()
out.mark2 = mark()
out.fnvEdited = fnv("a1 EDITED")
out.fnvOriginal = fnv("a1")

console.log(JSON.stringify(out))
"""


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_plugin_history_dedupe_is_epoch_aware(tmp_path):
    """The high-water-mark needs an EPOCH, not just a count.

    `context_mark.seen` says how far we got; it cannot say whether the row under
    that count is still the same row. When the host rewrites the tail in place
    (a tool result patched, a compaction summary spliced over the transcript),
    an edited message is skipped forever — `start >= messages.length` returns
    long before the tail grows again. So the key carries FNV-1a/32 of the last
    captured text in an ADDITIVE `last_hash` column, and a mismatch re-captures
    from the prior mark. A matching epoch leaves the unseen tail alone.
    """
    srv = _srv_text()
    assert "function histHash(text: unknown): string" in srv
    assert "0x811c9dc5" in srv and "Math.imul(h, 0x01000193) >>> 0" in srv, "FNV-1a/32, not a JS hash"
    assert "ALTER TABLE context_mark ADD COLUMN last_hash TEXT" in srv, "additive migration, never fatal"
    assert "UPDATE context_mark SET last_hash = ? WHERE session = ?" in srv
    cap = srv[srv.index("async function captureHistory"):]
    epoch = cap.index("const last = histHash(memMessageText(messages[start - 1] as Rec))")
    mismatch = cap.index('if (mark && String(mark.last_hash ?? "") !== last) start = Math.max(0, start - 1)')
    early = cap.index("if (start >= messages.length) return")
    assert epoch < mismatch < early, "the epoch check must PRECEDE the count-only early return"

    script = tmp_path / "epoch.ts"
    script.write_text(EPOCH)
    env = {**os.environ, "HOME": str(tmp_path)}
    (tmp_path / "probe" / ".opencode").mkdir(parents=True)
    (tmp_path / "probe" / ".opencode" / "harness.jsonc").write_text("{}\n")
    r = subprocess.run([BUN, "run", str(script), _srv_path(), str(tmp_path / "probe")],
                       capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT), env=env)
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])

    first = [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}]
    # the first firing captures the tail and stores the epoch of its last message
    assert out["first"] == first, out["first"]
    assert out["mark1"]["seen"] == 2, out["mark1"]
    assert out["mark1"]["last_hash"] == out["fnvOriginal"], out["mark1"]
    assert out["mark1"]["last_hash"] != out["fnvEdited"]
    # an untouched tail: the epoch matches, so nothing is written twice
    assert out["again"] == first, out["again"]
    # an edited tail: re-captured from the prior mark, and the mark moves with it
    assert out["edited"] == first + [{"role": "assistant", "content": "a1 EDITED"}], out["edited"]
    assert out["mark2"]["seen"] == 2, out["mark2"]
    assert out["mark2"]["last_hash"] == out["fnvEdited"], out["mark2"]


def test_plugin_python_subprocesses_are_trusted_and_bounded():
    """W4a B1/C4: every harness Python child is spawned from `/`, with `-P`
    before `-m`/`-c` and the project only via `--root`; child output is read
    through the bounded stream helper, including the risk_check CLI path."""
    srv = _srv_text()
    # install.sh puts harness in ~/.harness/venv; every harness CLI call must
    # resolve the interpreter through harnessPython() instead of assuming the
    # system python3 can import it.
    assert "export function harnessPython(): Promise<string>" in srv
    assert "HARNESS_PYTHON" in srv and "HARNESS_VENV" in srv
    harness_lines = [
        line for line in srv.splitlines()
        if '"-m", "harness"' in line and "cmds:" not in line
    ]
    assert len(harness_lines) >= 8, harness_lines
    for line in harness_lines:
        assert "harnessPython()" in line, line
    assert '"python3", "-P"' not in srv
    py_lines = [
        line for line in srv.splitlines()
        if '"python3"' in line and "cmds:" not in line
    ]
    assert len(py_lines) == 3, py_lines  # candidate, probe fallback, autosync default
    for line in py_lines + harness_lines:
        assert '"-I"' not in line, f"-I breaks harness imports: {line}"
    assert srv.count('cwd: "/"') == 3, "run/runSecret/runBudget all pin trusted cwd"
    assert not re.search(r"cwd:\s*(?:directory|projectDir|process\.cwd\(\))", srv)
    assert "new Response(" not in srv, "never buffer an unbounded child stream"
    assert len(re.findall(r"\b(?:bun|Bun)\.spawn\(", srv)) == 3
    assert srv.count("readPipeCapped(") >= 6, "definition + both pipes in run/runSecret + runBudget"
    assert "const CHILD_OUTPUT_CAP = 65536" in srv
    risk = srv[srv.index('name: "risk_check"'):srv.index('name: "secret_exec"')]
    assert 'const res = await run(args, undefined, 30000)' in risk
    assert 'await harnessPython(), "-P", "-m", "harness", "--root", directory' in risk
    assert "Bun.spawn(" not in risk and "spawn(" not in risk


def test_plugin_secret_exec_feeds_curl_config_via_stdin():
    """W4a B6: the secret never appears in child argv; curl gets a quoted
    config on stdin after policy and substituted-URL origin checks."""
    srv = _srv_text()
    block = srv[srv.index('name: "secret_exec"'):srv.index('name: "manage"')]
    assert "const config = curlConfigFromArgv(finalArgv)" in block
    assert 'runSecret([prepared.curlPath, "-q", "-K", "-"], 30000, config)' in block
    assert "...finalArgv.slice(1)" not in block, "secret-bearing argv must not reach spawn"
    assert block.index("secretPolicy(") < block.index("substituteRef(") < block.index("new URL(") < block.index("curlConfigFromArgv(")
    assert "redactTextSafe(body, sessionID)" in block
    assert "result.truncated" in block


def test_plugin_auto_memory_history_redacts_and_db_is_private():
    """W4a B7: transcript rows and FTS copies are redacted (or suppressed)
    before INSERT, and the plugin-created state DB/dir are owner-only."""
    srv = _srv_text()
    cap = srv[srv.index("async function captureHistory"):srv.index("// Lesson loop")]
    assert "redactTextSafe(raw, sessionID)" in cap
    assert "memSecret(safe)" in cap and "detectSecretSpans(safe).length" in cap
    assert "raw.slice(0, HIST_MAX_CONTENT)" not in cap
    assert "raw.slice(0, HIST_MAX_FTS)" not in cap
    assert cap.index("redactTextSafe(raw, sessionID)") < cap.index("INSERT INTO messages")
    assert "clipped" in cap and "safe.slice(0, HIST_MAX_FTS)" in cap
    db = srv[srv.index("async function memDb"):srv.index("function memSaveFact")]
    assert "mkdirSync(dir, { recursive: true, mode: 0o700 })" in db
    assert "chmodSync(dir, 0o700)" in db
    assert "chmodSync(file, 0o600)" in db
    assert "secureDbFiles()" in db


def test_plugin_skill_view_and_jsonc_use_safe_boundaries():
    """W4a B5/A2: readSkill resolves real paths before reading, and every
    plugin JSONC strip uses the string-aware scanner (never blind regexes)."""
    srv = _srv_text()
    assert "export async function skillRealTarget" in srv
    start = srv.index("export async function skillRealTarget")
    fn = srv[start:srv.index("const SKILL_STOP", start)]
    assert "fs.realpath(base)" in fn and "fs.realpath(target)" in fn
    assert "path.relative(realBase, realTarget)" in fn
    rs = srv[srv.index("async function readSkill"):srv.index("function stateDir")]
    assert "skillRealTarget(base, target)" in rs
    assert "skillRealTarget(dirname(skillPath), skillPath)" in rs
    assert "await readFile(target)" not in rs, "never read the unresolved target"
    assert srv.count("stripJsonc(") == 4, "definition + secrets/plugin/memory config readers"
    assert r'replace(/\/\*[\s\S]*?\*\//g, "")' not in srv
    assert r"replace(/(^|\s)\/\/.*$/gm" not in srv


def test_plugin_redaction_hardening_and_memory_parity():
    """W4a B8/C1/C2/A11: fail-closed redaction, bounded vaults, code-aware
    detection, and Python's placeholder-value exemption in memSecret."""
    srv = _srv_text()
    assert "const MIN_SECRET_VALUE_LEN = 6" in srv
    assert "const MAX_VAULT_SESSIONS = 64" in srv
    assert 'return "[redacted]"' in srv, "redactTextSafe must fail closed"
    assert "if (/[()\\[\\]{}.,;]/.test(v)) return null" in srv
    assert "let vault = SECRET_VAULTS.get(sessionID)" in srv
    vault = srv[srv.index("function getVault"):srv.index("function stripJsonc")]
    assert "SECRET_VAULTS.delete(sessionID)" in vault and "SECRET_VAULTS.set(sessionID, existing)" in vault
    assert vault.index("SECRET_VAULTS.delete(sessionID)") < vault.index("MAX_VAULT_SESSIONS")
    mem = srv[srv.index("function memSecret"):srv.index("/** The durable lines")]
    assert "MEM_GENERIC_SECRET" in mem and "MEM_PLACEHOLDER_VALUE.test(value)" in mem
    assert "const MEM_PLACEHOLDER_VALUE" in srv


def test_plugin_fact_writes_are_unique_and_conflict_safe():
    """W4b A12: memDb enforces normalized uniqueness and installs the same FTS
    triggers as store.py; memSaveFact uses INSERT OR IGNORE and reports a lost
    race as 0 (duplicate) instead of inserting a second row or a bogus id."""
    srv = _srv_text()
    db = srv[srv.index("async function memDb"):srv.index("function memSaveFact")]
    assert "CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text, tokenize='porter')" in db
    assert "CREATE TRIGGER IF NOT EXISTS facts_fts_ai AFTER INSERT ON facts" in db
    assert "CREATE TRIGGER IF NOT EXISTS facts_fts_ad AFTER DELETE ON facts" in db
    assert "DELETE FROM facts WHERE id NOT IN (SELECT MIN(id) FROM facts GROUP BY lower(text))" in db
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_norm ON facts(lower(text))" in db
    assert "DELETE FROM facts_fts WHERE rowid NOT IN (SELECT id FROM facts)" in db
    assert "INSERT INTO facts_fts(rowid, text) SELECT id, text FROM facts f" in db
    save = srv[srv.index("function memSaveFact"):srv.index("interface MemSeenState")]
    assert "INSERT OR IGNORE INTO facts(text,source,ts) VALUES(?,?,?)" in save
    assert "INSERT INTO facts(text,source,ts)" not in save
    assert "SELECT changes() AS n" in save and "if (!changes) return 0" in save
    assert "SELECT last_insert_rowid() AS id" in save


def test_plugin_lesson_recall_never_falls_back_to_unrelated_entries():
    """W4b A6: a non-empty query matching no MEMORY.md entry returns nothing;
    only an empty/termless query may list the newest lessons."""
    srv = _srv_text()
    body = srv[srv.index("async function lessonFacts"):srv.index("async function recallFacts")]
    assert "return (q.length ? hits : entries).slice(-limit)" in body
    assert "(hits.length ? hits : entries)" not in body


def test_plugin_todowrite_transaction_and_failure_reporting():
    """W4b C3: todo replacement is one transaction (rollback on insert failure)
    and a DB failure returns null so the tool reports the failure instead of a
    deceptive zero-todo success."""
    srv = _srv_text()
    body = srv[srv.index("async function writeTodos"):srv.index("/** Words long enough")]
    assert "Promise<Rec[] | null>" in body
    assert "if (!db) return null" in body
    assert body.index('db.run("BEGIN IMMEDIATE")') < body.index('db.run("DELETE FROM todos WHERE session = ?"')
    assert body.index('db.run("DELETE FROM todos WHERE session = ?"') < body.index('db.run("INSERT INTO todos')
    assert body.index('db.run("INSERT INTO todos') < body.index('db.run("COMMIT")')
    assert 'db.run("ROLLBACK")' in body
    assert "return null" in body and "return []" not in body
    assert "console.error(`[harness] todo write failed: ${short(e)}`)" in body
    tool = srv[srv.index('name: "todowrite"'):srv.index('name: "todoread"')]
    assert "if (!rows)" in tool and "todowrite failed: could not save the todo list" in tool


def test_plugin_ui_state_writes_are_atomic_and_serialized():
    """W4b C5: each write uses a unique tmp path and per-target promise queue
    so concurrent updates merge instead of racing on one `.tmp`."""
    srv = _srv_text()
    body = srv[srv.index("const UI_STATE_QUEUE"):srv.index("function escapeLike")]
    assert "const UI_STATE_QUEUE = new Map<string, Promise<void>>()" in body
    assert "const prev = UI_STATE_QUEUE.get(target) ?? Promise.resolve()" in body
    assert "const run = prev.catch(() => {}).then(async () => {" in body
    assert "const tmp = `${target}.${process.pid}.${++uiStateTmpSeq}.tmp`" in body
    assert "await fs.rename(tmp, target)" in body
    assert body.index("UI_STATE_QUEUE.set(target, run)") < body.index("await run")
    assert "if (UI_STATE_QUEUE.get(target) === run) UI_STATE_QUEUE.delete(target)" in body


def test_plugin_auto_memory_uses_incremental_cursor_and_lru_seen():
    """W4b C8: captureMemory only normalizes the unseen assistant tail using a
    count+hash cursor, advances it after DB work succeeds, and caps the
    per-session memSeen map with LRU eviction instead of walking whole history."""
    srv = _srv_text()
    assert "interface MemSeenState" in srv
    assert "const MEM_SEEN_SESSIONS = 100" in srv
    seen = srv[srv.index("function memSeenFor"):srv.index("// History feed:")]
    assert "memSeen.delete(sessionID)" in seen and "memSeen.set(sessionID, existing)" in seen
    assert "if (memSeen.size >= MEM_SEEN_SESSIONS)" in seen
    assert "memSeen.delete(oldest)" in seen
    body = srv[srv.index("async function captureMemory"):srv.index("/** Per-file unified-diff")]
    assert "function memAssistantTexts" not in srv
    assert "state.count > 0 && state.count <= messages.length" in body
    assert "histHash(memMessageText(prev)) === state.lastHash" in body
    assert "for (let i = start; i < messages.length; i++)" in body
    assert body.index("await captureHistory(db, sessionID, messages)") < body.index("state.seen.add(h)")
    assert body.index("state.seen.add(h)") < body.index("state.count = messages.length")
    assert "state.lastHash = histHash(memMessageText(messages[messages.length - 1] as Rec))" in body


def test_plugin_install_gate_memoizes_per_directory_with_retry_ttl():
    """W4b C10: the install gate is keyed per project directory, caches valid
    answers briefly, and retries empty/error answers after a short delay
    instead of pinning one global promise/verdict forever."""
    srv = _srv_text()
    assert "let installGateCheck" not in srv
    assert "const installGateChecks = new Map<string, InstallGateEntry>()" in srv
    assert "const INSTALL_GATE_TTL_MS = 60_000" in srv
    assert "const INSTALL_GATE_RETRY_MS = 5_000" in srv
    body = srv[srv.index("function installGateLine"):srv.index("const NUDGE_MARK")]
    assert 'const key = String(directory ?? "")' in body
    assert "const hit = installGateChecks.get(key)" in body
    assert "now - hit.at < (hit.ok ? INSTALL_GATE_TTL_MS : INSTALL_GATE_RETRY_MS)" in body
    assert "entry.ok = false" in body and "entry.ok = true" in body
    assert "installGateChecks.delete(key)" in body and "installGateChecks.set(key, entry)" in body
    assert "if (installGateChecks.size > 50)" in body


def test_plugin_manage_confirm_gates_and_input_validation():
    """W4b B3: every mutating manage action and global targeting is
    confirm-gated; name/command/url are validated before spawning the CLI, and
    dry_run never falls through to a mutating CLI that ignores --dry-run."""
    srv = _srv_text()
    assert 'mcp: ["add", "remove", "prune"]' in srv
    assert 'plugin: ["install", "uninstall"]' in srv
    assert 'agents: ["install", "uninstall"]' in srv
    assert 'skills: ["remove"]' in srv
    assert "export function manageNeedsConfirm" in srv
    assert "if (input?.global === true) return true" in srv
    assert "export function manageValidationError" in srv
    assert "MANAGE_NAME_RE" in srv and "function validManageUrl" in srv
    validate = srv[srv.index("function validManageUrl"):srv.index("const HarnessPlugin")]
    assert 'name.startsWith("-")' in validate and "MANAGE_NAME_RE.test(name)" in validate
    assert 'parsed.protocol === "http:" || parsed.protocol === "https:"' in validate
    assert 'command.startsWith("-")' in validate
    tool = srv[srv.index('name: "manage"'):srv.index('name: "todowrite"')]
    assert "const validation = manageValidationError(input)" in tool
    assert "if (manageNeedsConfirm(input) && !dryRun && !confirm)" in tool
    assert "if (dryRun && mutating && !cliDryRun)" in tool
    assert 'if (dryRun && cliDryRun) argv.push("--dry-run")' in tool
    assert "destructive" not in tool


# Continuous shell execution monitoring: the foreground `shell` tool must not
# guess an execution timeout; instead it waits for the real exit and returns
# early on first output (or terminal event), leaving the original promise
# pending, while the monitor sends one synthetic notice for the outcome.
SHELL_MONITOR = r"""
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs"
import { join } from "node:path"

const file = process.argv[2]
const root = process.argv[3]
const plug: any = (await import(file)).default

const fixture = (prefix: string): string => {
  const d = mkdtempSync(join(root, prefix))
  mkdirSync(join(d, ".opencode"), { recursive: true })
  writeFileSync(join(d, ".opencode", "harness.jsonc"), "{}\n")
  return d
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))
const waitFor = async (check: () => boolean, ms = 2000) => {
  const end = Date.now() + ms
  while (Date.now() < end) {
    try { if (check()) return true } catch {}
    await sleep(10)
  }
  return false
}
const withTimeout = async (p: any, label: string, ms = 2000) => {
  let timer: any = null
  try {
    return await Promise.race([
      Promise.resolve(p),
      new Promise((_, rej) => {
        timer = setTimeout(() => rej(new Error(`timeout waiting for ${label}`)), ms)
      }),
    ])
  } finally {
    if (timer) clearTimeout(timer)
  }
}
const typesOf = (opts: any): string[] =>
  Array.isArray(opts?.types) ? opts.types.map(String)
    : typeof opts?.types === "string" ? [opts.types] : []

function makeShellCtx(dir: string) {
  const skills: any[] = []
  const tools: any[] = []
  const hooks: any = {}
  const synthetic: any[] = []
  const subscribes: any[] = []
  const origCalls: any[] = []
  let updateCalls = 0
  let origImpl: (input: any, context: any) => any = async () => ({})

  const fakeShell: any = {
    name: "shell",
    description: "fake shell",
    input: {},
    execute: (input: any, context: any) => {
      origCalls.push({ input, context })
      return origImpl(input, context)
    },
  }
  tools.push(fakeShell)

  const makeStream = () => {
    const queue: any[] = []
    const waiters: any[] = []
    return {
      [Symbol.asyncIterator]() {
        return {
          next() {
            if (queue.length) return Promise.resolve({ value: queue.shift(), done: false })
            return new Promise((resolve) => waiters.push(resolve))
          },
          return() { return Promise.resolve({ value: undefined, done: true }) },
        }
      },
      push(ev: any) {
        if (waiters.length) waiters.shift()({ value: ev, done: false })
        else queue.push(ev)
      },
    }
  }

  const editor: any = {
    list: () => tools.slice(),
    get: (name: string) => tools.find((x: any) => x.name === name),
    add: (t: any) => { tools.push(t) },
    update: (name: string, fn: any) => {
      const t = tools.find((x: any) => x.name === name)
      if (!t) return false
      updateCalls += 1
      const r = fn(t)
      const apply = (v: any) => {
        if (v && typeof v === "object" && v !== t) {
          const i = tools.indexOf(t)
          if (i >= 0) tools[i] = v
        }
        return true
      }
      if (r && typeof r.then === "function") return r.then(apply).catch(() => false)
      return apply(r)
    },
    remove: (name: string) => {
      const i = tools.findIndex((x: any) => x.name === name)
      if (i >= 0) tools.splice(i, 1)
    },
  }

  const ctx: any = {
    location: { directory: dir },
    options: {},
    skill: {
      list: async () => skills,
      transform: async (cb: any) => {
        await cb({ list: () => skills, add: (s: any) => skills.push(s) })
      },
    },
    tool: {
      transform: async (cb: any) => { await cb(editor) },
      hook: async (n: string, fn: any) => { hooks[`tool:${n}`] = fn },
    },
    session: {
      hook: async (n: string, fn: any) => { hooks[`session:${n}`] = fn },
      wait: async () => {},
      synthetic: async (msg: any) => { synthetic.push(msg); return msg },
      get: async (arg: any) => {
        const sid = String(arg?.sessionID ?? arg ?? "")
        if (sid.startsWith("ses_child")) return { id: sid, parentID: "ses_parent" }
        return { id: sid }
      },
    },
    event: {
      subscribe: (opts: any) => {
        const stream = makeStream()
        subscribes.push({ opts, push: stream.push })
        return stream
      },
    },
  }

  return {
    ctx, tools, hooks, synthetic, subscribes, origCalls,
    get updateCalls() { return updateCalls },
    shellTool: () => tools.find((t: any) => t.name === "shell"),
    setOrig: (fn: (input: any, context: any) => any) => { origImpl = fn },
  }
}

const out: any = {}
const dir = fixture("harness-shell-main-")
const s = makeShellCtx(dir)
out.setupReturned = (await plug.setup(s.ctx)) === undefined
out.mainUpdateCalls = s.updateCalls

const shellSubs = s.subscribes.filter((x: any) => typesOf(x.opts).includes("shell.created"))
const shellSub = shellSubs[0]
out.shellSubCount = shellSubs.length
out.shellTypes = shellSub ? typesOf(shellSub.opts) : []
out.shellHasSignal = Boolean(shellSub?.opts?.signal)
const shellPush = (ev: any) => {
  if (!shellSub) throw new Error("no shell subscription registered")
  shellSub.push(ev)
}
const synFor = (sid: string) => s.synthetic.filter((m: any) => m?.sessionID === sid)

// ---- foreground: early return on first output, original stays pending, one
// terminal notice when the shell actually exits ----
{
  const outFile = join(dir, "fg.log")
  const base = s.origCalls.length
  let fgOrigSettled = false
  let resolveFgOrig: (v: any) => void = () => {}
  const stalled = new Promise((resolve) => {
    resolveFgOrig = (v: any) => { fgOrigSettled = true; resolve(v) }
  })
  // never resolved by the test: early return must not wait on it
  s.setOrig(() => stalled)
  const fgInput: any = { command: "build" }
  const fgCall = s.shellTool().execute(fgInput, { sessionID: "ses_fg", id: "call_fg" })
  out.fgOrigCalled = await waitFor(() => s.origCalls.length > base, 500)
  const fgOrig = s.origCalls[base]
  out.fgOrigTimeout = fgOrig?.input?.timeout
  out.fgOrigCommand = fgOrig?.input?.command
  out.fgOrigInputSameRef = fgOrig?.input === fgInput
  out.fgInputUntouched = fgInput.timeout === undefined

  shellPush({
    type: "shell.created",
    data: {
      info: {
        id: "sh_fg", status: "running", command: "build", cwd: dir,
        shell: "/bin/bash", file: outFile,
        metadata: { sessionID: "ses_fg", callID: "call_fg" },
        time: { started: Date.now() },
      },
    },
  })
  writeFileSync(outFile, "first line\nsecond line\n")

  const res = await withTimeout(fgCall, "foreground early return")
  out.fgResultShellId = res?.output?.shellID
  out.fgResultStatus = res?.metadata?.status
  out.fgResultContentHasLine = JSON.stringify(res?.content ?? "").includes("first line")
  out.fgResultExitCode = res?.output?.exitCode === null ? null : String(res?.output?.exitCode)
  out.fgResultTruncated = res?.output?.truncated
  out.fgResultFullOutputPathMatches = res?.output?.fullOutputPath === outFile
  out.fgResultWallTimeNumber =
    typeof res?.output?.wallTimeSeconds === "number" && res?.output?.wallTimeSeconds >= 0
  out.fgResultOutputString = typeof res?.output?.output === "string"
  out.fgResultMetadataShellId = res?.metadata?.shellID
  out.fgOrigStillPending = !fgOrigSettled

  shellPush({ type: "shell.exited", data: { id: "sh_fg", exit: 0, status: "exited" } })
  out.fgSynFound = await waitFor(() => synFor("ses_fg").length >= 1, 2000)
  await sleep(60)
  const fgSyn = synFor("ses_fg")
  out.fgSyntheticCount = fgSyn.length
  const fgText = String(fgSyn[0]?.text ?? "")
  out.fgSynPreview = fgText.slice(0, 240)
  out.fgSynSession = fgSyn[0]?.sessionID === "ses_fg"
  out.fgSynHasShellId = fgText.includes("sh_fg")
  out.fgSynHasExit = /exit/i.test(fgText)
  out.fgSynHasCompletion = /complet|success|done|finish/i.test(fgText)
  out.fgSynMetaHarnessShell = fgSyn[0]?.metadata?.harnessShell ?? null
  void resolveFgOrig
}

// ---- fast call: original resolves before any output, returns unchanged, no synthetic ----
{
  const base = s.origCalls.length
  const outFile = join(dir, "fast.log")
  const fastResult = {
    output: {
      shellID: "sh_fast", exitCode: 0, truncated: false, fullOutputPath: outFile,
      wallTimeSeconds: 0.1, output: "done",
    },
    content: [{ type: "text", text: "original fast result" }],
    metadata: { status: "completed", shellID: "sh_fast" },
  }
  s.setOrig(() => Promise.resolve(fastResult))
  const fastCall = s.shellTool().execute({ command: "fast" }, { sessionID: "ses_fast", id: "call_fast" })
  shellPush({
    type: "shell.created",
    data: {
      info: {
        id: "sh_fast", status: "running", command: "fast", cwd: dir,
        shell: "/bin/bash", file: outFile,
        metadata: { sessionID: "ses_fast", callID: "call_fast" },
        time: { started: Date.now() },
      },
    },
  })
  const fastRes = await withTimeout(fastCall, "fast original result")
  out.fastOrigCalled = s.origCalls.length > base
  out.fastSameObject = fastRes === fastResult
  out.fastResultShellId = fastRes?.output?.shellID
  shellPush({ type: "shell.exited", data: { id: "sh_fast", exit: 0, status: "exited" } })
  await sleep(120)
  out.fastSyntheticCount = synFor("ses_fast").length
}

// ---- background: returns immediately, one first-output notice, no terminal duplicate ----
{
  const outFile = join(dir, "bg.log")
  const base = s.origCalls.length
  const bgResult = {
    output: {
      shellID: "sh_bg", exitCode: null, truncated: false, fullOutputPath: outFile,
      wallTimeSeconds: 0, output: "",
    },
    content: [{ type: "text", text: "running in background" }],
    metadata: { status: "running", shellID: "sh_bg" },
  }
  s.setOrig(() => Promise.resolve(bgResult))
  const bgCall = s.shellTool().execute({ command: "serve", background: true }, { sessionID: "ses_bg", id: "call_bg" })
  const bgRes = await withTimeout(bgCall, "background call")
  const bgOrig = s.origCalls[base]
  out.bgOrigBackground = bgOrig?.input?.background === true
  out.bgOrigCommand = bgOrig?.input?.command
  out.bgResultShellId = bgRes?.output?.shellID
  out.bgResultStatus = bgRes?.metadata?.status

  shellPush({
    type: "shell.created",
    data: {
      info: {
        id: "sh_bg", status: "running", command: "serve", cwd: dir,
        shell: "/bin/bash", file: outFile,
        metadata: { sessionID: "ses_bg", callID: "call_bg", background: true },
        time: { started: Date.now() },
      },
    },
  })
  writeFileSync(outFile, "bg first output line\n")
  out.bgSynFound = await waitFor(() => synFor("ses_bg").length >= 1, 2000)
  await sleep(40)
  const bgBefore = synFor("ses_bg")
  const bgTextBefore = String(bgBefore[0]?.text ?? "")
  out.bgSyntheticCount = bgBefore.length
  out.bgSynPreview = bgTextBefore.slice(0, 240)
  out.bgSynHasShellId = bgTextBefore.includes("sh_bg")
  out.bgSynHasCommand = bgTextBefore.includes("serve")

  shellPush({ type: "shell.exited", data: { id: "sh_bg", exit: 0, status: "exited" } })
  await sleep(120)
  const bgAfter = synFor("ses_bg")
  out.bgSyntheticAfterExit = bgAfter.length
  out.bgSynSameTextAfterExit = String(bgAfter[0]?.text ?? "") === bgTextBefore && bgBefore.length > 0
}

// ---- automation and codemode: input passes through untouched, no notices ----
{
  const outFile = join(dir, "auto.log")
  const base = s.origCalls.length
  const autoResult = {
    output: {
      shellID: "sh_auto", exitCode: null, truncated: false, fullOutputPath: outFile,
      wallTimeSeconds: 0, output: "",
    },
    content: [{ type: "text", text: "auto running" }],
    metadata: { status: "running", shellID: "sh_auto" },
  }
  s.setOrig(() => Promise.resolve(autoResult))
  const autoInput: any = { command: "x", timeout: 30000 }
  const autoCall = s.shellTool().execute(autoInput, {
    sessionID: "ses_auto", id: "call_auto", automation: { id: "aut_1" },
  })
  const autoRes = await withTimeout(autoCall, "automation call")
  const autoOrig = s.origCalls[base]
  out.autoOrigTimeout = autoOrig?.input?.timeout
  out.autoOrigSameInput = autoOrig?.input === autoInput
  out.autoInputUntouched = autoInput.timeout === 30000
  out.autoResultShellId = autoRes?.output?.shellID
  shellPush({
    type: "shell.created",
    data: {
      info: {
        id: "sh_auto", status: "running", command: "x", cwd: dir,
        shell: "/bin/bash", file: outFile,
        metadata: { sessionID: "ses_auto", callID: "call_auto" },
        time: { started: Date.now() },
      },
    },
  })
  writeFileSync(outFile, "auto output\n")
  await sleep(150)
  out.autoSyntheticCount = synFor("ses_auto").length
  shellPush({ type: "shell.exited", data: { id: "sh_auto", exit: 0, status: "exited" } })
  await sleep(100)
  out.autoSyntheticAfterExit = synFor("ses_auto").length
}
{
  const outFile = join(dir, "code.log")
  const base = s.origCalls.length
  const codeResult = {
    output: {
      shellID: "sh_code", exitCode: null, truncated: false, fullOutputPath: outFile,
      wallTimeSeconds: 0, output: "",
    },
    content: [{ type: "text", text: "codemode running" }],
    metadata: { status: "running", shellID: "sh_code" },
  }
  s.setOrig(() => Promise.resolve(codeResult))
  const codeInput: any = { command: "y", timeout: 30000 }
  const codeCall = s.shellTool().execute(codeInput, {
    sessionID: "ses_code", id: "call_code", codemode: true,
  })
  const codeRes = await withTimeout(codeCall, "codemode call")
  const codeOrig = s.origCalls[base]
  out.codeOrigTimeout = codeOrig?.input?.timeout
  out.codeOrigSameInput = codeOrig?.input === codeInput
  out.codeInputUntouched = codeInput.timeout === 30000
  out.codeResultShellId = codeRes?.output?.shellID
  shellPush({
    type: "shell.created",
    data: {
      info: {
        id: "sh_code", status: "running", command: "y", cwd: dir,
        shell: "/bin/bash", file: outFile,
        metadata: { sessionID: "ses_code", callID: "call_code" },
        time: { started: Date.now() },
      },
    },
  })
  writeFileSync(outFile, "codemode output\n")
  await sleep(150)
  out.codeSyntheticCount = synFor("ses_code").length
  shellPush({ type: "shell.exited", data: { id: "sh_code", exit: 0, status: "exited" } })
  await sleep(100)
  out.codeSyntheticAfterExit = synFor("ses_code").length
}

// ---- child session (subagent): no early return, no synthetic notices ----
{
  const outFile = join(dir, "child-fg.log")
  const base = s.origCalls.length
  let resolveChildOrig: (v: any) => void = () => {}
  const childOrig = new Promise((resolve) => {
    resolveChildOrig = (v: any) => resolve(v)
  })
  const childResult = {
    output: {
      shellID: "sh_child_fg", exitCode: 0, truncated: false, fullOutputPath: outFile,
      wallTimeSeconds: 0.2, output: "child done",
    },
    content: [{ type: "text", text: "original child result" }],
    metadata: { status: "completed", shellID: "sh_child_fg" },
  }
  s.setOrig(() => childOrig)
  const childCall = s.shellTool().execute({ command: "child-build" }, { sessionID: "ses_child_fg", id: "call_child_fg" })
  let childEarlyResolved = false
  void childCall.then(() => { childEarlyResolved = true })
  out.childFgOrigCalled = await waitFor(() => s.origCalls.length > base, 500)
  const childOrigCall = s.origCalls[base]
  out.childFgTimeout = childOrigCall?.input?.timeout
  shellPush({
    type: "shell.created",
    data: {
      info: {
        id: "sh_child_fg", status: "running", command: "child-build", cwd: dir,
        shell: "/bin/bash", file: outFile,
        metadata: { sessionID: "ses_child_fg", callID: "call_child_fg" },
        time: { started: Date.now() },
      },
    },
  })
  writeFileSync(outFile, "child first output\n")
  await sleep(200)
  out.childFgNoEarlyReturn = !childEarlyResolved
  resolveChildOrig(childResult)
  const childRes = await withTimeout(childCall, "child foreground result")
  out.childFgSameObject = childRes === childResult
  out.childFgResultShellId = childRes?.output?.shellID
  shellPush({ type: "shell.exited", data: { id: "sh_child_fg", exit: 0, status: "exited" } })
  await sleep(120)
  out.childFgSyntheticCount = synFor("ses_child_fg").length
}
{
  const outFile = join(dir, "child-bg.log")
  const base = s.origCalls.length
  const childBgResult = {
    output: {
      shellID: "sh_child_bg", exitCode: null, truncated: false, fullOutputPath: outFile,
      wallTimeSeconds: 0, output: "",
    },
    content: [{ type: "text", text: "child background running" }],
    metadata: { status: "running", shellID: "sh_child_bg" },
  }
  s.setOrig(() => Promise.resolve(childBgResult))
  const childBgCall = s.shellTool().execute({ command: "child-serve", background: true }, { sessionID: "ses_child_bg", id: "call_child_bg" })
  const childBgRes = await withTimeout(childBgCall, "child background call")
  out.childBgSameObject = childBgRes === childBgResult
  out.childBgOrigBackground = s.origCalls[base]?.input?.background === true
  shellPush({
    type: "shell.created",
    data: {
      info: {
        id: "sh_child_bg", status: "running", command: "child-serve", cwd: dir,
        shell: "/bin/bash", file: outFile,
        metadata: { sessionID: "ses_child_bg", callID: "call_child_bg", background: true },
        time: { started: Date.now() },
      },
    },
  })
  writeFileSync(outFile, "child bg output\n")
  await sleep(150)
  out.childBgSyntheticAfterOutput = synFor("ses_child_bg").length
  shellPush({ type: "shell.exited", data: { id: "sh_child_bg", exit: 0, status: "exited" } })
  await sleep(120)
  out.childBgSyntheticAfterExit = synFor("ses_child_bg").length
}

// ---- missing host APIs: setup still succeeds, shell monitor stays off ----
{
  const dirM = fixture("harness-shell-noevent-")
  const sM = makeShellCtx(dirM)
  delete sM.ctx.event
  let threw = ""
  let ret: any
  try { ret = await plug.setup(sM.ctx) } catch (e: any) { threw = String(e?.message ?? e) }
  out.missingNoEventThrew = threw
  out.missingNoEventReturned = ret === undefined
  out.missingNoEventSubscribes = sM.subscribes.length
  out.missingNoEventUpdateCalls = sM.updateCalls
}
{
  const dirM2 = fixture("harness-shell-nosynth-")
  const sM2 = makeShellCtx(dirM2)
  delete sM2.ctx.session.synthetic
  let threw = ""
  let ret: any
  try { ret = await plug.setup(sM2.ctx) } catch (e: any) { threw = String(e?.message ?? e) }
  out.missingNoSynThrew = threw
  out.missingNoSynReturned = ret === undefined
  out.missingNoSynShellSubs = sM2.subscribes.filter((x: any) => typesOf(x.opts).includes("shell.created")).length
  out.missingNoSynUpdateCalls = sM2.updateCalls
  out.missingNoSynSubscribeTypes = sM2.subscribes.map((x: any) => x.opts?.types ?? null)
}

console.log(JSON.stringify(out))
// Exit explicitly: the fake harness keeps live background event subscriptions
// open, and bun waits on them after the result is emitted. The JSON is fully
// produced before this point, so every assertion still runs on real results.
process.exit(0)
"""


@pytest.mark.skipif(BUN is None, reason="bun is not installed")
def test_plugin_shell_monitor(tmp_path):
    """Continuous shell observation: foreground shell calls pass timeout=-1,
    return early on first output with the original promise still pending, send
    one terminal synthetic notice on exit, background calls return immediately
    with one first-output notice and no duplicate terminal notice, automation
    and codemode calls are untouched, and hosts missing event/synthetic APIs
    keep setup working without installing the shell monitor."""
    from harness.cli import _plugin_files
    script = tmp_path / "shell_monitor.ts"
    script.write_text(SHELL_MONITOR)
    env = {**os.environ, "HOME": str(tmp_path)}
    r = subprocess.run([BUN, "run", str(script), _plugin_files()[0], str(tmp_path)],
                       capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT), env=env)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])

    # setup + feature detection: one shell subscription with signal
    assert out["setupReturned"] is True, out
    assert out["mainUpdateCalls"] >= 1, out
    assert out["shellSubCount"] == 1, out
    assert out["shellHasSignal"] is True, out
    for t in ("shell.created", "shell.exited", "shell.deleted"):
        assert t in out["shellTypes"], (t, out["shellTypes"])

    # foreground
    assert out["fgOrigCalled"] is True, out
    assert out["fgOrigTimeout"] == -1, out
    assert out["fgOrigCommand"] == "build", out
    assert out["fgOrigInputSameRef"] is False, out
    assert out["fgInputUntouched"] is True, out
    assert out["fgResultShellId"] == "sh_fg", out
    assert out["fgResultStatus"] == "running", out
    assert out["fgResultContentHasLine"] is True, out
    assert out["fgResultExitCode"] is None, out
    assert out["fgResultTruncated"] is False, out
    assert out["fgResultFullOutputPathMatches"] is True, out
    assert out["fgResultWallTimeNumber"] is True, out
    assert out["fgResultOutputString"] is True, out
    assert out["fgResultMetadataShellId"] == "sh_fg", out
    assert out["fgOrigStillPending"] is True, out
    assert out["fgSynFound"] is True, out
    assert out["fgSyntheticCount"] == 1, out
    assert out["fgSynSession"] is True, out
    assert out["fgSynHasShellId"] is True, out
    assert out["fgSynHasExit"] is True, out
    assert out["fgSynHasCompletion"] is True, out
    assert out["fgSynMetaHarnessShell"] == "sh_fg", out

    # original resolves before output -> unchanged result, no synthetic
    assert out["fastOrigCalled"] is True, out
    assert out["fastSameObject"] is True, out
    assert out["fastResultShellId"] == "sh_fast", out
    assert out["fastSyntheticCount"] == 0, out

    # background -> immediate result, one first-output notice, no terminal duplicate
    assert out["bgResultShellId"] == "sh_bg", out
    assert out["bgResultStatus"] == "running", out
    assert out["bgOrigBackground"] is True, out
    assert out["bgOrigCommand"] == "serve", out
    assert out["bgSynFound"] is True, out
    assert out["bgSyntheticCount"] == 1, out
    assert out["bgSynHasShellId"] is True, out
    assert out["bgSynHasCommand"] is True, out
    assert out["bgSyntheticAfterExit"] == 1, out
    assert out["bgSynSameTextAfterExit"] is True, out

    # child session (subagent): no early return, no synthetic notices
    assert out["childFgOrigCalled"] is True, out
    assert out["childFgTimeout"] == -1, out
    assert out["childFgNoEarlyReturn"] is True, out
    assert out["childFgSameObject"] is True, out
    assert out["childFgResultShellId"] == "sh_child_fg", out
    assert out["childFgSyntheticCount"] == 0, out
    assert out["childBgSameObject"] is True, out
    assert out["childBgOrigBackground"] is True, out
    assert out["childBgSyntheticAfterOutput"] == 0, out
    assert out["childBgSyntheticAfterExit"] == 0, out

    # automation and codemode: untouched input, no notices
    assert out["autoOrigTimeout"] == 30000, out
    assert out["autoOrigSameInput"] is True, out
    assert out["autoInputUntouched"] is True, out
    assert out["autoResultShellId"] == "sh_auto", out
    assert out["autoSyntheticCount"] == 0, out
    assert out["autoSyntheticAfterExit"] == 0, out
    assert out["codeOrigTimeout"] == 30000, out
    assert out["codeOrigSameInput"] is True, out
    assert out["codeInputUntouched"] is True, out
    assert out["codeResultShellId"] == "sh_code", out
    assert out["codeSyntheticCount"] == 0, out
    assert out["codeSyntheticAfterExit"] == 0, out

    # missing APIs: setup succeeds, no shell subscribe, no tool update
    assert out["missingNoEventThrew"] == "", out
    assert out["missingNoEventReturned"] is True, out
    assert out["missingNoEventSubscribes"] == 0, out
    assert out["missingNoEventUpdateCalls"] == 0, out
    assert out["missingNoSynThrew"] == "", out
    assert out["missingNoSynReturned"] is True, out
    assert out["missingNoSynShellSubs"] == 0, out
    assert out["missingNoSynUpdateCalls"] == 0, out
    assert out["missingNoSynSubscribeTypes"] == [["experimental.job.updated"]], out
