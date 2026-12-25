# Quickstart
1. Install the harness CLI: `pip install -e .` (repo) or
   `curl -fsSL https://raw.githubusercontent.com/CybeRxNinja/harness/main/install.sh | bash`.
   The script clones/updates the latest repo in `~/.harness/src`; use
   `bash install.sh --local [DIR]` for a local checkout, and
   `bash install.sh --uninstall` to remove only what it added. It never edits
   `opencode.json`, models, existing skills, plugins or agents.
   Stdlib-only, no dependencies.
2. Install **stock opencode** (`npm create opencode@latest` or `npx opencode`).
3. Set your model in `opencode.json` (e.g. `"model": "anthropic/claude-sonnet-4-5"`).
   Every harness agent inherits this default; there is no per-role model or
   reasoning variant. To change it, use opencode's model picker (the live
   selection is what every subagent follows).
   `harness config set models.model anthropic/claude-sonnet-4-5 --scope user`
   is only a fallback for calls with no live session.
4. `harness setup` — seeds global skills, verifies your model + opencode binary.
   Then install the plugin: `harness plugin install` (copies
   `harness/plugin/{harness.ts,tui.tsx}` to
   `~/.config/opencode/plugins/harness/`, auto-loaded by opencode v2 — both
   entrypoints, so the TUI plugin list shows harness too).
5. `harness doctor [--verbose]` — Python, disk, DB size, resolved user
   model, plugin layout, memory, workers, and the permission policy.
6. `harness skills list` / `harness memory search <query>` — the kept operators
   read the same store the plugin writes.
7. `harness init` — opt this project in (`.opencode/harness.jsonc`) and install
   any missing seed skills and native `harness-*` agents; `harness tui` does the
   same, then launches stock opencode. Each directory gets its own
   `.opencode/harness/` state. The plugin is inert in a project nobody opted
   into, so a plain `opencode` elsewhere is untouched (`harness plugin status`
   and `harness doctor` say whether and why it is active here).

Key files: `AGENTS.md` (persona + build ladder + rules, highest precedence),
`.opencode/harness/MEMORY.md` (auto-promoted lessons, per-project state),
`harness.jsonc` layers
(defaults < `~/.harness` < `.opencode/harness.jsonc` < env). Budgets are
advisory: `budgets.max_turns`, `max_tokens`, `max_cost_usd`, `max_parallel`
and `max_depth` are accepted but not enforced; `budgets.worker_timeout_s`
(default 600) is the one enforced budget (it retires abandoned worker rows).
See `docs/plugin.md` for the opencode plugin install walkthrough.
