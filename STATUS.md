# Harness — status

`HARNESS_MOCK=1 python -m pytest -q` → **546 passed** (8 skip without `bun` on PATH);
`node --test tests/*.test.mjs` → **96 passed**.
The headless CLI path was retired (9 modules + 4 commands deleted; live features run in the
plugin) — history lives in `git log`; this file is current state only.

## What it is

Python core + one stock-opencode v2 plugin (`harness/plugin/{harness.ts,tui.tsx}`). No fork, no
relay, no API keys in harness: models come from your opencode config, and every agent inherits your
default. ~7.3k lines across 19 Python modules, stdlib-only, SQLite for state.

## Model awareness and a usage ledger

`harness models status [--json]` answers, from cache and without any probe, what this install
can name: available/free/strong-free counts, sync age plus stale flag and last error, the ten
most recent models, and per provider its 24h usage plus published quota/limits. Warnings name
a missing or stale list, a failed sync, an exhausted provider and a benchmark table older than
90 days. `models sync --auto` runs at most once per 6h — or when recents changed / the last
sync failed — under an flock, and never erases the last good list when `opencode models` fails.
There is no health probe and no tier walk: the old `models-health.json` ledger is ignored, and
the last good list is the only claim about usability.

Usage is ingested from opencode's `session_message` rows into `~/.harness/usage.jsonl` (mode
0600): id, time, session/agent/provider/model/variant, token counts and cost — never prompt or
message text. `harness usage ingest|report|quota` reads it. Limits live in `harness/data/provider-limits.json` with source
and date; unknown providers get no invented numeric limit. The plugin fires one best-effort
sync+ingest on the first `context` hook per session and ingests before any model status is shown.

## One model, inherited — no router

Harness does not pick a model per worker. The owner runs one model in opencode
and every harness agent and subagent inherits it: agent files carry no `model:`
line and the orchestrator never passes a `model` field. The live session row is
the durable record of the choice (so a TUI switch wins); `models.model`,
`HARNESS_MODEL` and `opencode.json` are fallbacks for a call with no session.
The router — tier selection, per-role pins and variants, health probes,
fallbacks, the variant council and the upstream panel — was removed with its
config keys and tools (`models_route`, `panel_route`, `council`, `models
route/check/panel/council`). `harness/models.py` now only resolves the session
model and keeps the local `opencode models` + models.dev cache for
`models status` / `list` / `sync`.

## Per-project pipeline stages

The orchestrator prompt no longer hard-codes one process. At task start it reads the `pipeline`
tool (`harness pipeline --json`), which resolves the effective plan from the nearest
`.opencode/harness.jsonc`: the five semantic stages (triage, plan, build, verify, report) in
order, each stage's `enabled`/`workers`/`optional`/`note`, the `plan_when` triggers, the plan
stage's `max_spawns`. A project can disable a stage, swap its workers,
narrow the planning triggers or lower the budget; partial overrides deep-merge with the
defaults, unknown stage ids/fields/triggers are refused, and the change takes effect on the next task without reinstalling the agents. The prompt keeps the defaults as a fallback for
clients where the tool is unavailable. The document also carries the effective model and its
source (`session`, `models.model`, `HARNESS_MODEL` or `opencode.json`), so the
sidebar Pipeline row reflects a model change;
`harness pipeline --check` verifies every worker role resolves to an installed harness agent or
an opencode builtin and exits 1 on a role that cannot spawn.

## Skills, agents and MCP handling

Skill discovery no longer pays twice: `scan()` parses each `SKILL.md` once (it used to read
every file twice), `view()` reuses that scan for did-you-mean instead of walking the roots
again, and a truncated body is labelled instead of silently cut. The plugin's skill loader
memoizes `skillRoots()` per project — it spawned `python3` to locate package data on every
seed/fallback call — folds YAML block scalars (`description: >-`) so imported packs are not
indexed as the literal `>-`, and its reference read now uses a normalized path boundary
(the old `startsWith(base)` accepted a sibling like `skill-evil/`). Agent install writes each
file through a temp + rename, so a crash cannot leave opencode a half-written prompt, and an
unreadable bundled-agent set is refused instead of pruning every `harness-*.md`.

MCP servers stay opencode-owned (`opencode mcp add|list|auth`); `harness mcp list|add|remove|prune`
is the stable surface for agents. `list` reads project + global `opencode.json` directly
(project wins) and prints env/header keys only; `add` delegates to opencode and narrows the
config to 0600 when it carried a value; `remove` edits only the `mcp` value in place, keeping
comments and unrelated keys, with an `opencode.json.bak` first; `prune` removes local entries
whose command no longer resolves (disabled entries kept, `--dry-run` previews). A best-effort
`opencode reload` follows a change (`--no-reload` skips it). `harness agents
list|status|install|uninstall` manages only `harness-*.md` files, `harness skills remove NAME`
deletes one skill inside a store harness already reads, and `harness plugin status` compares
installed bytes with this build. All of it is also one native `manage` tool in-session
(`area: mcp|plugin|agents|skills`), which previews a destructive verb until `confirm: true`.
Every one of these paths is deterministic: no model request, no probe, no worker.

## Secret Broker Wave 2 — `secret_exec`

One native tool, curl only: `secret_exec({ref, argv})`. The `[[hb:…]]` ref must occur exactly
once in argv and must belong to the CURRENT session's vault — the tool reads its execution
context's `sessionID`, never the event or model input. `harness/secrets.py` (CLI: `harness
secret check --json`) is default-deny: exact-host grants in `~/.harness/secret-grants.json`
keyed by env key, a narrow curl option set (no config files, proxies, redirects, writes,
`--resolve`/`--connect-to`, `Host` overrides), http/https only, no userinfo, and host-only
grants bind the scheme's default port. The value is substituted only after an allow; the
approved URL indices are re-parsed for the same origin, then absolute `curl -q` runs with a
stripped env under a 30 s / 64 KiB cap and the output is redacted before it returns.

```bash
cat > ~/.harness/secret-grants.json <<'JSON'
{"GITHUB_TOKEN": ["api.github.com"]}
JSON
chmod 600 ~/.harness/secret-grants.json
```

Subagent sessions do not inherit the parent vault (deny, by design), and a group/world-writable
grants file is refused whole. Config is user-only: `"secrets": {"enabled": true,
"exec_enabled": true}` in `~/.harness/harness.jsonc`; the tool is registered only when both
are on.

## Context-safe memory and token-free management

`memory_recall` no longer re-answers the session. It keeps a per-session record
of asked questions and fact lines it already returned: a repeat (or a narrower
subset of an earlier query) is refused with a one-line note, and a different
query returns only new fact lines. The session "context" hook also hands the
recall state the message history, so a fact whose text already appears in the
session's own messages (an earlier recall, the compaction brief, a file just
read) is filtered out instead of paid for twice. The prompt states the same
rule — if the fact is in the conversation, a worker summary, or a file just
read, use it and skip the recall. This matches opencode v2's own compaction
model: harness enriches the native compaction request rather than keeping a
second memory.

Management is deterministic and costs no model request: `harness mcp prune`
removes local MCP entries whose command no longer resolves (disabled entries
kept, `--dry-run`), `harness agents list|status|install|uninstall` manages only
`harness-*.md`, `harness skills remove NAME` deletes one skill inside a known
store, and `harness plugin status` reports stale/missing bytes. The same
operations are one native `manage` tool in-session (`area: mcp|plugin|agents|
skills`), previewing any destructive verb until `confirm: true`.

## Current state (2026-12-23)

**Native opencode v2.6.7 integration.**
- **Autosync automation.** When `ctx.experimental.automation` exposes `create`,
  `list` and `delete`, `setup` reconciles one plugin-owned project automation
  named `harness-autosync`: trigger `{type: "every", every: "5 minutes"}`, shell
  action running `models sync --auto` then `usage ingest --quiet` from a
  shell-quoted project path, `timeout: "2 minutes"`. Matching and
  user-paused/finished automations stay untouched; only a stale **active**
  harness automation is deleted and recreated. `automations: false` or a failed
  create logs and does not fall back; older hosts keep the once-per-session
  context-hook `kickAutosync` fallback.
- **Goal mode is native.** `/goal <objective> | pause | resume | clear` is
  opencode v2.6.7's own GoalPlugin command; harness neither registers nor
  replaces it. The orchestrator prompt explains how to continue the pipeline
  while goal turns arrive and never claims goal mode without `/goal`.
- **Native background job observation.** `ctx.event.subscribe` on
  `experimental.job.updated` (with an AbortController signal) maps `Job.Info`
  statuses into the `workers` table by `child = childSessionID`; terminal
  events that beat `execute.after` sit in a bounded pending map and apply when
  `workerFinished` sees that child. Older hosts keep the detached
  `ctx.session.wait` race fallback.
- **Shell permission review.** On v2.6.7+, `ctx.permission.hook("evaluate")`
  classifies single simple shell commands through `python3 -P -m harness
  --root <dir> risk check <cmd> --kind shell --json` (5 s budget, bounded
  per-process cache). Only `risk: safe` with `ask: false` upgrades `ask` to
  `allow`; explicit deny never reaches the hook, compound/dangerous/unknown
  commands and classifier failures stay ask.

**Optional Agent-Reach.** The plugin registers a read-only `agent_reach` tool
(`channels`, `version`, `read`, `search`) and `doctor` prints an informational
`agent_reach` line; setup, login and updates stay owner-run. Read-only CLI
verbs are on the shell allowlist and native `websearch`/`webfetch` stay first.
Own docs: `docs/agent-reach.md`.

**Permission map fixes.** Generated agents no longer emit implicit
`read`/`glob`/`grep` allow rules, so opencode's base `*.env -> ask` guard
survives. The safe shell list gained read-only inspection tools, git read
subcommands, unittest/pytest variants and read-only `agent-reach` verbs;
leading `NAME=value` assignments are stripped before the safe check
(`FOO=1 git status`) and the `env` wrapper was removed. `bash_permission_map()`
now emits 319 rules (170 allow, 149 ask).

**CI fix.** `tests/test_scratch.py` no longer asserts that the local-only
`.opencode/temp/artifacts/` directory exists on a fresh checkout; the reap
survival regression still runs on a private temp root. This was the only
failure in the last CI run on `ecc4dc7` (`1 failed, 526 passed, 7 skipped`).

**Release `plugin-v0.19`.** `main` carries this state; tagging triggers
`.github/workflows/release.yml`, which publishes `server.ts`, `harness.ts`
and `tui.tsx` and verifies the asset list and new integration markers. The
plugin assets are byte-identical to the checkout and install via
`harness plugin install --from-release latest`. CI/release workflows use
`actions/checkout@v7` and `actions/setup-python@v7`.

## Current state (2026-09-27)

**Todos have a home again, and it is the harness's.** opencode 2.0.14 ships no todo tool and writes
no `todo` rows, so the sidebar's Todo row could only ever read `0 items`. The plugin now registers
`todowrite`/`todoread` as direct tools, persisting into the harness todo space
(`<project>/.opencode/harness/sessions.db` → `todos`, keyed by the **opencode** session id) — the
same table the sidebar reads and the compaction brief carries, so the plan is one list instead of
three private copies. The compaction brief now carries the still-open items too.

Proven on the real thing, not in a stub: `opencode run "…call todowrite…"` → the model's tool call
landed as rows in that table under the run's session id, and the panel painted them off a live pty
capture:

```
▾ Models               1 used · 6 providers      ▾ Todo                          3 items
    opencode · 75 models                           ● probe the live panel paint
    muse-spark-1.3-cont… · 1 step                  ◐ write todos into the harness …
                                                   ○ confirm the Models row populates
harness · 2 expanded
```

**The panel opens several rows at once.** `open` became a list of row
ids (verified by clicking a real row over the pty: Models and Todo both `▾`, footer `2 expanded`).
A manual expansion sticks until the user collapses it.
When the list is the project's rather than this session's, the value says so (`2 items · project`)
rather than passing off another session's plan as this one's.

**Workers are visible.** A `Workers` row reads the `workers` table out of the same `sessions.db`
— project-wide. The headless spawn pool is retired; live workers are opencode `subagent` children. The value is the live
occupancy (`1 active` / `idle` / `none`), from a `count(*)`, and the details are the newest rows with
their age (`◐ map-auth · running 3m`). It deliberately does not re-derive `stale`: that rule is
`doctor`'s (`budgets.worker_timeout_s` × 2), and a second copy would drift from it.

**Agents keep the plan current.** `AGENTS.md` gained a Todo section (one `in_progress`, tick on
evidence not intent, `todoread` before re-planning) and three bundled skills now say where the list
goes: `planning-and-task-breakdown` writes it with `todowrite`, `incremental-implementation` moves
the box per slice, `using-agent-skills` names the list as the shared plan. Also fixed on the way: that
planning skill still pointed at `.harness/plans/` — a path retired in favour of
`.opencode/harness/plans/`.

**The Window bar is a gauge, not a lifetime odometer — and the orchestrator routes by role.** The
row summed the session's tokens against the context window, so the bar pinned at 100% early in a
session: opencode's own header reads the LAST assistant message (`usage.Output > 0`; a compaction
summary counts output only), and the panel now does the same, while the Tokens row keeps the
lifetime total. And the orchestrator could only spawn opencode's built-in `general` subagent,
because nothing else was registered: `opencode.json` now ships `explore`, `librarian`,
`plan-consultant`, `plan-reviewer`, `code-reviewer`, `test-engineer`, `security-auditor`
(`mode: subagent`, an own prompt each, edit-denied except the test engineer, `task: deny` so depth
stays 1) and the orchestrator prompt routes by `agent` (the retired Python RLM path used to
give each of those kinds its own brief too, instead of one generic worker prompt).

**Models populates now.** The walk was inside the once-per-session slow scan, reading a message
store that is empty until its own `sync()` lands — so `Models` sat at `0 used` for the whole session
unless you changed sessions or ran `/harness-refresh`, and every row claimed `1 step`. It runs on
every load, reports real step counts, falls back to the selected model before anything is sent, and
counts a provider's models from the **model** store (a `Provider.Info` entry has no `models` map, so
`opencode` printed bare).

**CI and release run in seconds, and cannot hang.** The old `opencode-live` job hung for 32 minutes
and was cancelled by hand: the smoke script did a blocking `readline()` on `opencode serve`'s banner,
which never arrives when stdout is not a TTY. It now drains the pipe on a thread, has a boot deadline
(`--boot-timeout`), fails fast with the server's own last output, and the job is push-only with a
6-minute cap. `concurrency` cancels superseded runs. The release workflow no longer runs the test
suite (the tag points at a commit CI already tested) or installs Python at all — it checks the assets
it builds, publishes, and verifies them.

**The sidebar panel reads like part of opencode.** Driving the real TUI (opencode 2.0.11, pty +
terminal emulator) showed the panel frozen on `harness · no session` with every stat at zero and a
`scanning…` that never cleared — while a live probe proved the sidebar slot receives the active
session id and the data was loaded. Two real defects, both fixed and both pinned by tests:

1. **A store write does not repaint the screen.** The slot re-rendered (`rev` 0 → 4, session id,
   14 skills) but nothing told opencode to redraw, so the first all-zero paint stayed. After every
   state write the panel now asks for a repaint (`ctx.renderer.requestRender`, deferred through a
   timer so it cannot re-enter the render that is applying it).
2. **A `full` load could be dropped.** The session id arrives with the first slot render — while the
   setup-time load is still in flight — and the early return there left the session-less snapshot in
   place for good. It is queued now, and every scan is time-boxed, so a store `sync()` blocking on the
   network can no longer strand the panel.

Painted text read back from the live pty stream confirms `Tokens 11.8k · $0.0000`,
`Agents 11 available` and `Window █░░░░░░░ 1%` (the bar always shows a cell for non-zero usage). The
rows use opencode's own geometry and theme keys, with the label left and the value pinned right, and
there is no "Context" row — opencode already renders one, and the duplicate is what made the panel
look like a foreign overlay rather than part of the app.

**Memory works by itself.** Recall was matching a turn as one phrase, so it almost never returned
anything, and nothing wrote facts in the first place. Now every live turn captures its durable
lines (decisions, root causes, blockers, outcomes) into deduped, capped facts plus a progress
note, via the plugin context hook; recall is term-based with an FTS5 pass over transcripts;
credentials are refused at the door. A lesson with two distinct evidence excerpts auto-promotes
into `MEMORY.md` (the author's `/refine` rule with the approval step automated by the evidence).
(The retired headless ledger used to close a plan box on a verified turn; todos are the plan now.)
See `docs/memory.md`.

**Approval means "this is dangerous".** Shell permissions are generated from `harness/risk.py`, so a
grep, a diff or a test run never prompts and `git push`/`rm -rf`/`DROP TABLE`/deploys always do, each
with a reason a human can act on. Generated agent files carry the map (319 rules:
170 allow, 149 ask behind a strict `*: ask` default), and on opencode v2.6.7+
the plugin's permission hook lets simple safe asks skip the prompt. See
`docs/security.md`, `docs/config.md`.

**RLM retired.** Workers used to run in a headless pool sized by `budgets.max_parallel`, reaching a
terminal status on every path (`done|error|timeout|stale`), posting once to a delivered-once
mailbox and writing `workers/<id>/result.md` (verified live and hermetically end to end at the
time). Live sessions route subagents through opencode's native `subagent` tool instead; the `workers`
table and its terminal-state readers remain behind `harness doctor` and the sidebar. See
`docs/rlm.md`.

**Ponytail is bundled and active.** The laziness ladder now lives in `AGENTS.md` (the one instruction
file, which absorbed `SOUL.md` and `CONSTRAINTS.md`) and as three seeded skills: `ponytail`,
`ponytail-review`, `ponytail-audit` (MIT, attributed in `harness/data/skills/NOTICE.md`).

**Dead weight removed this pass:** `reasoning.py` (nothing imported it), the whole `usage` table and
its three helpers plus `orchestrator.classify` (test-only callers), and the config keys nothing read
(`agents`, `tui`, `mcp.max_servers`, `security.allow_remote_sec`, per-category payloads). `categories`
became the validated intent list, so `spawn(category="quickk")` was refused instead of producing
a worker with an unknown kind (the headless spawn path has since been retired).

## Caveats

1. **Live sessions need a model.** When no model resolves, `doctor` reports `ok: false` and
   `resolve_model` returns "missing". Pick a model in the opencode TUI, or set `"model"` in
   `opencode.json` / `HARNESS_MODEL` explicitly.
2. **The todo space is written by the plugin, not by opencode.** With the plugin removed, no tool
   writes it; the rows already there stay readable.
3. **`stale` is computed, never persisted.** The headless `rlm.prune_stale` writer is retired;
   readers (`harness doctor`, the sidebar) derive it from status plus age, so a dead worker reads
   `◐ … · running 42m` rather than a verdict the panel invented.
4. **Hook payloads are runtime facts, not documented types.** Compaction, `execute.after`, context,
   `experimental.job.updated` and `permission.evaluate` payloads were verified on the opencode 2.x
   line (2.0.14 baseline; v2.6.7 integrations in `docs/plugin.md`) and are wrapped in try/catch, so
   a payload change degrades to a no-op instead of a broken turn.
5. **`sessions.db` in a repo is runtime state**, gitignored, under `<project>/.opencode/harness/`.
6. **A live plugin change needs an opencode restart.** `harness plugin install` writes
   `~/.config/opencode/plugins/harness/server.ts` byte-identically to this checkout, but the
   running process keeps the previous module until restart.
7. **`secret_exec` fails closed without grants.** No grants file, an unknown env key, or a
   missing/empty env-key association on the placeholder is a deny, not a prompt.
8. **Committed and pushed.** `main` is pushed to origin with release `plugin-v0.19`; a live plugin
   change still needs an opencode restart.

## Verify

```bash
HARNESS_MOCK=1 python -m pytest -q          # 546 passed (8 skip without bun)
node --test tests/*.test.mjs                # 96 passed
sqlite3 .opencode/harness/sessions.db "select session,status,text from todos order by id desc limit 5"
python -m harness doctor --verbose          # plugin, memory, workers, permission policy
python -m harness memory show               # current MEMORY.md
python -m harness skills list | grep ponytail
```
