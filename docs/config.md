# Config (self-managed)
Layers: defaults < `~/.harness/harness.jsonc` < `.opencode/harness.jsonc`
< env (`HARNESS_MODEL`, a full `provider/model` id). JSONC. Agent-mutable:
model_profile|budgets|categories|skills|memory|mcp|models|pipeline.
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
| `budgets.worker_timeout_s` | retires abandoned `queued`/`running` worker rows (default 600s) |
| `categories` | the documented spawn intents; nothing validates against the list (the agents route by subagent type) |
| `skills.disabled` / `external_dirs` / `create_dir` | skill store behavior |
| `skills.write_approval` | **accepted, not enforced** (kept for config compatibility) |
| `memory.enabled` / `cap_lines` / `max_facts` / `retention_days` | what is remembered and for how long |
| `mcp.servers` | **accepted, not enforced** — MCP servers come from opencode's own config, so no `mcp.*` block is needed (see `docs/mcp.md`) |
| `pipeline` | the per-project stage plan read by the orchestrator at task start: stages, workers, planning triggers, spawn budget (see below) |
| `plugin.scope` | `project` (default: only opted-in projects), `global` (every opencode session) or `off`; `harness init` / `harness plugin enable/disable` write the project layer, and `harness doctor` reports whether the plugin acts here |
| `security.shell_allowlist` | **accepted, not enforced** — the generated permission map comes from `risk.bash_permission_map()` (`harness/risk.py:386`), which never sees the allowlist |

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
narrow the planning triggers and cap the spawn budget.
The agent prompt carries only the defaults, so a project's
`.opencode/harness.jsonc` takes effect on the next task with no agent reinstall
and no session restart. The plan is the same for every session in that project.

Defaults: `triage` is the orchestrator's own call; `plan` runs
`plan-consultant` + `plan-reviewer` only when triage says planning is needed;
`build` runs `general`; `verify` runs `test-engineer`
with `code-reviewer` optional for a named risk; `report` is the orchestrator's
final write-up.

Config names roles bare. The plan resolves each one to the id a dispatch
actually takes — `harness-<role>`, or `general` because opencode provides it —
and exposes that as `dispatch`/`optional_dispatch` on every stage and in the
summary the orchestrator reads (`harness pipeline` prints
`harness-test-engineer`, not `test-engineer`).

The document also carries the effective model (`unresolved` when none is
configured) and its `model_source` (`session`, `models.model`, `HARNESS_MODEL`,
`opencode.json`, `last-session` or `recent`): the one model every worker
inherits. That keeps the plan
complete for the agent and lets the sidebar row change when the owner changes
only the model.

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

`harness plugin install` renders `permission` blocks for every native `harness-*` agent as Markdown from `harness/risk.py`. opencode evaluates those rules for its own tools; the map is strict by default and derived from the same generator as `risk.assess` / `risk_check`:

```yaml
permissions:
  - {action: "edit", resource: "*", effect: "deny"}            # read-only agents only
  - {action: "subagent", resource: "*", effect: "deny"}        # specialists: depth 1
  - {action: "webfetch", resource: "*", effect: "allow"}
  - {action: "external_directory", resource: "*", effect: "ask"}
  - {action: "shell", resource: "*", effect: "ask"}
  - {action: "shell", resource: "ls", effect: "allow"}
  - {action: "shell", resource: "ls *", effect: "allow"}
  - {action: "shell", resource: "git status", effect: "allow"}
  - {action: "shell", resource: "git status *", effect: "allow"}
  - {action: "shell", resource: "rm *", effect: "ask"}
  - {action: "shell", resource: "git push *", effect: "ask"}
```

`bash_permission_map()` starts with a strict `"*": "ask"` catch-all, then adds the safe allowlist and destructive/operator ask rules (last match wins). The allowlist covers read-only inspection (`ls`, `cat`, `head`, `tail`, `wc`, `grep`, `rg`, `nl`, `cut`, `tr`, `diff`, `strings`, `basename`, `dirname`, `readlink`, `realpath`, `sha256sum`, `md5sum`, `ps`, `ss`, `id`, `uname`, `jq`, `cd`, `true`, `false`, `test`, `[`, `command -v`), git reads (`git status|diff|log|show|branch|remote|blame|rev-parse|ls-files|grep|describe|show-ref|rev-list|cat-file`), test/lint runs (`pytest`, `python -m pytest`, `python3 -m pytest`, `python -m unittest`, `pytest`-style project runners, `ruff`, `flake8`, `mypy`, `tsc`, `eslint`, `pyright`), harness read operators (`harness doctor`, `harness plan`, `harness memory search`, `harness skills list`) and read-only `agent-reach` verbs (`channels`, `version`, `read`). No implicit `read`/`glob`/`grep` allow is emitted into agent files: opencode's base policy asks for `.env` reads, and an agent-level allow emitted after it would override that guard. The broad interpreter/wrapper allows (`python`, `python3`, `node`, `bun`, `pnpm`, `env`, `bash`, `sh`) were removed. Leading `NAME=value` env assignments are stripped before the safe check (`FOO=1 git status`), while `env …` remains an ask wrapper. Destructive rules and wrapper/flag/scratch patterns are written last — opencode evaluates patterns last-match-wins — so an unknown command or a form like `git -C . push`, `find . -delete`, `bash -c`, `python -c`, `node -e`, `env …` or `xargs …` asks the owner. `allow_safe=False` drops even the safe allowlist, leaving the strict ask map for every shell command. `security.shell_allowlist` is accepted but not enforced; the generator never reads it.

On opencode v2.6.7+, the plugin also registers `ctx.permission.hook("evaluate")`. For an **ask** on one or more simple single shell commands (no operators, redirects, substitutions or grouping), each command is classified by `python3 -P -m harness --root <dir> risk check <cmd> --kind shell --json` (cached per process, 5 s budget). Only a non-destructive `ask: false` verdict upgrades the decision to `allow` — read-only/test commands and low-risk project-local writes; explicit deny never reaches the hook, compound/destructive/elevated-ask wrapper commands and classifier failures stay ask, and hosts without the API keep the generated map alone.

`deny` floors survive auto-approve by design — `edit: deny` on the read-only agents stays denied instead of becoming a question a "yes" could unlock. `bash` remains an ask-map rather than `deny` so opencode still advertises its `shell` tool (a provider requirement), while the map decides what actually prompts. Only the managed `harness-*.md` files are written; the user's own agent files and `opencode.json` are never modified.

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

## Model (`models`)

You choose ONE model; harness does not route it. Every agent and subagent
inherits the model the **live session is actually running** — the session row
is the only durable record, so a TUI switch wins. With no live session,
`models.model`, `HARNESS_MODEL` and `opencode.json`'s `model` are fallbacks,
followed by the latest opencode root-session model (`last-session`) and the
TUI's `model.json` recent entry (`recent`). No agent file carries a `model:`
line and the orchestrator never passes a `model` field, so a worker cannot
drift to a different model.

```jsonc
{"models": {"model": "anthropic/claude-sonnet-4-5"}}
```

| key | default | meaning |
| --- | --- | --- |
| `model` | `""` | fallback `provider/model` when there is no live session (a session model wins) |
| `sync_ttl_s` | `21600` | how often the local model list may re-sync |
| `usage_days` | `7` | usage-ledger retention window |
| `usage_ledger_cap` | `20000` | maximum usage rows kept |

Commands (nothing spends a request unless it says so):

- `harness models sync [--auto] [--no-registry]` — the ids `opencode models`
  prints plus cost/free metadata from models.dev, cached under `$HARNESS_HOME`.
- `harness models list [--free] [--tier T] [--json]` — tier, price and strengths
  for models an agent could actually use (no-tool and non-coding models are
  filtered out).
- `harness models status [--json]` — counts, sync age, recent models, provider
  usage/quota and warnings. Cached only; it never probes.

A config still carrying a retired router key (`routes`, `pin_agents`,
`council`, `prefer_free`, `fallback_to_verified`, `health_ttl_s`,
`check_timeout_s`, `check_candidates`, `judge_timeout_s` under `models`) keeps
loading: the key is stripped on load so an old file is not an error. Writing one
is refused with "was removed with the model router", so a new config cannot set
a knob nothing reads.

`harness/data/model-tiers.json` carries the curated *shape* patterns (tier,
strengths, `free`) that work offline; cost fills the gap for models no pattern
knows. `harness/data/model-benchmarks.json` layers curated capability evidence
(tier/score/`as_of`) over them for display. Nothing fetches at read time:
refresh by editing the file from its cited sources and bumping `as_of`;
`harness models status` warns once the table is older than 90 days.
