# Agents
Main orchestrates; `spawn(category XOR subagent_type)` — exactly one per call.
Categories are intent labels, never model names: `quick/deep/ultrabrain/visual/
writing/unspecified-low/unspecified-high` (the `categories` config list; a typo is
a refused spawn, not a worker with an unknown kind). Reasoning level and turn
budget come from `budgets`, not from a per-category payload — a knob nothing
reads is not a feature.
Curated read-only: `explore/librarian`; plan-gated: `plan-consultant/
plan-reviewer`; reviewers: `code-reviewer/test-engineer/security-auditor`.
Each role resolves to a model (`harness models route`), and the orchestrator
passes that pin as the `model` field of the `task` call — see *Which model runs
which job* below.

TUI agents mirror this: `orchestrator` (delegates, never writes directly — it
routes through the `task` tool to the subagents `explore`, `librarian`,
`plan-consultant`, `plan-reviewer`, `code-reviewer`, `test-engineer`,
`security-auditor`, and uses opencode's built-in `general` as the builder and
debugger because no specialized writer subagent exists). `ask`/`debug`/`review`
are primaries, `plan` is native — primary agents never pin a model (they run the
session the user selected), while subagents carry no `model:` by default; the
orchestrator passes the routed pin per dispatch. Every subagent carries its own
prompt, none can spawn further subagents (depth 1), and all but `test-engineer`
(which writes tests only) are edit-denied.

Flow: **triage** (is planning needed?) → **plan/council** when yes → **build**
with `general` → **verify** with `test-engineer`/`code-reviewer` → **debug** a
failed gate with `general` at the higher variant → **report** (the orchestrator
writes it). `todowrite` the plan, `todoread` before re-planning, and run
independent tasks in parallel (at most two). The memory layer resumes across
sessions (durable facts plus lessons auto-promoted into
`.opencode/harness/MEMORY.md`), and a turn whose test/lint run came back clean
ticks the next box on its own. Concurrency `budgets.max_parallel` (2), depth 1,
worker timeout 600s. File ownership lease: only the orchestrator merges;
workers return SUMMARY+DIFF (≤4k).

## The orchestrator asks less

Reads, greps, status checks, test runs and fetches need no permission — the
orchestrator just does them. Before anything destructive or irreversible it
calls `risk_check` once and asks a single question naming what cannot be
undone, then never re-asks for that action in the session. A wave is assessed
as a batch (`risk.assess_many`), so a plan needs one question about
its irreversible subset rather than one per step. See `docs/security.md` and
`docs/config.md` (shell permissions are generated from `harness/risk.py`).

Progress records itself: each turn writes a progress fact. (The retired headless
ledger used to close a plan box on a verified turn; todos are the plan now.) See
`docs/memory.md`.

## Which model runs which job

You choose the model; harness chooses the reasoning depth. `models.model` is
the one `provider/model` every worker role runs; leave it empty and the router
uses the model the session already runs on (`HARNESS_MODEL`, else `opencode.json`'
s`model`) — never a different model than the orchestrator.
`models.routes.<role>.variant` selects `low`/`medium`/`high`/`max` for that role
— recon is low, the builder and test engineer medium, planning/review/security
high, the council lead max — and a role can still override the model with
`models.routes.<role>.model`. `harness models route` returns the concrete
`provider/model#variant` pin (`docs/config.md` lists the keys). The legacy tier
router runs per role only when no model is configured anywhere; tier, benchmark
and fallback rules then apply as before.

The pin is checked **before** it is dispatched. It carries the verdict of a
real one-line request through opencode:

- **working** — the last probe answered; safe to dispatch.
- **NOT WORKING** — carries the provider's own reason (quota, auth, no route,
  unknown model/variant). Never dispatch it; report the role blocked. A manual
  pin is not silently replaced by a different model.
- **unchecked** — nothing has proven it either way; probe before dispatching.

opencode's `subagent` tool takes a `model` input (`providerID/modelID#variant`),
so the orchestrator passes the routed pin per dispatch and the host validates
availability and variant. The `model:` in an agent file is only the fallback for
a call that omits it. Free vs paid comes from models.dev cost data (input and
output both 0), not from the model's name; `harness models list --free
--working` is the shortlist, and in auto mode a provider-wide failure (quota,
auth, no route) is recorded once so the next route skips its siblings.

## Which stage uses which worker

Triage is the orchestrator's own call. Planning uses `plan-consultant` +
`plan-reviewer`, and a real design fork uses the `council` — 2-4 reasoning
variants of the chosen model that answer independently and score each other's
anonymized answers. Building and debugging use the built-in `general` (the only
writer available); verification uses `test-engineer` plus at most one static
`code-reviewer`; the orchestrator writes the final report. A small, obvious,
single-file change skips the planning stage.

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
workers, owner model (`models.model`), `plan_when` triggers, council policy and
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
   default); the plan's `council` setting decides whether the variant council
   runs. One `explore` recon pass first only when the repo state is not obvious
   from a single `ls`/`grep`; `explore` and `plan-consultant` are never spawned
   on the same question.
3. **build** — the configured build workers (`general`, the built-in writer, by
   default) with disjoint files, one writer per file.
4. **verify** — the configured verify workers (`test-engineer` by default) run
   the project's **one canonical test command**; an `optional` worker such as
   `code-reviewer` runs at most once for a named risk. If the builder already
   ran the check and reported the exact command and result, reuse that proof.
5. **debug/report** — a failed gate gets one delta fix with a builder at the
   higher variant, then a **delta re-check**: the *same* reviewer closes its own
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
