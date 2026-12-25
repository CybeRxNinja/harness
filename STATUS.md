# Harness — status

Current state only; history lives in `git log`. CI runs the Python suite on
Python 3.11 and 3.14, the Node plugin contract tests, the Bun-gated tests, and a
wheel build/install smoke test.

## What it is

Python core + one stock-opencode v2 plugin (`harness/plugin/{harness.ts,tui.tsx}`).
No fork, no relay, no API keys in harness. Models come from the user's opencode
config, and every agent inherits the session model. Python is stdlib-only;
state is SQLite.

## Model awareness and usage

`harness models status [--json]` reads cached data only. The expensive part
(classifying each model, parsing the usage ledger, building quotas) is cached by
input fingerprint for 30 seconds; profile/dynamic fields are rebuilt on every
call. `sync --auto` runs at most once per `models.sync_ttl_s` (or when recents
changed or the last sync failed) under an flock, and never erases the last good
list.

Usage is ingested from opencode `session_message` rows into
`$HARNESS_HOME/usage.jsonl` (mode 0600): ids, times, models, token counts and
cost only — never prompts or message text. `harness usage ingest|report|quota`
reads it. Limits live in `harness/data/provider-limits.json`.

## Pipeline and agents

`harness pipeline --json` resolves the effective per-project stage plan
(triage, plan, build, verify, report) from the nearest `.opencode/harness.jsonc`.
`harness pipeline --check` verifies every named worker role resolves to an
installed harness agent or an opencode builtin.

Bundled agent prompts live in `harness/harness-opencode.json`; all 14 native
markdown agents carry a prompt. Every agent inherits the session model — no
`model` key is written. Primary agents (`ask`, `debug`, `review`, `plan`) and
specialized subagents have distinct instructions and permission boundaries.

## Memory, skills, and MCP

- Facts and progress notes are captured from assistant turns and stored in
  `sessions.db`; recall uses the FTS5 index with a LIKE fallback. The staging
  queue is capped; two distinct evidence excerpts auto-promote a lesson to
  `MEMORY.md`; staged skill drafts wait for a human.
- SQLite writes use WAL + `synchronous=NORMAL` in Python and the plugin. The
  plugin runs schema/migration statements once per process and caches the open
  database setup. A failed write keeps the previous file intact through atomic
  temp-file replacement.
- Skills are scanned read-only. Imported skills track provenance and update by
  re-fetching the source. All provenance paths are confined to the skill or
  pack root; escaping paths are refused, and updated agent files pass the same
  size/binary/secret checks as initial imports. Git refs are validated before
  fetch.
- MCP servers stay opencode-owned (`opencode mcp add|list|auth`); `harness mcp`
  wraps list/add/remove/prune, keeps secrets out of list output, and writes
  config atomically with a `.bak` backup.

## Security and release safety

- `harness/risk.py` is the single classifier. Compound shell commands and
  redirections never inherit a safe prefix; they stay `elevated` + `ask`.
  Generated permission maps also ask for shell operators. The plugin's
  permission hook auto-allows single simple non-destructive commands whose
  verdict is `ask: false` (low-risk read/write included); wrappers, inline
  code, outside scratch and destructive commands stay ask. Orchestrator file
  tools allow project-local reads, searches and edits; outside-project access
  (`external_directory`) and sensitive paths (`.env*`, keys, `.ssh/`, `.aws/`,
  `.git/config`, CI workflows) ask first.
- `harness doctor` exits nonzero when `ok` is false and accepts `--json`.
- `install.sh` is the single installer/uninstaller. By default it clones or
  fast-forwards the repo into `~/.harness/src` (fetching latest when the remote
  is newer), installs into a private virtualenv (`~/.harness/venv`), and
  symlinks `~/.local/bin/harness`. It never edits `opencode.json`, models,
  existing skills, plugins or agents. `--local [DIR]` installs from a local
  checkout instead of git. `--uninstall` removes only the files it added
  (recorded in `~/.harness/install-manifest.tsv`, plus the plugin dir and
  `harness-*.md` agents) and restores a displaced binary. Set
  `HARNESS_INSTALL_REF` or pass `--ref` to pin a tag or commit.
- `harness plugin install --from-release` verifies each asset's SHA-256 digest
  from the GitHub release API before atomically replacing either file. Release
  workflows publish `SHA256SUMS` and verify the downloaded checksums.
- CI/release action versions are pinned to commit SHAs.
- Secret grant files must be owner-only; group/world-readable or writable files
  are refused.
- Symlink escape checks and path confinement guard skill reads, writes, and
  deletes; generated agent files are written via shared atomic writes.

## Caveats

1. A live session needs a model. With none resolved, `doctor` reports
   `ok: false`.
2. The todo space is written by the plugin, not opencode. Removing the plugin
   leaves existing rows readable.
3. `stale` worker status is computed by readers, never persisted.
4. Hook payloads are runtime facts on the opencode 2.x line and are wrapped in
   try/catch, so a payload change degrades to a no-op.
5. `sessions.db` and `.opencode/temp` are local runtime state and gitignored.
6. A live plugin change needs an opencode restart; the installed bytes match the
   checkout, but a running process keeps its loaded module.
7. `secret_exec` fails closed without a valid grants file.
8. Skill cache clones and temp artifacts are not deleted automatically; clean
   them explicitly when disk space matters.

## Verify

```bash
HARNESS_MOCK=1 python -m pytest -q
node --test tests/*.test.mjs
python -m harness doctor --verbose
python -m harness memory show
python -m harness skills list
```
