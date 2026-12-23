# Agent-Reach (optional internet search)

[Agent-Reach](https://github.com/Panniantong/Agent-Reach) (MIT) is an optional
external CLI for searching and reading platforms that opencode's native
`websearch` / `webfetch` tools do not cover directly, including login-walled
channels. Harness does not vendor, auto-install, or require it.

**Use native `websearch` and `webfetch` first.** Reach for `agent_reach` (the
plugin tool) or the `agent-reach` CLI only when the task needs one of its
platform channels.

## Install (owner-run)

Install from a GitHub release zip using `uv` — **never from PyPI** (do not
`pip install` or `uv pip install agent-reach`):

1. Download the release zip from the project's
   [GitHub releases](https://github.com/Panniantong/Agent-Reach/releases).
2. Install it as a `uv` tool:

```bash
uv tool install ./Agent-Reach-<version>.zip
agent-reach version
```

Then run the one-time setup and link its rendered skill into an opencode
skills directory (global or per project):

```bash
agent-reach setup
agent-reach skill link ~/.config/opencode/skills
# or, for one project:
agent-reach skill link <project>/.opencode/skills
```

`agent-reach setup` renders `~/.agents/skills/agent-reach/SKILL.md`; the
`skill link` command links it where opencode discovers skills. Linking the
skill is optional — the plugin tool works without it.

## CLI and plugin tool

Read-only CLI surface:

```bash
agent-reach channels
agent-reach version
agent-reach read https://example.com/article
agent-reach <channel> search "query text" --limit 5
```

The plugin registers a direct `agent_reach` tool with the same read-only
actions:

- `action: "channels"` — list available channels.
- `action: "version"` — show the installed CLI version.
- `action: "read"` with `url` — fetch a `http://` or `https://` URL.
- `action: "search"` with `channel`, `query`, and optional `limit` (1–20).

The tool validates inputs before spawning the CLI, rejects values starting with
`-`, and never uses a shell. Management, setup, login/logout, update,
configuration and skill-linking verbs are not exposed. If the optional binary
is not installed, the tool returns:
`optional agent-reach not installed — see docs/agent-reach.md`.
`harness doctor` reports whether the CLI is present (informational only), and
the read-only CLI verbs `agent-reach channels`, `agent-reach version` and
`agent-reach read` are on the shell allowlist; setup, login and channel search
still ask.

## Security and trust notes

- **Owner-run only.** Install, `agent-reach setup`, login and updates are the
  owner's actions; harness never installs or modifies Agent-Reach.
- **Browser sessions and cookies.** Channel login often copies cookies from
  your browser. Treat those cookies as credentials: only log in on a trusted
  machine, understand what Agent-Reach stores/copies, and revoke or clean up
  sessions when done.
- **Third-party endpoints.** Requests may pass through external services such
  as Exa or Jina and their configured backends; queries, URLs and fetched
  pages may be sent to those third parties. Do not send secrets or private
  content through channels you do not trust.
- **Read-only in the plugin.** `agent_reach` only exposes `channels`,
  `version`, `read` and `search`; it never runs shell commands or mutating
  management/login/update actions.
- **No MCP server by default.** Harness calls the CLI as a bounded child
  process with no persistent server; Agent-Reach does not need to be
  registered as an MCP server.
