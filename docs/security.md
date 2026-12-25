# Security

Live sessions run inside **stock opencode**, and opencode owns the runtime:
providers, the shell host, tool permission prompts and MCP servers. Harness is
a plugin plus a local CLI, not a sandbox or a fork. The retired headless path
was removed: there is no harness shell-allowlist/10s-timeout runner, no 200k
file cap, no `/sec` scope file, no automatic project-skill scanner/quarantine,
and no `--auto` mode. The controls below are what the current tree actually
implements.

## Permissions are opencode-owned and generated strict

`harness plugin install` renders each native `harness-*.md` agent's
`permission` block from `harness/risk.py`. opencode evaluates those rules for its own tools; harness's
native tools are not shell calls and are not covered by `permission.bash`.

- `bash_permission_map()` starts from **`"*": "ask"`**. Only the narrow
  read-only/test allowlist (`ls`, `cat`, `grep`, `nl`, `diff`, `cd`,
  `git status|diff|log|ls-files`, `pytest`, `python -m pytest`, `ruff`, `mypy`,
  `harness doctor`, read-only `agent-reach`, …) is allowed without a prompt.
  Unknown commands ask. No implicit `read * -> allow` rule is rendered into
  agent files: opencode's base policy asks for `.env` reads, and an agent rule
  emitted after it would override that guard.
- The broad interpreter/wrapper allows (`python`, `python3`, `node`, `bun`,
  `pnpm`, `env`, `bash`, `sh`) were removed. Destructive rules and wrapper/flag
  forms are written last (opencode matches last-match-wins), so
  `git -C . push`, `find . -delete`, `bash -c`, `sh -c`, `python -c`,
  `python3 -c`, `node -e`, `bun -e`, `env …` and `xargs …` ask.
- The plugin's `ctx.permission.hook("evaluate")` (opencode v2.6.7+) settles
  **ask** decisions on single simple shell commands with the same `risk.py`
  classifier: any command whose verdict is `ask: false` and not destructive
  runs without a prompt — read-only/test commands missing from the map,
  env-prefixed forms such as `FOO=1 git status` or `HARNESS_MOCK=1 python -m
  pytest`, and low-risk project-local writes. Explicit deny never reaches the
  hook; compound commands, destructive commands, elevated asks (wrappers,
  inline code, outside scratch) stay ask, and a classifier error fails closed.
- File tools inside the project run without a prompt: opencode's base policy
  allows reads and searches, and the orchestrator gets `edit: allow` for
  low-risk project edits. `external_directory: ask` prompts before any read or
  edit outside the project root, and path-scoped `ask` rules emitted after the
  allow rules keep sensitive files (`.env*`, `.ssh/`, `.aws/`, private keys,
  `.git/config`, `.github/workflows/`) behind a prompt. Agents whose bundled
  definition marks them read-only keep `edit: deny`; `bash` stays an ask-map
  rather than `deny` so opencode still advertises its `shell` tool (a host
  requirement for some providers' free tier); the map decides what actually
  prompts.

Harness does not intercept arbitrary shell strings before opencode runs them.
Its classifier (`risk.assess` / `risk.assess_many` / the native `risk_check`
tool / `harness risk check "<cmd>" --json`) is the shared description of
"safe / elevated / destructive":

- Destructive rules win outright: data loss, history rewrites, privilege/host
  changes, publishes/deploys/spends, installs outside the project, raw-script
  pipes, destructive SQL, and harness's own irreversible verbs.
- A compound shell string (any `; & | ` < > ( ) { }`, newline or `$(`) is
  classified as `shell` before any tool-word shortcut, so
  `read a.py && rm -rf ~` is destructive rather than a read.
- Writes to sensitive paths (`.env*`, `.ssh/`, `.aws/`, keys, `.git/config`, CI
  workflows) are destructive and ask; reading them, or reading any path outside
  the project root, is elevated and asks (`external_directory`); scratch writes
  to `/tmp` are elevated asks because checkpoints cannot undo them.
- Every verdict carries the reason shown to the owner. `risk_check` records its
  last result in project UI state for the sidebar.

## Plugin trust boundaries

- **Project opt-in.** The plugin is inert unless the project is opted in
  (`.opencode/harness.jsonc` or `.opencode/harness/`, or `plugin.scope` set to
  `global`). In an inactive project it registers no tools, seeds no skills and
  writes no state.
- **Subprocesses do not trust the project cwd.** Plugin helpers spawn
  `python3 -P -m harness --root <directory> …` (or `python3 -P -c …`) from a
  trusted `cwd` (`/`), so a repo-controlled `harness/` package cannot shadow
  the installed module and forge CLI answers or the secret policy. Child
  stdout/stderr are stream-read with a hard 64 KiB cap and a kill timer. The
  TUI's `pipelinePlan` uses the same `-P`/`--root`/`cwd: "/"` form, kills the
  child at its scan time-box, and caches a failed lookup only for a short
  retry TTL instead of pinning it for the session.
- **Secret Broker.** Credential-shaped spans in tool output are replaced with
  per-session placeholders (`[[hb:…]]`) and remembered in a bounded LRU vault
  (64 sessions). Redaction fails closed: if the redactor throws,
  `redactTextSafe` returns `[redacted]` rather than raw text. Auto-memory
  capture redacts transcript text before writing history and suppresses a row
  if credential shapes still remain; facts/lessons refuse secrets by
  construction. The project state directory and `sessions.db` (+ WAL/SHM) are
  created/chmodded `0700`/`0600`.
- **`secret_exec` is default-deny and keeps the value out of argv.** It accepts
  only `curl`, one `[[hb:…]]` reference in `argv`, and a host grant for that
  env key in `~/.harness/secret-grants.json` (strict JSON, exact host or
  host:port, no wildcards/userinfo, 64 KiB cap, rejects group/world-writable
  files). The Python policy (`harness/secrets.py`) allowlists a narrow curl
  flag set, rejects file/proxy/redirect options and control characters, and
  returns approved URL origins/indices. The plugin re-parses those URLs after
  substitution and requires the same origin with no userinfo. The approved
  request is converted to a `curl -q -K -` config fed on **stdin**, so the
  secret never appears in `/proc/<pid>/cmdline`; `runSecret` spawns curl from
  `/` with a stripped env, streams capped output, kills on timeout/overflow,
  and redacts the result before returning it. `secrets.exec_enabled: false`
  disables the tool.
- **`manage` confirmation gates.** `manage` relays to the CLI with an argv list
  (no shell). Every mutating action (`mcp add|remove|prune`,
  `plugin install|uninstall`, `agents install|uninstall`, `skills remove`) and
  any `global: true` call previews and changes nothing unless `confirm: true`;
  `dry_run: true` always previews. Names, URLs, commands, env keys and header
  names are validated before spawning (no leading-dash argv smuggling, no
  control characters). `mcp list` reports env/header **keys** only, and adding
  env/headers narrows `opencode.json` to `0600`.
- **Skill reads stay inside the skill.** `skill_view` rejects lexical `..` and
  absolute paths, then resolves symlinks with `realpath` and requires the real
  target to remain under the skill directory (parity with Python
  `skills.view`); a symlink escaping to a key file returns nothing.
- **Temp confinement.** Plugin setup points `TMPDIR`/`TMP`/`TEMP` at
  `<project>/.opencode/temp`, and the `execute.before` hook rewrites `/tmp` /
  `/var/tmp` tokens in shell-tool commands to that directory (when the project
  path has no whitespace; otherwise TMPDIR confinement still applies). The `risk.py` scratch
  ask remains the backstop for shapes a rewrite cannot see.
- **MCP is opencode-owned.** Servers, their processes and their tool
  permissions live in opencode's config/runtime; harness only lists/adds/removes
  entries on request and never prints secret values. Treat adding a server as
  installing a host process: only on the owner's request, with secrets supplied
  from the environment rather than pasted into chat.

## Known residuals

These are limits of the current shape, not hidden guarantees:

- **No agent-permission API in the plugin surface.** Harness cannot ask
  opencode which agent/permissions are calling a native tool. The generated
  `edit: deny` applies to opencode's own edit tool, not to `manage`, and
  `confirm: true` is supplied by the model, not by a human prompt. The confirm
  gate therefore prevents a model slip from silently mutating, not a
  determined/prompt-injected model; treat mutating `manage` calls as
  host-changing and keep shell/tool permissions in opencode as the outer gate.
- **Cross-process UI state is last-writer-wins.** `writeUiState` serializes
  updates inside one process and writes a unique temp file + atomic rename, so
  in-process callers do not tear or clobber each other. Two separate opencode
  processes updating `ui-state.json` concurrently can still lose one update
  (the file is cosmetic panel state).
- **Redaction is pattern-based defense in depth.** It aims to catch credential
  assignments/identifiers and known vault values, and fails closed on its own
  error; it is not a proof that no secret-shaped text can ever pass. Do not
  paste secrets into prompts or logs.
- **The classifier now reviews simple shell asks.** The generated permission
  map makes unknown/compound/wrapped commands ask; the `permission.evaluate`
  hook can settle simple-command asks with the same classifier, but commands
  with shell operators or scanner failures stay with opencode's prompt. A
  saved "Allow always" pattern cannot match an env-prefixed resource in
  opencode v2.6.7 (the host strips the assignment from the saved pattern but
  not from the checked resource), which is why the hook classifies those.
