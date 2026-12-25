# Plugin (install to opencode)
Harness ships as a single stock-opencode v2 **server plugin**, not a fork.
Installing it gives your opencode sessions built-in skills, native
skills/memory tools, and memory that survives session compaction. There is
no relay: models always come from **your** opencode providers.

## Install

```bash
pip install git+https://github.com/CybeRxNinja/harness.git   # harness CLI (stdlib-only)
harness plugin install --from-release latest                 # no repo checkout needed
opencode                                                     # stock opencode; the plugin auto-loads
```

(From a checkout instead: `pip install -e .` then plain `harness plugin install`.)

**Scope: the plugin is per project.** Installing it does not activate it
everywhere. It is inert unless the session's project opted in — a
`.opencode/harness.jsonc` in that project (or an ancestor up to `$HOME`), or the
`.opencode/harness/` state dir a harness command already created. In any other
directory opencode keeps its own default agent, tool list and skills.

```bash
harness init              # opt THIS project in + install missing seed skills and harness-* agents
harness plugin enable     # just the opt-in (.opencode/harness.jsonc)
harness plugin disable    # plugin.scope=off for this project
harness plugin status     # installed? active here? (and why)
harness tui               # launching it here opts the project in
```

`harness doctor` reports the same answer as a `plugin_scope` check, so an
installed-but-quiet plugin is visible instead of looking broken. The TUI half
follows the same gate: in a project that did not opt in the sidebar shows the
scope line (`harness · inactive` plus the reason and the fix) instead of
harness rows, and the footer chip stays absent.

`plugin.scope` in the config layers widens or closes it: `project` (default),
`global` (every session), `off` (nowhere).

`harness plugin status [--json]` compares the installed bytes with this build
and exits non-zero when the plugin is missing or stale; `harness plugin
uninstall` removes the plugin and the generated `harness-*` agent files, so
cleanup is one command. `harness agents list|status|install|uninstall` manages
the agent files alone, without touching the plugin.

The plugin lands at `~/.config/opencode/plugins/harness/` as a directory with
two entrypoints — `server.ts` (skills/tools/hooks) and `tui.tsx` (a footer
status chip in the TUI) — and is auto-loaded by opencode v2; no entry in
`opencode.json`'s `plugin` array is required. The directory form matters:
opencode probes a plugin directory for `server.*` and `tui.*` entrypoints, and
the TUI's Plugins panel lists only plugins with a `tui` entrypoint
(`features.tui`); a bare `harness.ts` is a server-only plugin and appears
solely under the panel's Server section. `harness tui` does the above setup and launches opencode for you:

```bash
harness tui             # native agent files + plugin, then exec opencode
harness tui --setup-only  # prep only, then run `opencode` yourself
```

> Models are yours: set `model` in `opencode.json` (or per-agent `model`).
> Harness agents carry no model pins — they inherit your default.

## What the plugin does

All five are registered through the v2 plugin context from `setup(ctx)`:

1. **Skill seeding** — `ctx.skill.transform` registers the bundled skills
   (`harness/data/skills/<category>/<name>/SKILL.md`) into opencode's skill store
   so they're loadable by id without editing `opencode.json`. A skill the host
   already advertises (its own `skills/` directory, or an imported pack) is left
   alone and never registered a second time under a `harness-` id; `skills_list`
   lists one row per skill.
2. **Native tools** — `ctx.tool.transform` adds
   `skills_list`/`skill_view`/`memory_recall`, `models_status`, `pipeline`,
   `risk_check`,
   `secret_exec`, `agent_reach` (optional read-only Agent-Reach CLI wrapper;
   native `websearch`/`webfetch` stay first — `docs/agent-reach.md`), `manage`
   (MCP servers, plugins, agents, skills),
   plus `todowrite`/`todoread` as *direct* tools (`options:
   { codemode: false }`; the v2 default is Code-Mode-only, where a by-name call
   fails with "No tool named … is currently available"). They read local disk +
   SQLite directly (no gateway, no extra process). `todowrite`/`todoread` cover
   opencode 2.3's opt-in `experimental.todo`, backed by the harness todo space
   (below). Background subagents are native in 2.3, so there is no `wait` tool.
3. **Output condensing** — the `ctx.tool.hook("execute.after")` hook collapses
   oversized tool results in place (errors pass through untouched).
4. **Compaction memory** — the `ctx.session.hook("compaction")` hook recalls
   project facts locally and appends them, together with the session's still-open
   todos, to the summarization request — so a plan that only lived in the
   transcript is not what a compaction destroys.
5. **Auto-memory** — the `ctx.session.hook("context")` hook persists durable
   facts + progress notes from live turns (which never run through the Python
   loop), deduped per assistant message; never throws into generation. It also
   hands the same message history to the recall state, so `memory_recall` never
   returns a fact the session's messages already carry (`docs/memory.md`).

The loader only accepts a default-exported object with a string `id` plus an
`effect` or `setup` function, and `setup` must return a cleanup function or
nothing — any other returned value is called as a cleanup function and kills
plugin activation. The file therefore has no imports and returns nothing; see
`harness/plugin/README.md` for the full contract.

## Native opencode v2.6.7 integration

- **Autosync automation.** When `ctx.experimental.automation` exposes `create`,
  `list` and `delete`, `setup` reconciles one plugin-owned automation named
  `harness-autosync` for the project (`list({directory})`). Its trigger is
  `{type: "every", every: "5 minutes"}` and its shell action runs the same
  `models sync --auto` then `usage ingest --quiet` invocation as the old
  context hook, with the project path shell-quoted and a `2 minutes` timeout.
  A missing automation is created; a matching automation or a user-paused /
  finished one is left untouched; only a stale **active** harness automation is
  deleted and recreated. If opencode disables automations (`automations: false`)
  or creation fails, the plugin logs it and does **not** fall back to the
  context hook. On hosts without that API, the session `context` hook keeps the
  old `kickAutosync` fallback (gated once per session id or five minutes).
- **Goal mode is a native command.** `/goal <objective> | pause | resume |
  clear` is opencode v2.6.7's own built-in GoalPlugin command; harness neither
  registers nor replaces it.
- **Shell permission review.** When `ctx.permission.hook` exists (v2.6.7+),
  the plugin registers an `evaluate` hook. For an `ask` on one or more simple
  shell commands (no operators, redirects, substitutions or grouping), each
  command is classified by `python3 -P -m harness --root <dir> risk check <cmd>
  --kind shell --json` (results cached per process). Only a non-destructive
  `ask: false` verdict upgrades the decision to `allow` (read-only/test
  commands and low-risk project-local writes); explicit deny never reaches the
  hook, and compound/destructive/elevated-ask wrapper commands or a classifier
  failure stay `ask`. Hosts without the API keep the generated allowlist
  unchanged.
- **Native background job observation.** When `ctx.event.subscribe` exists, the
  plugin subscribes to `experimental.job.updated` with an `AbortController`
  signal. Subagent `Job.Info` updates (`completed`→`done`,
  `error`/`cancelled`→`error`, `running`→`running`) update the harness
  `workers` row by `child = childSessionID`. A terminal event that arrives
  before `execute.after` records the child is kept in a bounded pending map and
  applied when `workerFinished` sees that child; `workerFinished` then skips
  the detached `ctx.session.wait` race. Older hosts without the event API keep
  that fallback.
- **Shell execution monitor.** When `ctx.event.subscribe`, `ctx.session.synthetic`
  and `ctx.tool.transform` are all present, the plugin subscribes to
  `shell.created`/`shell.exited`/`shell.deleted` and wraps the native `shell`
  tool's `execute`. Foreground model shells run with `timeout: -1` (the host's
  no-timeout sentinel: `timeout: 0` still falls back to the 120s default), so
  there is no fixed execution-time guess; once the command's output file has
  data the tool returns a running result immediately while the shell keeps
  running, and the shell's eventual exit (or deletion) sends one
  `ctx.session.synthetic` terminal notice. Background shells get a one-time
  first-output synthetic (the host still sends its own background completion);
  automation and Code Mode shells are left untouched. Child (subagent)
  sessions are never monitored: `ctx.session.get` reports a `parentID`, so
  their shells run directly with no early return and no synthetic notices. A
  late notice to a finished subagent would start it again. Older hosts without
  all three APIs see no extra subscription or transform.

## The management tool (`manage`)

Installing and cleaning up the four opencode surfaces no longer needs a shell
turn or a worker. `manage({area, action, name?, …})` relays to the same
deterministic CLI the terminal uses — no model request, no probe, no restart
beyond the `opencode reload` the MCP commands already do:

| `area` | actions | notes |
| --- | --- | --- |
| `mcp` | `list` `add` `remove` `prune` | `add` takes `command` (local) or `url` (remote) plus `env`/`headers` as K=V objects; `prune` drops local entries whose command no longer resolves (disabled ones stay) |
| `plugin` | `status` `path` `install` `uninstall` | `status` exits non-zero when the installed bytes are missing or stale |
| `agents` | `list` `status` `install` `uninstall` | only `harness-*.md`; a hand-written agent is never touched |
| `skills` | `list` `remove` | one skill directory inside a store harness already reads |

`global: true` targets the user config instead of the project. Destructive
verbs (`remove`, `uninstall`, `prune` without `dry_run`) **preview** and change
nothing until the call also passes `confirm: true`, so a model slip costs a
round trip rather than a deleted MCP entry or agent file.

## The todo space (one plan, shared)

opencode 2.3 ships `todowrite` only when `experimental.todo` is enabled, and
its `todo` table belongs to that opt-in store. Harness keeps one plan in a
place every surface can read, whether or not the flag is on:

| who | how |
| --- | --- |
| the model | `todowrite` (replaces this session's list) and `todoread` |
| the sidebar panel | reads the same table — this session's list, else the newest in the project |
| the compaction brief | carries the still-open items into the summary |

The table lives in `<project>/.opencode/harness/sessions.db` →
`todos(id, session, text, status, ts)` — keyed by the **opencode** session id, so
the model's plan, the panel and the compaction brief read one list instead of
three private copies. The server half
creates the table on first write, so the plugin works on a project where the
`harness` CLI has never run.

**Write-through to opencode's own store.** Every `todowrite` is *also* mirrored
into opencode's own `todo` table (`session_id, content, status, priority,
position, time_*`) in opencode's data DB — the storage opencode's own todo tool
wrote before 2.0.14 and what anything reading `opencode.db` still expects. The
harness space stays the source of truth (the panel, the Python core and the
compaction brief read it); the mirror is best-effort by design: it resolves the
DB the way opencode does (`OPENCODE_DB`, else `$XDG_DATA_HOME/opencode/`),
never creates a foreign database, and a busy or missing one is a log line —
never a failed tool call. `priority` (high/medium/low) is accepted in the tool
schema and travels with the mirror.

Verified end to end on a real 2.0.14 server: `opencode run "…call todowrite…"`
→ the tool call lands as rows in that table under the run's session id, and the
panel paints them.

```bash
# what the space holds for this project
sqlite3 .opencode/harness/sessions.db "select session, status, text from todos order by id desc limit 10"
```

## TUI views (a stats panel in the sidebar)

`tui.tsx` is the plugin's TUI half. It fills **opencode's existing sidebar** with
a stats/info panel and adds a small footer chip — it deliberately does not
rearrange the TUI: no routes, no docked overlay, no replaced slots.

| view | slot | what it shows |
| --- | --- | --- |
| chip | `home.footer.status` | `harness · 12% ctx · $0.03 · 5.9m tok` — window pressure first, spend second, the (ever-growing) lifetime total demoted; click toggles the sidebar (with no session yet it reads `harness · click for stats`, since the skill/fact stores are location-scoped and empty at the default location) |
| stats panel | `sidebar.content` | the rows below |
| hint | `sidebar.footer` | `harness · click a row` |

```
ctrl+g              toggle the stats sidebar (palette: "Harness: toggle stats sidebar")
/harness            same, from the prompt (/hp is an alias)
/harness-refresh    re-scan everything now (/hr)
click a row         expand/collapse that row's detail lines (several at once)
```

The layout is built out of opencode's own row grammar — a label in
`theme.text.base` on the left, its value in `theme.text.muted` pinned to the
right edge (`flexGrow` on the label, `flexShrink 0` on the value, the same
geometry opencode's MCP rows use). That keeps the numbers aligned at any panel
width, with no width constant to guess:

```
harness ses_EXAMPLE · 19 skills
▾ Window                    █░░░░░░░ 12%
    128,451 / 1,048,576 in context
    muse-spark-1.3-cont… · agent orchestrator
▸ Tokens                 5.9m · $0.0300
▾ Models              2 models · 2 providers
    opencode:
      muse-spark-1.3-c    39 steps
    kilo:
      kilo-auto-free      12 steps
▾ Todo                    1/4 done · project
    ● read the panel contract
    ◐ fix the Models row
    ○ add the Workers row
▾ Workers                      2 active
    ◐ map-auth · running 3m
    ○ docs-pass · queued 4s
▸ Skills                      16 installed
    ▪ using-agent-skills
    ▪ planning-and-task-breakdown
    … +9 more
▸ Agents                     11 available
    ● orchestrator
    ◦ general
    … +6 more

harness · 3 expanded
```

A row with nothing in it **does not render**: Todo, Workers and Memory hide
entirely when empty (a permanent `Workers none` / `0 facts` was clutter, not
state), and any list that outgrows the five-row detail budget ends with
`… +N more`, so a count can never advertise more than the list shows.

Any number of rows can be open at once. The **Todo row opens itself** whenever
its list appears or changes (the list is the point of the section; a collapsed
`1/4 done` hides the plan the model is following), and a manual collapse sticks
until the list changes again.

Every value is read the same way opencode reads it, so the panel agrees with the
app's own readout: total tokens = in + out + reasoning + cache read + write,
cost from `session.cost(sid)`. Usage spans the `subagent` tool's **child
sessions** too — a child is a separate `Session.Info` with its own tokens, so
the panel discovers the family (`session.sync(sid, {children:true})` +
`session.family(sid)`, the same set opencode's `session.cost` sums) and merges
its rows; the Tokens detail then names what the workers contributed
(`+ 2 subagents · 95,412 tok`). The **Window stays this session's own**: one
count belongs to one context window. There is deliberately **no "Context" row** —
opencode's sidebar already renders one at the top, and a second copy is what made
the panel look like an overlay bolted onto the app instead of part of it.

| row | rows when expanded | source |
| --- | --- | --- |
| header | — | session id, non-zero skill/fact counts (`data.session.get(sid)`; a zero count is omitted, never printed as `0 facts`) |
| Window | `used / limit in context`, model · agent — value tinted `feedback.warning` at ≥ 80% | `session.tokens` + the provider's `models[id].limit.context`; `used` is the **last assistant message** (opencode's header rule), not the lifetime sum |
| Tokens | `input · output` (with a muted `(incl. N subagents)` annotation), `reasoning · cache` (a `cache write` line only when non-zero; a muted `↳ workers: input … · output … · cache …` per-type children split and a `+ N subagents · M tok` line when subagents spent anything) — no cost line: the value already carries it | `session.get(sid).tokens` **merged over `session.family(sid)`** (this session + its `subagent` children — the single-row read was the "not counting sub-agents" bug), cost from `session.cost(sid)` (already family-summing) with a hand-summed fallback |
| Models | per **used** provider a bare `name:` header (no catalog counts), then aligned `model … N steps`; value = models/providers this session actually routed through (`not used` before the first message, whose `· selected` fallback row is not counted as usage) | assistant messages of this session **and of its subagent sessions** grouped by provider/model — re-read on **every** pass, so it fills as the message store does |
| Todo | value is progress, `1/4 done` (+ `· project` for a fallback list); rows are `● completed ◐ in_progress ○ pending ✕ cancelled` + text — this session's list, else the project's newest — click to expand; **hidden when empty** | the harness todo space, read-only |
| Workers | `◐ running ○ queued ● done ✕ error ! timeout ~ stale` + worker name + age of its last update, newest first; value is live occupancy (`2 active` / `idle`); **hidden when empty** | the `workers` table in the same `sessions.db` — **project-wide, not session-scoped**: the server half records the row when the `subagent` tool starts a worker, so a worker belongs to the project, not to the opencode session that asked for it. The active count comes from SQL, not the six displayed rows (a long worker can sit outside the newest ones). Deliberately no `stale` verdict here — `harness doctor` owns that rule (`budgets.worker_timeout_s` × 2) and a second copy would drift; the age is printed instead (`◐ map-auth · running 42m`) |
| Skills | the bundled harness skills, `… +N more` past five — first row is `last used` when a skill was loaded | `location.skill` after `sync()`, plus `ui-state.json.last_skill` |
| Agents | the registered agents — opencode's internal `compaction`/`title` plumbing agents are filtered out, the active agent is listed first with `●`, `… +N more` past five | `location.agent` after `sync()` |
| Memory | durable facts for the project — value is a real `count(*)`; **hidden at zero**; last risk preview can appear as the first detail row | the same `sessions.db` the server half uses, plus `ui-state.json.last_risk` |
| Files | working-copy changes from VCS status, newest rows first — fixed-width `+N`/`-N` columns, status letter and counts colored (`M`/`A`/`D` warn/ok/bad) | `ctx.vcs.status()` when the host provides it, otherwise `git status --porcelain` + `git diff --numstat HEAD` — `+additions/-deletions` when available |

A usage bar always shows at least one cell for non-zero usage: 1% of eight cells
rounds to zero, and an empty bar next to `1%` reads as a broken panel. The
in-flight marker is a single `⋯` in the header, never a sentence.

Skill rows drop the shared namespace: the store names them
`harness-spec-driven-development` (that is their id), and the row shows
`spec-driven-development` because the sidebar is 42 columns wide and every row
would repeat `harness-`. Detail lines are kept to 34 cells for the same reason:
one more and opencode middle-truncates the row it is already showing
(`◐ write todos i...the harness space`).

**"The side panel is empty"** — the sidebar renders *only plugin
contributions*, so with nothing claiming `sidebar.content` it is genuinely
empty; harness now fills it (re-run `harness plugin install` on an older
install). If your opencode hides the sidebar, the palette has `Show sidebar`
(`ctrl+x` then `b`). Note opencode puts its own context block at the top of the
sidebar — ours sits underneath it.

Implementation notes worth keeping (all probed on the opencode 2.x line, re-verified against the V2 docs for v2.6.7):

- `ctx.keymap.layer` throws `Keymap.Provider is missing` unless called from
  inside a slot's render component, so commands register from the `app` slot.
- State lives in `ctx.storage.memory` (a reactive store). Importing `solid-js`
  would load a second instance and break reactivity.
- **Solid re-runs tracked JSX expressions, not the render body.** Detail rows are
  therefore built inside the JSX expression and each closure reads a tracked
  value; computing the array in the body froze it at the first paint and showed
  stale stats (`window … (limit unknown)`) forever.
- **`session.sync()` invalidates the store** and repopulates it asynchronously,
  so `session.get(sid)` on the same tick returns nothing — read first, sync at
  the end (that produced a panel of empty sections at first).
- `require` and `Bun` are **not** defined in the TUI plugin scope; file and
  SQLite access use dynamic `import("node:fs")` / `import("bun:sqlite")`.
- Counts are harness-only for skills (the store also holds opencode's builtins,
  so a store-wide count above the harness rows listed reads like a bug), and a failed load is
  shown in the panel because cli-side `console.error` never reaches the log.
- **The in-flight placeholder reads a reactive flag, never the `loading` guard.**
  `loading` is a plain variable, so a tracked expression reports whatever it held
  at that repaint — that is how `scanning…` stayed on screen next to fully
  loaded stats. `view.scanning` is set when a scan starts and cleared in the same
  state update that bumps `rev`, so the placeholder cannot outlive its scan.
  Scans are additionally time-boxed (`settle(p, SCAN_MS)`): a store `sync()` can
  block on the network, and one unreachable provider registry must not strand the
  panel on its placeholder.
- **A state write must ask for a repaint (`ctx.renderer.requestRender`).** The
  rows come from a plugin store and from plain reads — neither is a host signal —
  so nothing tells opencode to redraw the sidebar for them. Measured on a real
  session: the store updates landed (`rev` 0 → 4, with the session id and 14
  skills) while the screen kept its first paint — an all-zero panel with a `⋯`
  that never cleared. The request is deferred through `setTimeout(…, 0)`: asking
  for a render from inside the update a render is already applying is how a
  repaint goes re-entrant. Verified by reading the painted text back out of the
  pty stream (which is the only reliable witness — a screen-scraper that models
  the cell grid lies once opencode does a full repaint).
- **A `full` load is queued, never dropped.** The session id arrives with the
  first slot render, i.e. while the setup-time load (no session id yet) is still
  in flight; returning early there left the panel on its session-less,
  all-zero snapshot for good. `pendingFull` re-runs it when the current load
  ends.
- **The Models rows are built on every load, not once per session.** The message
  store starts empty and is filled by `message.sync()`, which runs at the end of
  a load (see below) — so a walk that only ran inside the once-per-session slow
  scan froze `Models` at `0 used` for the whole session. The walk is a local
  in-memory read, so it runs on every pass, and one nudge per session
  (`setTimeout(load, 500)`) picks the rows up with the session instead of up to
  `POLL_MS` later.
- **The refresh is a change probe on a 500ms tick, not a poll.** The panel used
  to learn that a turn had ended from the 8s poll alone, so its Context numbers
  trailed opencode's own by up to 8s. One `setInterval` at `FAST_MS` (500ms) now
  runs `probe()` first, which fingerprints everything the panel shows with O(1)
  local reads — message count plus the LAST assistant row's id/output (scanned
  from the end, opencode's own header rule), this session's
  tokens/cost/model/agent and family size, and the state DB's mtime+size for
  the file AND its `-wal` sidecar (WAL writes land there) — and returns
  immediately when the signature is unchanged: no message walk, no store sync,
  no SQLite open, no repaint. The probe costs a few microseconds (~0.005ms
  measured warm, and flat in message count because it is a reverse index scan),
  so an idle panel is free and a real change lands within one tick. A pass it
  starts skips the store syncs and opens the DB only when the stamp moved. The
  signature is committed only once that pass is accepted, so a change seen
  while a pass was in flight is retried next tick rather than swallowed, and a
  session change drops it (`seenSig = ""`).
- **Every 16th tick is the unconditional pass** (`NET_EVERY = POLL_MS /
  FAST_MS`, so the old 8s cadence is exact). That is the safety net, not the
  fast path's twin: it re-proves a cold location store, re-syncs the message
  store, recomputes the time-derived rows (worker ages) and reconciles what the
  probe cannot see — the probe reads no row bodies, so an edit to an OLDER
  assistant row (a retried step's cost) surfaces only here. One timer before,
  one timer after: the fast tick is the interval that already existed,
  re-ticked.
- **The refresh stands down when nothing is on screen.** opencode loads this
  entrypoint in the long-lived server process too, where no slot ever renders;
  ticking there meant a session message walk + four store syncs + two SQLite
  reads every 8s with nobody watching. Every slot render stamps `lastRender`,
  and the interval skips once nothing has rendered for ~32s (it resumes the
  moment the panel is drawn again). What a scan reads: session
  tokens/cost/agent/model, the session's assistant messages (Models rows), the
  lazily-synced location stores (skill/agent/model/provider), the harness todo
  space and the harness facts DB — measured at ~4ms warm, which is why the
  placeholder is the thing worth watching, not the cost.

## What the plugin does NOT do (those come from native config files)

Agents are installed as native Markdown files:

```text
~/.config/opencode/agents/harness-<name>.md
```

by `harness plugin install`/`harness tui` (`harness.agents.install_managed_agents`),
not by merging into `~/.config/opencode/opencode.json`:

- `harness-orchestrator`, `harness-ask`, `harness-debug`, `harness-review`, and
  `harness-plan`, plus the `mode: subagent` specialists the orchestrator routes
  to (`harness-quick`, `harness-deep`, `harness-explore`, `harness-librarian`,
  `harness-plan-consultant`,
  `harness-plan-reviewer`, `harness-code-reviewer`, `harness-test-engineer`,
  `harness-security-auditor`), with permissions rendered from the same
  `risk.py` policy that powers the classifier. No `model` keys: every agent
  runs on your configured default unless you pin one yourself.

The plugin can set the runtime default agent (`HARNESS_DEFAULT_AGENT`, default
`harness-orchestrator`), but it does not persist that into your default config.

Skills need no MCP hop. The former stdio server (`harness mcp`, for non-opencode
MCP clients) was retired with the headless path.

## Uninstall

```bash
harness plugin uninstall   # removes plugin files + generated harness-* agent files
pip uninstall harness      # remove the CLI (optional)
```

Uninstall removes the plugin directory, the legacy single-file plugin, and only
the `harness-*` native agent files. It does not edit opencode.json or delete
user files, state, or custom agents.

For a script install, `bash install.sh --uninstall` removes everything the
installer added: the plugin dir, `harness-*.md` agents, the
`~/.local/bin/harness` symlink, `~/.harness/venv`, the managed clone
`~/.harness/src`, and seeded skill files that are still unchanged. It leaves
`opencode.json`, your own skills/plugins/agents and harness user state
(`harness.jsonc`, `usage.jsonl`) alone, and restores any pre-existing binary it
moved aside.

## Troubleshooting

**`[user_blocked] Your access has been restricted due to repeated policy
violations`** — your *account* was restricted by the model provider; opencode
only relays it (`Upstream request failed`). It is not a harness error and
nothing in the plugin can lift it — it is a known failure on free-tier models
where the provider's output filter flags repeated generations (security- or
crypto-heavy tasks hit it often). Every subagent inherits your default model,
so each spawn fails the same way until you switch: `/models` (`ctrl+x m`) for
a different model or `/connect` for a different provider/key, or contact the
provider about the restriction.

**The sidebar Window row shows 100% with more tokens than the context limit**
(e.g. `5,927,538 / 1,048,576 of window`) — an old plugin build: it divided
the session's *lifetime* tokens by the context limit, which saturates forever
after the first exchanges. Re-run `harness plugin install`, restart opencode,
and confirm with `harness doctor` (no `STALE` line). Fixed builds show the
**last assistant message's** tokens — opencode's own context readout — so the
number rises and falls with the conversation.

**"OpenCode's free tier can only be used from within OpenCode"** — zen's
server-side gate, not a plugin bug. The free-tier endpoint accepts a request
only if its tool list advertises a tool literally named `shell` (verified by
replaying captured requests: `shell` present → 200, renamed/fake tool or only
read tools → `FreeTierError`). opencode only advertises `shell` when the
agent's `permission.bash` is not `deny`, so **any** agent that denies bash —
including a read-only one — makes every free model 403.

Harness used to ship its read-only agents (`ask`, `review`) with
`"bash": "deny"`, which is why free models failed under them. Bash is now
always allowed at some level — the shell tool stays advertised — while the
*granular rule map* decides what actually prompts: `harness plugin install`
writes `permission.bash` from `harness/risk.py` (safe commands run, destructive
ones ask), so reads and test runs never interrupt and `edit: deny` still keeps
writes off. An existing install is migrated from the old bare `"deny"`/`"ask"`
string and the change is reported on stderr; a permission object you wrote
yourself is never touched. If a custom agent still trips this, give it
shell-capable permissions and let the generated map gate it, or use a paid key.

**The TUI Plugins panel lists only `features.tui` plugins** — that flag is set
only when the plugin has a `tui` entrypoint. Harness ships one
(`plugins/harness/tui.tsx`, a small footer chip on the home screen), so after
`harness plugin install` (or any install from this version on) harness appears
in the panel's plugin list as well as the Server section. If you installed an
older release that dropped a bare `harness.ts`, re-run `harness plugin install`
— it replaces the single file with the directory layout and removes the stale
file. Server-side activation can always be verified via `opencode api get
/api/plugin` (or `GET /api/plugin` with basic auth against `opencode serve`).

Releases publish both entrypoints as assets — `server.ts` (same file as
`harness.ts`, under its installed name), `harness.ts` (kept for older CLIs) and
`tui.tsx` — added by `.github/workflows/release.yml` on any `plugin-v*` tag.
`--from-release latest` resolves the newest `plugin-v*` release rather than
GitHub's `releases/latest`, which is just the most recently published release
(the repo also publishes TUI binary releases with no plugin assets). Releases
before this one shipped `harness.ts` only: the install then has no `tui.tsx`,
and the CLI says so on stderr instead of failing silently.

**"Update available" even though the GitHub releases page shows nothing newer** —
opencode's own updater, not the plugin. The update check runs on every TUI
launch and compares the installed binary against opencode.ai's update service
(`https://opencode.ai/update/api/...`), which serves the 2.x line (e.g.
`current=2.0.8 latest=2.0.11`). The GitHub releases page only lists the older
1.x train (`v1.18.x`), so a real 2.x update can look "unofficial" there. The
harness plugin has zero influence on this: it is a single auto-loaded `.ts`
file — the binary, `cli.json`, `service.json`, `auth.json`, the npm cache and
all update/version state are never touched (verified by an A/B: the logged
check is byte-identical with the plugin installed vs removed, and the banner
predates the plugin's first install). Silence it with
`OPENCODE_DISABLE_AUTOUPDATE=1` (checked by opencode itself), or take the
update with `opencode upgrade`.

**opencode's version not visible in the footer?** — that one *was* the plugin,
and it is fixed. opencode's home footer renders its own version text to the
RIGHT of the `home.footer.status` slot with `flexShrink: 0`; the harness chip
inside that slot did not shrink, so past a certain headline width it pushed
opencode's version off the right edge — the app stopped showing its own actual
version while the chip stayed. The chip now carries
`flexGrow=1 flexShrink=1 minWidth=0`: it truncates and the version keeps its
place. Harness itself renders no version anywhere and writes no `version` key
into `opencode.json` (pinned by a test), and `harness doctor` reports what
opencode's own binary says (`opencode_version: opencode v2.0.14`) so any
mismatch you see elsewhere is instantly attributable.

## Verify

- `harness doctor` reports your user model, plugin freshness (installed vs
  shipped bytes), the harness agents in `opencode.json`, opencode's own
  version straight from the binary, and the effective LSP state (`enabled /
  overridden / disabled / unset` for this project's config).
- A long chat: when the session compacts, the recalled memory brief is applied.
- Former live smoke (deleted — `scripts/opencode_smoke.py`; CI runs only the
  `test` job): used to boot a real `opencode serve`, force activation, and
  assert the plugin was `active` with the bundled skills seeded.
