[![ci](https://github.com/CybeRxNinja/harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/CybeRxNinja/harness/actions/workflows/ci.yml)
[![release](https://github.com/CybeRxNinja/harness/actions/workflows/release.yml/badge.svg)](https://github.com/CybeRxNinja/harness/releases)
[![tests](https://img.shields.io/badge/tests-546%20passing-brightgreen)](.github/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![release](https://img.shields.io/github/v/tag/CybeRxNinja/harness?filter=plugin-v*&label=plugin)](https://github.com/CybeRxNinja/harness/releases/latest)

# Harness — a plugin for opencode, not a fork

Harness turns **stock opencode** into a harness-style agent: an orchestrator that
delegates, plans, and verifies — plus durable memory, evidence-gated lessons,
risk-based permissions, a bundled skill library, and a native stats sidebar.
One plugin directory, two entrypoints, **no fork, no relay, no custom binary,
no API keys**: models always come from *your* opencode config. Harness runs
every agent on the one model the live session is actually running — read from
opencode, so a TUI model switch wins; `models.model` and `opencode.json` are
fallbacks. There is no per-role routing, pin, variant or probe.

```
you ──> stock opencode ──> harness plugin (server.ts + tui.tsx)
                                ├─ native tools: skills_list / skill_view / memory_recall / models_status / pipeline / risk_check / secret_exec / agent_reach / manage / todowrite / todoread
                                ├─ compaction hook → durable memory and open todos survive summarization
                                ├─ orchestrator agent + native subagent workers, todos
                                └─ sidebar panel: Window · Tokens · Models · Pipeline · Todo · Workers · Skills · Agents · Memory
```

Potato-PC safe: stdlib-only Python core, SQLite state, <150 MB idle, at most
2 parallel workers per wave (orchestrator discipline).

## Proof of work

Everything below is verified in CI (`ci.yml` gates on `HARNESS_MOCK=1 pytest`)
and re-runnable locally (the former live smoke is removed):

| claim | proof |
| --- | --- |
| plugin loads and activates on stock opencode | formerly proven by a live smoke booting `opencode serve` and asserting `status == "active"` → `SMOKE OK` |
| TUI half is real (panel, chip, commands) | the smoke asserted `features.tui` — set only when a `tui.tsx` entrypoint is present |
| 19 bundled skills seeded into opencode's skill store | `tests/test_plugin.py` pins seeding, idempotence, live-list fallback and inactive-project behavior; the former live smoke counted them against a real server |
| plugin is visible in the Plugins panel | the TUI panel filters on `features.tui`; the directory install ships both entrypoints |
| memory remembers without being asked | `tests/test_memory_auto.py`: durable facts + progress capture; 2-evidence lessons auto-promote to `.opencode/harness/MEMORY.md`; credentials refused (live sessions capture via the plugin context hook) |
| dangerous commands ask, safe ones don't | `tests/test_risk.py`: 319 shell rules generated from `harness/risk.py` (149 ask, 170 allow; `git push`, `rm -rf`, `DROP TABLE`, deploys always ask) — safe reads, diffs, fetches and tests never prompt; the v2.6.7 permission hook lets simple safe commands outside the allowlist skip the prompt while compound/dangerous/unknown stay ask |
| worker rows reach a terminal state | `tests/test_rlm.py`: `is_terminal` / `worker_timeout` readers behind `harness doctor` (live routing is opencode's native `subagent` tool) |
| entrypoints never break a boot | `tests/test_plugin.py` transpiles both files with `Bun.Transpiler`; bad `setup()` returns are pinned by tests |
| the model's plan lands in the harness todo space | verified on a real server: `opencode run "…call todowrite…"` → rows landed in `<project>/.opencode/harness/sessions.db` under the run's session id, painted by the panel off a real pty capture |
| 546 tests pass (8 skip without bun), no third-party deps | `HARNESS_MOCK=1 python -m pytest -q` (CI runs the same command on Python 3.11) |
| the bun-gated half runs too | with `bun` on PATH the suite runs the plugin's real activation/feature matrix instead of skipping those 8 tests; without bun they skip, nothing fails (96 `node --test` contract checks also pass) |

Latest release: **[`plugin-v0.19`](https://github.com/CybeRxNinja/harness/releases/tag/plugin-v0.19)**
— release assets (`server.ts`, `harness.ts`, `tui.tsx`) are byte-identical to the
checkout, and `harness plugin install --from-release latest` was verified on
`plugin-v0.19` (`harness doctor` clean). The `--from-release` path was first
verified end-to-end on `plugin-v0.11`.

## What the plugin does

Installed into `~/.config/opencode/plugins/harness/` and auto-loaded by
opencode v2:

- **Skills** — 19 bundled skills seeded into opencode's skill store
  (`ctx.skill.transform`): build ladder (incl. **ponytail**, MIT), review,
  audit, spec-driven development, security, and more.
- **Native tools** — `skills_list`, `skill_view`, `memory_recall`,
  `models_status`, `pipeline`, `risk_check`, `secret_exec`, `agent_reach`,
  `manage`, `todowrite`/`todoread` registered through
  `ctx.tool.transform` (no
  MCP hop): `todowrite`/`todoread` are the plan tools opencode keeps opt-in
  behind `experimental.todo`, backed by the harness todo space
  (`<project>/.opencode/harness/sessions.db` → `todos`) — the same list the
  sidebar reads and the compaction brief carries. Background subagents are
  native in opencode 2.3+, so harness no longer ships a `wait` tool. `AGENTS.md`
  and three bundled
  skills (`planning-and-task-breakdown`, `incremental-implementation`,
  `using-agent-skills`) tell the agents to keep it current on evidence.
- **Memory** — on compaction (`ctx.session.hook("compaction")`) a recalled
  FTS5 brief is appended to the summarization request, so decisions and root
  causes survive a condensed transcript; oversized tool outputs are condensed
  in place (`ctx.tool.hook("execute.after")`). `memory_recall` is session-scoped:
  a repeated question is refused and a fact whose text already appears in this
  session's messages is not returned again.
- **Agents** — `harness-orchestrator/harness-ask/harness-debug/harness-review/harness-plan`
  plus the specialized subagents (`harness-quick`, `harness-deep`, `harness-explore`, `harness-librarian`,
  `harness-plan-consultant`, `harness-plan-reviewer`, `harness-code-reviewer`,
  `harness-test-engineer`, `harness-security-auditor`) as native Markdown files:
  no `opencode.json` merge and no `model:` line; every agent inherits the
  session model and the orchestrator uses the built-in `general` as the
  writer/debugger.
- **One model, inherited** — `models_status` reports what the session and the
  install can use; `models sync` keeps the local list. No model is chosen for a
  role, and no worker is dispatched with a `model` field.
- **Per-project pipeline** — `pipeline` reads the effective
  triage/plan/build/verify/report plan from the nearest
  `.opencode/harness.jsonc` (stages, workers, the owner model, planning
  triggers, spawn budget). The orchestrator follows it at task
  start, so a project can change its own process without reinstalling agents;
  `harness pipeline --check` refuses a plan naming an agent that is not
  installed.
- **Risk-gated shell policy** — opencode permissions generated from
  `harness/risk.py`, so the model's advice and the host's enforcement are the
  same object: reads/fetches/tests run free, destructive commands ask with a
  reason. On v2.6.7+ the plugin's `permission.hook("evaluate")` also clears
  simple safe shell asks (including env-prefixed forms such as `FOO=1 git
  status`) with the same classifier; denials, compound commands and classifier
  failures stay refused or ask.
- **Native opencode v2.6.7 integration** — one project automation
  `harness-autosync` (`models sync --auto` + `usage ingest --quiet` every 5
  minutes) when `ctx.experimental.automation` is available; native
  `experimental.job.updated` events update the Workers rows; `/goal` is
  opencode's own built-in command, never a harness tool; older 2.x hosts keep
  the context-hook and `session.wait` fallbacks.
- **Optional Agent-Reach** — read-only `agent_reach` tool + read-only CLI
  verbs on the shell allowlist and a `doctor` hint; setup/login stay
  owner-run (`docs/agent-reach.md`).
- **Sidebar panel** (`tui.tsx`) — opencode's own row grammar and theme keys:
  Window (last-message context gauge), Tokens (+$), Models (provider + model + steps),
  Pipeline (the effective stage plan + owner model), Todo
  (click to expand), Workers (live `subagent` children: occupancy
  plus the newest rows with age), Files, Skills, Agents, Memory; several rows
  can be expanded at once;
  footer chip `harness · 9.6k tok · $0.00` toggles it. Details and the loader/TUI
  traps this survives: `harness/plugin/README.md`.

## Install

```bash
# one shot (installs the CLI + plugin into stock opencode)
curl -fsSL https://raw.githubusercontent.com/CybeRxNinja/harness/main/install.sh | bash

# or from a checkout
pip install -e .
python -m harness setup            # seed skills, verify model + opencode binary
python -m harness plugin install   # -> plugins/harness/{server.ts,tui.tsx} + agents/harness-*.md
opencode                           # launch stock opencode, or: harness tui
```

Set `"model"` in `opencode.json` first (e.g. `"anthropic/claude-sonnet-4-5"`);
`harness doctor` shows what resolved (it errors when no model is configured).

No-release shortcut — the plugin files are self-contained:

```bash
harness plugin install --from-release latest   # fetch server.ts + tui.tsx from GitHub releases
```

## Install (for agents)

An agent asked to install the plugin should follow [`docs/install-for-agents.md`](docs/install-for-agents.md): preconditions, ordered install, the exact `harness doctor` lines that mean healthy, and a failure branch per symptom.

## What lives where

```
<project>/.opencode/harness/   sessions.db (facts, todos, workers),
                               MEMORY.md, STATUS.md, backups  (local state,
                               never committed)
~/.config/opencode/            user config dir, including native agents/harness-* and plugins/harness
~/.harness/                    global skills, user config
```

## CLI (installer, doctor, and kept operators)

The Python side is what installs and inspects the plugin. The retired headless
brain (`harness chat`, `plan`, `checkpoint`) is gone (the stubs exit 2): live
sessions run inside opencode, where the plugin provides the same features
natively (background subagents, compaction brief, context memory). MCP servers
stay opencode-owned; harness wraps list/add/remove/prune for agents and scripts:

```
harness tui                  # config + plugin, then launch stock opencode
harness plugin install|status|uninstall|path
harness agents list|status|install|uninstall   # only harness-*.md files
harness doctor [--verbose]   # plugin, memory, workers, permission policy
harness skills list|view|add|remove|pending|approve|reject
harness memory search|save|refine|show|prune
harness mcp list|add|remove|prune   # project/opencode.json (+ --global)
harness models list|sync|status
harness replay [session.md …]    # calls/turn, repeats, 0% condensations, redactions
harness config get|set|show [--scope user|project]
```

## Repo layout

```
harness/plugin/     the plugin: server + TUI entrypoints (harness.ts, tui.tsx) — the product
harness/            cli, memory, risk, rlm (worker-state readers), store, doctor, ...
harness/data/skills bundled skills (19, incl. ponytail — MIT, see NOTICE.md)
docs/               one page per feature (start at docs/quickstart.md, docs/plugin.md)
.github/workflows/  ci.yml (tests) · release.yml (plugin-v* → assets)
```

## Docs

`docs/quickstart.md` · `docs/install-for-agents.md` · `docs/plugin.md` ·
`docs/tui.md` · `docs/memory.md` · `docs/rlm.md` · `docs/security.md` ·
`docs/config.md` · `docs/skills.md` · `docs/agents.md` · `docs/agent-reach.md` ·
`docs/mcp.md` · `docs/compression.md` ·
`AGENTS.md` (build discipline) · `.opencode/harness/MEMORY.md` (per-project
auto-promoted lessons — local state, not a doc)

## License

MIT — bundled ponytail skills keep their upstream notice in
`harness/data/skills/NOTICE.md`.
