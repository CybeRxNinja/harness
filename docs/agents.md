# Agents
Main orchestrates and delegates through opencode's native `subagent` tool, whose
only dispatch field is `agent` (one `harness-*` id or the builtin `general`).
`category` is a harness label kept in config and prompts, never a second
argument on the call.
Categories are intent labels, never model names: `quick/deep/ultrabrain/visual/
writing/unspecified-low/unspecified-high` (the `categories` config list; nothing
validates against it — the agents route by subagent type). Reasoning level and
turn budget come from `budgets`, not from a per-category payload — a knob
nothing reads is not a feature.
Curated read-only: `explore/librarian`; plan-gated: `plan-consultant/
plan-reviewer`; reviewers: `code-reviewer/test-engineer/security-auditor`.
Every agent inherits the model the live session runs — the orchestrator never
passes a `model` field. See *Which model runs which job* below.

TUI agents mirror this: `orchestrator` (delegates, never writes directly — it
routes through the `subagent` tool to the agents `explore`, `librarian`,
`plan-consultant`, `plan-reviewer`, `code-reviewer`, `test-engineer`,
`security-auditor`, and uses opencode's built-in `general` as the builder and
debugger because no specialized writer subagent exists). `ask`/`debug`/`review`
are primaries, `plan` is native — no agent file carries a `model:` line, so every
one runs the session model the owner selected. Every subagent carries its own
prompt, none can spawn further subagents (depth 1), and all but `test-engineer`
(which writes tests only) are edit-denied.

Flow: **triage** (is planning needed?) → **plan** when yes → **build**
with `general` → **verify** with `harness-test-engineer`/`harness-code-reviewer` → **debug** a
failed gate with `general` → **report** (the orchestrator writes it). `todowrite` the plan, `todoread` before re-planning, and run
independent tasks in parallel (at most two). The memory layer resumes across
sessions (durable facts plus lessons auto-promoted into
`.opencode/harness/MEMORY.md`), and a turn whose test/lint run came back clean
ticks the next box on its own. Wave width 2 (prompt guidance, not a pool), depth
1 (`task: deny` on every specialist), worker-row timeout 600s
(`budgets.worker_timeout_s`). Subagents run in the background in opencode 2.3+ (v2.6.7 native job events
update the worker rows): the call returns a `sessionID` immediately and the child's SUMMARY arrives as a
`<subagent>` report when it goes idle, so the orchestrator keeps working
instead of polling or waiting. File ownership lease: only the orchestrator merges;
workers return SUMMARY+DIFF (≤4k).

## The orchestrator asks less

Reads, greps, status checks, test runs and fetches need no permission — the
orchestrator just does them. Before anything destructive or irreversible it
calls `risk_check` once and asks a single question naming what cannot be
undone, then never re-asks for that action in the session. A wave is assessed
as a batch (`risk.assess_many`), so a plan needs one question about
its irreversible subset rather than one per step. See `docs/security.md` and
`docs/config.md` (shell permissions are generated from `harness/risk.py`; on
opencode v2.6.7+ the plugin's `permission.hook("evaluate")` also clears simple
safe shell asks with the same classifier). Goal mode is opencode's own native
`/goal <objective> | pause | resume | clear` command — harness neither
registers nor replaces it, and its orchestrator prompt explains how to keep
executing the pipeline while goal continuation arrives.

Progress records itself: each turn writes a progress fact. (The retired headless
ledger used to close a plan box on a verified turn; todos are the plan now.) See
`docs/memory.md`.

## Which model runs which job

You choose one model in opencode; every harness agent and subagent inherits it.
There is no per-role model, reasoning variant, probe, fallback or pin. A TUI
switch wins because the session row is the only durable record of the choice;
with no live session, `models.model`, `HARNESS_MODEL`, `opencode.json`'s
`model`, the latest root-session model (`last-session`) and the TUI's recent
model (`recent`) are fallbacks in that order. `harness models sync` / `status` / `list` describe
what the install can name and what is free — they never route. `harness models
list --free` is the shortlist when the owner wants to pick a free model.

## Which stage uses which worker

Triage is the orchestrator's own call. Planning uses `harness-plan-consultant` +
`plan-reviewer`; an existing plan is reviewed, never duplicated. Building and
debugging use the built-in `general` (the only writer available); verification
uses `test-engineer` plus at most one static `code-reviewer`; the orchestrator
writes the final report. A small, obvious, single-file change skips the
planning stage.

Every worker has one responsibility and one owner. Before spawning, the
orchestrator checks its todo list and the summaries it already holds; work that
is done or in flight is not spawned again, and an existing worker is continued
by `sessionID`. A retry must name what changed — the same failing command, read,
grep or brief is never repeated verbatim, and two failures of the same check
stop the loop and report the blocker.

## Managing agent files

`harness agents` is the token-free surface for the managed `harness-*.md` files
under `~/.config/opencode/agents/` (or the configured opencode dir):

```bash
harness agents list [--json]     # bundled role, mode, installed/missing
harness agents status            # the doctor line, non-zero when stale/missing
harness agents install           # write/refresh every managed file (no model call)
harness agents uninstall         # remove only harness-* files; hand-written agents stay
```

Only files starting with `harness-` are touched, so an owner's own agent is
never listed as managed or deleted. Installing is idempotent and writes through
a temp + rename. A new role is added by editing
`harness/harness-opencode.json` and re-running `harness agents install`; a
pack's agents can be imported with `harness skills add <pack> --agents`.
Skills have the same add/cleanup shape: `harness skills add <pack>`, then
`harness skills remove NAME [--global]` (dry-run available) deletes exactly that
skill directory inside a store harness already reads.

Inside an opencode session the same operations need no shell round-trip: the
`manage` native tool takes `area` (`mcp|plugin|agents|skills`), `action`, optional
`name` and flags, and relays to the CLI. Destructive verbs (`remove`,
`uninstall`, `prune`) preview unless `confirm: true` is passed.

## Fast by construction

What a task costs is decided in the prompts: a lean session once burned its
budget re-reading product files it already held summaries for, booted two
headless browsers in parallel, and scattered scratch into `/tmp`. So the
orchestrator learns what a worker did from its SUMMARY (recon goes to
`explore`) and never opens product files or images itself — inspection is
grep first, then narrow <=200-line windows, and findings arrive as text with
file:line. At most one worker runs a browser or server and it is the
`test-engineer`; `code-reviewer` is static-only. Every spawn prompt requires a
SUMMARY listing each file created/changed with line counts. Scratch lives in
the project's `.opencode/temp/` — never `/tmp` or a system directory — and
that rule is **enforced, not just asked for**: plugin setup and `harness tui`
point `TMPDIR`/`TMP`/`TEMP` at the project, so temp files from the whole
process tree (bun JIT caches, LSP servers, agent-run tools) land there too,
and the plugin's `execute.before` hook rewrites a `/tmp` or `/var/tmp` path a
command hardcodes (env vars cannot reach a typed path), so even that runs
inside the project. The test suite runs with the same confinement (its
scratch is reaped between runs). No worker installs packages or tools (report
the missing tool instead).
Independent workers run in parallel, two per wave. Installs and scratch that
land outside the project prompt for approval (`docs/security.md`).

### Structured pipeline and a right-sized test budget

The next leak was process, not tools: one session burned four skill loads at
once, spawned `explore` and `plan-consultant` to answer the same question, then
turned six line-level fixes into four full-file review passes and three whole
re-verifications. So the orchestrator plans the **whole stage sequence before
the first spawn** and stops at the first stage that proves the task. That
sequence is **per project**: at task start the orchestrator calls the `pipeline`
tool (`harness pipeline --json`), which returns the effective ordered stages,
workers, owner model (the live session model; `models.model` is a fallback), `plan_when` triggers and
`max_spawns` from the nearest `.opencode/harness.jsonc`. The `pipeline --check`
CLI flag verifies the workers against the installed agents. The defaults below
apply when a project sets nothing;
a project can disable a stage, change its workers, narrow the triggers, drop the
optional reviewer or lower the budget without reinstalling agents (see
`docs/config.md`).

1. **triage** — the orchestrator decides whether planning is needed against the
   project's `plan_when` triggers; no spawn.
2. **plan** — when enabled and triage says yes (or the stage is `enabled:
   true`), the configured plan workers (`plan-consultant` + `plan-reviewer` by
   default). One `explore` recon pass first only when the repo state is not obvious
   from a single `ls`/`grep`; `explore` and `plan-consultant` are never spawned
   on the same question.
3. **build** — the configured build workers (`general`, the built-in writer, by
   default) with disjoint files, one writer per file.
4. **verify** — the configured verify workers (`test-engineer` by default) run
   the project's **one canonical test command**; an `optional` worker such as
   `code-reviewer` runs at most once for a named risk. If the builder already
   ran the check and reported the exact command and result, reuse that proof.
5. **debug/report** — a failed gate gets one delta fix with a builder, then a
   **delta re-check**: the *same* reviewer closes its own
   prior findings against the changed hunks (`fixed / still open / regressed`),
   never a fresh full-file audit and never a re-run of a gate that already
   passed. The orchestrator then writes the final report: changed files,
   verified command/result, and anything blocked or not run.

Budget: **`pipeline.max_spawns` (default 8) per task, and only the configured
stages**; past that, stop and report what is blocked. Skills: **at most one,
loaded at the step that needs it** — never a batch at session start (a
small/static task needs no spec or incremental skill at all). Tests: discover
the runner **once**, record its single canonical command in the plan, run it at
most once per wave; with no runner the gate is a parse check plus one structural
script; after a fix run only the check that covers the touched code (one test
node, one calculation); browser/e2e only when the repo ships that tooling *and*
a browser is connected — a worker that reports a tool unavailable is never
re-spawned for the same check, the check is degraded and said so. Verification
cost stays proportional to the change: a three-line edit gets a targeted check,
not a 44-check suite.

Opencode-native machinery comes first — the `lsp` tool for
definitions/references/symbols in an unfamiliar codebase, `grep`/`glob` before
`read`, and `todowrite` (shown in the sidebar) for plans — before harness builds
anything new.
