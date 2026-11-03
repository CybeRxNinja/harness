# Harness — status

`python -m pytest -q` → **449 passed, 8 skipped** (`HARNESS_MOCK=1`, as CI runs it);
`node --test` → **48 passed** across the plugin suites.
The headless CLI path was retired (9 modules + 4 commands deleted; live features run in the
plugin) — history lives in `git log`; this file is current state only.

## What it is

Python core + one stock-opencode v2 plugin (`harness/plugin/{harness.ts,tui.tsx}`). No fork, no
relay, no API keys in harness: models come from your opencode config, and every agent inherits your
default. 2.3k lines across 12 modules, stdlib-only, SQLite for state.

## Model awareness and a usage ledger

`harness models status [--json]` answers, without probing, what is usable now: synced/free/
verified counts, recent-model health, per-provider 24h usage and quota, and warnings (stale
sync, last error, failed recents, exhausted provider). `models sync --auto` runs at most once
per 6h — or when recents changed / the last sync failed — under an flock, and never erases the
last good list when `opencode models` fails. A provider is skipped only when its published free
window is spent and another candidate has room; if every candidate is spent, the row says so
instead of routing into a 429. `provider.no-route`/`not-found` now retire only that model, never
the whole gateway, and `check_roles` keeps probing until the role's WANTED tier is verified
(previously a verified mid stopped the walk and `deep` answered mid forever).

Usage is ingested from opencode's `session_message` rows into `~/.harness/usage.jsonl` (mode
0600): id, time, session/agent/provider/model/variant, token counts and cost — never prompt or
message text. `harness usage ingest|report|quota` reads it, and every `models route` row carries
`provider`/`quota`/`quota_note`. Limits live in `harness/data/provider-limits.json` with source
and date; unknown providers get no invented numeric limit. The plugin fires one best-effort
sync+ingest on the first `context` hook per session and ingests before `models_route` answers.

## Model routing — one owner-chosen model, a reasoning variant per role

`models.model` is the one `provider/model` the owner chose; when it is empty the router uses the one the session already runs on (`HARNESS_MODEL`, else `opencode.json`'s `model`), so a worker never runs a different model than the orchestrator. `models.routes.<role>.variant`
selects `low`/`medium`/`high`/`max` for that role, so `harness models route` returns the same
model with a different reasoning depth per job (explore low, general/test medium, plan/review/
security high, panel-lead max). An explicit `models.routes.<role>.model` still overrides the
model, and `route()` no longer drops it through the tier envelope: the old bug silently
unpinned a strong model pinned to a cheap role. A manual pin that fails its probe is returned
with `health: "failed"` and its reason — never replaced. The legacy tier router picks per role
only when no model is configured anywhere.

## Model council — variants of the owner's model, cross-checked

`harness models council --topic T` seats 2-4 **reasoning variants of that model**
(`panel-lead` max, `panel-peer` high, `panel-skeptic` medium, `panel-edge` low by default) and
profiles every seat with tier, strengths, release date, context, health and a win/loss record.
The orchestrator asks every seat the same question independently, passes the answers back as
`answers`, and each seat scores the other seats' anonymized text in one score-only request
(its own omitted, so self-voting is impossible). The tool refuses self-votes and unknown
voters. There is no retirement or collusion rule on a fixed-model roster: a failed variant is
reported, never swapped for a different model. History is keyed by `role|pin` and survives
rebuilds (`.opencode/harness/council/<topic>.json`).

Each round records a **verdict** (`round`, `role`, `pin`, `wins`, `ballots`, `voters`) — the
seat the most ballots named — so the next stage acts on the decision instead of replaying the
debate; a round where fewer than two seats voted is warned as one voice. Votes also feed the
cross-topic per-pin ledger (`~/.harness/model-standing.json`, written by
`models.record_standing`), which auto-mode routing still reads as two conservative bands and
`models route`/`models_route` print as `council Wn/Ln`. Manual pins ignore the ledger, because
the owner chose the model.

Profiles come from the synced model cache: `_fetch_registry` now keeps `release_date`,
`knowledge` and `status`, `classify` merges name evidence (`-vl-`/`mini`) into curated
strengths without disturbing the curated order, exposes `released`/`deprecated`, deprecated
models are excluded from the pool, and release date breaks ties only after health, tier,
free/paid, role fit, benchmark grade, council standing and recent-gateway use — newer never
overrides a verified capability match, and cost/context follow it.
`models_route` (and `models route`) print every pin's strengths and release date, so the
orchestrator can match a model's strong points to the job without opening JSON. In auto mode,
a new panel seat is probed before it is accepted; a failed probe re-seats it, and a stale
failed probe (any variant) is disqualified from a new pick.

## Per-project pipeline stages

The orchestrator prompt no longer hard-codes one process. At task start it reads the `pipeline`
tool (`harness pipeline --json`), which resolves the effective plan from the nearest
`.opencode/harness.jsonc`: the five semantic stages (triage, plan, build, verify, report) in
order, each stage's `enabled`/`workers`/`optional`/`note`, the `plan_when` triggers, the plan
stage's `council` policy and `max_spawns`. A project can disable a stage, swap its workers,
narrow the planning triggers or lower the budget; partial overrides deep-merge with the
defaults, unknown stage ids/fields/triggers are refused, and the change takes effect on the next task without reinstalling the agents. The prompt keeps the defaults as a fallback for
clients where the tool is unavailable. The document also carries the effective model and its
source (`models.model`, `HARNESS_MODEL`, `opencode.json`, or `auto (tier router)`), so the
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

MCP servers stay opencode-owned (`opencode mcp add|list|auth`); `harness mcp list|add|remove`
is the stable surface for agents. `list` reads project + global `opencode.json` directly
(project wins) and prints env/header keys only; `add` delegates to opencode and narrows the
config to 0600 when it carried a value; `remove` edits only the `mcp` value in place, keeping
comments and unrelated keys, with an `opencode.json.bak` first. A best-effort `opencode
reload` follows a change (`--no-reload` skips it).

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

**The panel opens several rows at once, and the Todo row opens itself.** `open` became a list of row
ids (verified by clicking a real row over the pty: Models and Todo both `▾`, footer `2 expanded`).
The Todo row auto-expands whenever its list appears or changes; a manual collapse sticks until then.
When the list is the project's rather than this session's, the value says so (`2 items · project`)
rather than passing off another session's plan as this one's.

**Workers are visible.** A `Workers` row reads the `workers` table out of the same `sessions.db`
— project-wide. The headless spawn pool is retired; live workers are opencode `task` children. The value is the live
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
stays 1) and the orchestrator prompt routes by `subagent_type` (the retired Python RLM path used to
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
with a reason a human can act on. Applied to the live
`~/.config/opencode/opencode.json` (94 ask rules behind a permissive default). See
`docs/security.md`, `docs/config.md`.

**RLM retired.** Workers used to run in a headless pool sized by `budgets.max_parallel`, reaching a
terminal status on every path (`done|error|timeout|stale`), posting once to a delivered-once
mailbox and writing `workers/<id>/result.md` (verified live and hermetically end to end at the
time). Live sessions route subagents through opencode's native `task` tool instead; the `workers`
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

1. **Live sessions need a model.** `opencode.json` on this machine has no `model` key, so
   `resolve_model` reports "missing" and `doctor` exits non-zero. Models are picked in the opencode
   TUI, or set `"model"` / `HARNESS_MODEL` explicitly.
2. **The todo space is written by the plugin, not by opencode.** With the plugin removed, no tool
   writes it; the rows already there stay readable.
3. **`stale` is computed, never persisted.** The headless `rlm.prune_stale` writer is retired;
   readers (`harness doctor`, the sidebar) derive it from status plus age, so a dead worker reads
   `◐ … · running 42m` rather than a verdict the panel invented.
4. **Hook payloads are runtime facts, not documented types.** Compaction and `execute.after` payloads
   were verified against opencode 2.0.14 and are wrapped in try/catch, so a payload change degrades
   to a no-op instead of a broken turn.
5. **`sessions.db` in a repo is runtime state**, gitignored, under `<project>/.opencode/harness/`.
6. **A live plugin change needs an opencode restart.** `harness plugin install` writes
   `~/.config/opencode/plugins/harness/server.ts` byte-identically to this checkout, but the
   running process keeps the previous module until restart.
7. **`secret_exec` fails closed without grants.** No grants file, an unknown env key, or a
   missing/empty env-key association on the placeholder is a deny, not a prompt.
8. **Nothing here is pushed.** The working tree on top of the last commit is uncommitted.

## Verify

```bash
HARNESS_MOCK=1 python -m pytest -q          # 170
sqlite3 .opencode/harness/sessions.db "select session,status,text from todos order by id desc limit 5"
python -m harness doctor --verbose          # plugin, memory, workers, permission policy
python -m harness memory show               # current MEMORY.md
python -m harness skills list | grep ponytail
```
