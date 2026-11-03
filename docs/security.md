# Security
Lawful-use only. Paths jailed to project root; shell allowlist + 10s timeout;
200k file cap; 8k tool-output truncation (in memory, no spill file). Secrets are
env-only and redacted in logs/trajectories, and **never** written to memory
(`memory.is_secretish` refuses credentials before they reach the facts table).
`/sec` skills need a scope file (`auth` + network profile, no target ACT until
ready), audit-logged. Project skills are scanned (prompt-injection/exfil →
quarantine) and need explicit trust. `--auto` only in trusted checkouts;
Ask/Plan modes are read-only.

## Approval means "this one is dangerous"

Permission prompts are risk-gated, not blanket (`harness/risk.py`). Reads,
greps, diffs, status checks, fetches, searches and test/lint runs never ask.
The destructive and irreversible set does:

- data loss — `rm`/`rmdir`/`shred`/`truncate`/`mkfs`/`dd of=`
- history and remotes — `git push` (force push reported as such),
  `reset --hard`, `clean`, `checkout --`, `branch -D`, `filter-branch`
- host and privilege — `sudo`, `su`, `chown`, `kill`/`pkill`, `reboot`
- outward-facing — `npm publish`, `twine upload`, `docker push`,
  `gh release`, deploys, `terraform apply|destroy`, `kubectl`, cloud CLIs
- unrecoverable data — `DROP TABLE|DATABASE`, `TRUNCATE`, `DELETE FROM`
  with no `WHERE`
- installs that land outside the project — `pip`/`pipx` into the interpreter's
  environment, `playwright install` (browser binaries into `~/.cache`),
  `apt|dnf|yum|brew|snap|pacman` (OS packages). Project-local `npm install`
  still runs unattended.
- harness's own — `plugin uninstall`, `config set`, `memory forget`

Plus two things a command string cannot express: a write to a **sensitive path**
(`.env*`, `.ssh/`, `.aws/`, `id_rsa`, `.netrc`, `.git/config`, CI workflows) and
a write **outside the project root**, which checkpoints cannot undo
(`external_directory`). Every verdict carries the reason a human needs
("publishes commits to a remote; other people may already have them"), so the
owner decides on facts instead of a generic yes/no.

You can pre-flight a command without running it:

```bash
harness risk check "rm -rf ./dist" --json
```

The same output is available to live agents through the native `risk_check`
plugin tool, whose last result can appear in the sidebar Memory detail.

Scratch that escapes the project follows the same rule: a `> /tmp/...`
redirect, `tee /tmp/...`, or running a script out of `/tmp` asks as *elevated*
(not irreversible) because checkpoints only cover the project — and the reason
tells the worker where the file belongs (`.opencode/temp/`, inside the
work directory). Reads of `/tmp` are still plain reads. The plugin also
*redirects* rather than only asks: a `shell` command naming `/tmp` or
`/var/tmp` is rewritten to the project's `.opencode/temp/` before it runs, so
the ask above is the backstop for the paths a rewrite cannot see (`/tmpfile`
names, or a host without plugin hooks).

MCP stays ask-by-default with `audit`.
