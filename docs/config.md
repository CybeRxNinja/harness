# Config (self-managed)
Layers: defaults < `~/.harness/harness.jsonc` < `.opencode/harness.jsonc`
< env (`HARNESS_MODEL`, a full `provider/model` id). JSONC. Agent-mutable:
model_profile|budgets|categories|skills|memory|mcp|compress|models|pipeline.
Denied: secrets|token|trusted_project_dirs|mcp_env_allowlist|security (+ any
api_key path — models live in opencode, never here; there is no `router`).

Every key in the defaults is type-validated on load. Some are read by nothing;
those are marked **accepted, not enforced**. The full surface:

| key | effect |
|---|---|
| `model_profile` | only a `provider/model` id does anything (the `HARNESS_MODEL` path); every agent otherwise inherits your opencode default |
| `budgets.max_turns` / `max_tokens` / `max_cost_usd` | **accepted, not enforced** (type-checked only; enforcement would live in `harness/rlm.py`, a read-only stub) |
| `budgets.max_parallel` | **accepted, not enforced** — same stub |
| `budgets.max_depth` | **accepted, not enforced** — same stub |
| `budgets.worker_timeout_s` | a worker's backend call bound (default 600) |
| `categories` | the valid `spawn` intents; rlm.spawn refuses anything else |
| `compress.enabled` / `threshold` / `intensity` | **accepted, not enforced** — condensing is a fixed 4000-char threshold (`harness/plugin/harness.ts:37`) |
| `skills.write_approval` / `disabled` / `external_dirs` / `create_dir` | skill store behavior |
| `memory.enabled` / `cap_lines` / `max_facts` / `retention_days` | what is remembered and for how long |
| `mcp.servers` | **accepted, not enforced** — MCP servers come from opencode's own config, so no `mcp.*` block is needed (see `docs/mcp.md`) |
| `pipeline` | the per-project stage plan read by the orchestrator at task start: stages, workers, planning triggers, council policy, spawn budget (see below) |
| `security.shell_allowlist` | **accepted, not enforced** — the generated permission map comes from `risk.bash_permission_map()` (`harness/risk.py:346`), which never sees the allowlist |

`categories` is a **list** (the legacy `{"quick": {"reasoning": …}}` dict still loads, its keys are
used as the intent list).

`config get/set/show --scope user|project`: validate → diff preview → backup
(`.opencode/harness/backups/`) → atomic write → re-validate. The backup is a
pre-write copy for humans; a corrupt file raises, it does not boot from it.

`lsp: true` in opencode's own config turns on opencode's **built-in language
servers** (typescript, pyright, gopls, clangd, …) which spawn per project as
their files open — harness never installs a server itself.
`harness tui` additionally exports
`OPENCODE_EXPERIMENTAL_LSP_TOOL=true` before exec'ing opencode so agents keep
the `lsp` tool (definitions / references / symbols) on builds that gate it
behind that flag; on 2.0.x the tool ships ungated and the variable is inert.
Workers are told to prefer it over grep-spaghetti when writing code in an
unfamiliar codebase, and `harness doctor` reports the effective state as
`lsp: enabled / overridden / disabled / unset`.

## Pipeline stages (`pipeline`)

The orchestrator reads the effective plan for the **current project** at the start
of every task: the plugin's `pipeline` tool, or `harness pipeline --json` from a
shell. The five stages are semantic and always ordered — `triage`, `plan`,
`build`, `verify`, `report` — but a project may disable one, choose its workers,
narrow the planning triggers, set the council policy and cap the spawn budget.
The agent prompt carries only the defaults, so a project's
`.opencode/harness.jsonc` takes effect on the next task with no agent reinstall
and no session restart. The plan is the same for every session in that project.

Defaults: `triage` is the orchestrator's own call; `plan` runs
`plan-consultant` + `plan-reviewer` only when triage says planning is needed,
with `council: auto`; `build` runs `general`; `verify` runs `test-engineer`
with `code-reviewer` optional for a named risk; `report` is the orchestrator's
final write-up.

The document also carries the effective model (`auto (tier router)` when none is
configured) and its `model_source` (`models.model`, `HARNESS_MODEL` or
`opencode.json`): the
single model every worker role runs at its own reasoning variant. That keeps the
plan complete for the agent and lets the sidebar row change when the owner
changes only the model.

```jsonc
{
  "pipeline": {
    "stages": {
      "plan":   {"enabled": false},              // no planning stage here
      "build":  {"workers": ["general"], "note": "keep the diff under 100 lines"},
      "verify": {"workers": ["test-engineer"], "optional": []}  // no reviewer
    },
    "plan_when": ["multi_file", "security"],
    "max_spawns": 4
  }
}
```

| key | default | meaning |
| --- | --- | --- |
| `stages.<id>.enabled` | `true` | run the stage. `plan` also accepts `"auto"` (default: triage decides) and `false` |
| `stages.<id>.workers` | stage-specific | roles to spawn. `triage`/`report` must be empty; `plan`, `build` and `verify` need at least one |
| `stages.<id>.optional` | `["code-reviewer"]` on verify | additional workers used at most once, only for a named concrete risk |
| `stages.plan.council` | `"auto"` | `true` always uses the variant council, `"auto"` only for a real design fork, `false` never |
| `stages.<id>.note` | `""` | ≤500 chars, binding instruction shown by the `pipeline` tool |
| `plan_when` | all five triggers | triage triggers: `multi_file`, `ambiguous`, `interface`, `security`, `hard_to_undo`; an empty list never plans automatically |
| `max_spawns` | `8` | the task's spawn cap, 1-50 |

An unknown stage id, field, trigger or value is refused by `harness config set`
and reported by `harness pipeline` rather than silently ignored. A partial
project override inherits every key it does not name, so `{"plan": {"enabled":
false}}` disables planning without restating the other stages.

`harness pipeline --check` validates every `workers`/`optional` role in the
plan against the agents this install can actually spawn: the `harness-<role>.md`
files in opencode's agents dir plus its builtins (`general`, `build`, `plan`).
A disabled stage is checked too, and a missing role exits 1 with the install
command, so a typo or a stale install fails at the plan, not mid-task.

```bash
harness pipeline                         # the effective plan + its source
harness pipeline --json                  # same document the agent tool reads
harness pipeline --check                 # every worker role installed?
harness config set pipeline.stages.plan.enabled false --scope project
harness config set pipeline.max_spawns 4 --scope project
```

## Shell permissions are generated, not shipped

`harness.plugin install` renders `permission.bash`/shell permissions for every native `harness-*` agent from `harness/risk.py`, so the policy the model is told about and the rule opencode enforces are derived from the same generator:

```yaml
permissions:
  - {action: "read", resource: "*", effect: "allow"}
  - {action: "glob", resource: "*", effect: "allow"}
  - {action: "grep", resource: "*", effect: "allow"}
  - {action: "webfetch", resource: "*", effect: "allow"}
  - {action: "websearch", resource: "*", effect: "allow"}
  - {action: "subagent", resource: "*", effect: "allow"}
  - {action: "external_directory", resource: "*", effect: "ask"}
  - {action: "shell", resource: "*", effect: "allow"}
  - {action: "shell", resource: "rm *", effect: "ask"}
  - {action: "shell", resource: "git push *", effect: "ask"}
```

A blanket `"ask"` prompted about a grep exactly as loudly as about
`git push --force`, which trains the owner to approve reflexively and makes the
prompt meaningless. The generated map is permissive by default and asks **only**
for the destructive/irreversible set (deletes, `git push`/`reset --hard`,
`sudo`, publishes, deploys, `terraform apply`, `DROP TABLE`, remote-script
pipes, config writes). opencode evaluates patterns
last-match-wins, so the catch-all is written first and the asks after it, in
both a bare and an argument form (`rm` and `rm *`).

`deny` floors survive auto-approve by design — `edit: deny` on the read-only
agents stays denied instead of becoming a question a "yes" could unlock. A
permission object you wrote yourself is never replaced; only a bare string (a
former harness default) is regenerated, and the migration says so on stderr.

Ask the classifier directly instead of guessing:

```python
from harness import risk
risk.assess("git push --force", "auto", "", root)   # {risk, irreversible, ask, reason, rule}
risk.assess_many(["read a.py", "rm -rf x"], root)   # plan-wide verdict
```

It returns `{risk, irreversible, ask, reason, rule}` for one action, or a
plan-wide verdict (`assess_many`) naming the irreversible subset. The classifier
is read-only by design (it never acts): classifying an
action is read-only, and without it the only thing a read-only agent can do
about an unfamiliar command is ask the human.

## Model routing (`models`)

You choose the model; harness chooses only the reasoning depth. Set
`models.model` once and every worker role runs that same `provider/model`, with
its own `variant` (`#low`, `#medium`, `#high`, `#max`). A role may still
override the model with `models.routes.<role>.model`; an explicit pin is never
dropped by a tier rule and is never silently replaced by a different model.

With `models.model` empty the model is the one the session already runs on:
`HARNESS_MODEL` if set, otherwise the `model` key in `opencode.json`. So the
orchestrator and its workers share one model, and only the reasoning depth
varies per role. The legacy tier router picks per role only when no model is
configured anywhere.

```jsonc
{"models": {
  "model": "anthropic/claude-sonnet-4-5",
  "routes": {
    "explore":         {"variant": "low"},
    "general":         {"variant": "medium"},
    "test-engineer":   {"variant": "medium"},
    "plan-consultant": {"variant": "high"},
    "panel-lead":      {"variant": "max"}
  }
}}
```

| key | default | meaning |
| --- | --- | --- |
| `model` | `""` | the one `provider/model` you chose; every role runs it at its variant. Empty = the model the session runs on (`HARNESS_MODEL`, else `opencode.json`), and the legacy tier router only when that is empty too |
| `prefer_free` | `true` | auto mode: cheap work takes a free model first |
| `pin_agents` | `false` | opt-in: subagent files get `model:` at install time (normally the orchestrator passes the pin per dispatch) |
| `fallback_to_verified` | `true` | auto mode: a role whose tier has only failed probes is downgraded to a verified model, with a note saying so |
| `health_ttl_s` | `1800` | how long a probe verdict is trusted |
| `check_timeout_s` | `90` | per-probe timeout |
| `check_candidates` | `3` | auto mode: probes per round, at most one candidate per tier |
| `judge_timeout_s` | `120` | per-seat timeout for a council blind judge pass |
| `council.size` | `3` | council seats, 2-4; each seat is a different reasoning variant of `model` |
| `routes` | variant per role | the reasoning level + optional model override per role |

`harness config set models.model anthropic/claude-sonnet-4-5 --scope user`
persists the choice. `harness models route` then returns the same model at each
role's variant, and `models_route` in the plugin passes it as the subagent
`model` field. A pin whose probe failed is still returned with
`health: "failed"` — the owner's choice is reported, never quietly replaced.

Commands (nothing spends a request unless it says so):

- `harness models sync` — the ids `opencode models` prints plus cost/free/
  variant metadata from models.dev, cached under `$HARNESS_HOME`.
- `harness models list [--free] [--working] [--tier T] [--json]` — tier, price
  and the last probe verdict (`works` / `FAILS` / `provider down` / `-`).
- `harness models route [--roles R...] [--check] [--json]` — the dispatch table.
  `--check` probes anything stale with a real one-line request and re-ranks;
  exits 1 when a role has no working model.
- `harness models check [--roles R...] [--dry-run]` — probe and record only.

Health lives in `$HARNESS_HOME/models-health.json`. In auto mode, only failures
that describe the ACCOUNT behind a gateway retire its siblings: `provider.auth`
/ `provider.unauthorized` retire every model it serves, while a quota failure is
recorded with a `scope` — a paid model out of credits (kilo's own message:
"add credits, or switch to a free model") leaves that gateway's free models in
play, and vice versa. A single-model failure (`provider.no-route`,
`provider.invalid-request`, an HTTP 400) retires nothing but the pin it came
from. A failed probe also knocks out the model's weight family for the rest of
the round, so the next candidate is different weights on a different gateway
instead of a twin that would fail identically, and `route`'s fallback is picked
from another provider for the same reason. None of that substitution applies to
a manual pin: the owner chose it, so a failure is reported as `NOT WORKING`
with the provider's reason.

`harness/data/model-tiers.json` carries the curated *shape* patterns (tier,
strengths, `free`) that work offline; cost fills the gap for models no pattern
knows. `harness/data/model-benchmarks.json` layers curated capability evidence
over them: an `as_of` date, a per-family `score` (0-100, from the benchmark
sites named in each entry's `source`) and a `tier` where the sites contradict
the pattern. Inside a tier the order is free first (when `prefer_free`), then
role fit, then the score, then a gateway the last day's usage ledger shows as
proven (an equal model on a gateway nobody called is not the safer pick —
models.dev dates differ per gateway), then the newest release — cost and context
break what is left, so a June model no longer outranks an October one by name
alone.
Nothing fetches at route time: refresh by editing the file from its cited
sources and bumping `as_of`; `harness models status` warns once the table is
older than 90 days. Those tier/benchmark rules drive auto mode only. The
`council` seats the same `models.model` at 2-4 reasoning variants and
cross-checks the answers blindly; `harness models panel` remains the separate
distinct-upstream decision bundle and probes the seats a rebuild would keep.
