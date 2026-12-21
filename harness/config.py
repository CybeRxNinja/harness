"""Config layers: defaults < ~/.harness/harness.jsonc < .opencode/harness.jsonc < env/flags.

JSONC supported (// and /* */ comments, trailing commas).
Project layer can never touch USER_ONLY_KEYS.
All writes are validated, backed up, atomic.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from .paths import opencode_default_model, project_config_file, state_file
from .pipeline import DEFAULT_PIPELINE, effective as _pipeline_plan

USER_ONLY_KEYS = ("secrets", "token", "trusted_project_dirs", "mcp_env_allowlist", "security")
# Keys that belonged to the retired model router. They are stripped on load
# (an old config keeps working) and refused on write (a new one cannot set a
# knob nothing reads).
REMOVED_MODEL_KEYS = ("routes", "pin_agents", "council", "prefer_free",
                      "fallback_to_verified", "health_ttl_s",
                      "check_timeout_s", "check_candidates", "judge_timeout_s")


def owner_model(cfg: dict, root: str | Path | None = None) -> tuple[str, str]:
    """The ONE model this session runs on, and where the choice came from.

    Live `HARNESS_SESSION_MODEL` when the plugin read the session row, then
    `models.model`, then the user's `HARNESS_MODEL`, then the `model` opencode
    itself runs with, then the latest opencode root-session model and the TUI's
    recent model. Every harness agent and subagent inherits it — there is no
    per-role routing. (`"", ""` means no model is configured anywhere.)

    `root` scopes the `opencode.json` probe to the project being planned, so
    an explicit `--root` does not read the caller's cwd by mistake.
    """
    # The live session's selected model is the strongest signal: the user can
    # switch models in the TUI without editing opencode.json, and every
    # subagent must follow that choice. The plugin reads it from opencode's
    # session row and passes it here; a bare CLI route has no session and falls
    # through to the configured model.
    session = os.environ.get("HARNESS_SESSION_MODEL", "").strip()
    if session:
        return session, "session"
    explicit = str(((cfg or {}).get("models") or {}).get("model") or "").strip()
    if explicit:
        return explicit, "models.model"
    prof = str((cfg or {}).get("model_profile") or "").strip()
    if "/" in prof:  # HARNESS_MODEL=provider/model
        return prof, "HARNESS_MODEL"
    default = opencode_default_model(root)
    if default:
        return default, "opencode.json"
    # Lazy import: models.py imports config at module import time.
    from .models import _recent_default, last_session_model
    last = last_session_model()
    if last:
        return last, "last-session"
    recent = _recent_default()
    if recent:
        return recent, "recent"
    return "", ""

# Every key here is read by code. Keys that nothing read (a per-agent `tools`
# matrix, `tui.theme`/`side_width`, `mcp.max_servers`, `security.allow_remote_sec`
# and a per-category `reasoning`/`max_turns` payload) are gone: config a user can
# set that changes nothing is worse than no config, because it reads as a knob.
DEFAULT_CONFIG: dict = {
    # only a `provider/model` id here does anything (HARNESS_MODEL); every agent
    # otherwise inherits the user's opencode default model
    "model_profile": "",
    "budgets": {"max_turns": 25, "max_tokens": 120000, "max_cost_usd": 2.0,
                "max_parallel": 2, "max_depth": 1, "worker_timeout_s": 600},
    # the documented spawn intents; nothing in code validates against this list
    # (intents() reads it and `harness doctor` reports it) — the agents route
    # by subagent type, not by category
    "categories": ["quick", "deep", "ultrabrain", "visual", "writing",
                   "unspecified-low", "unspecified-high"],
    "skills": {"write_approval": True, "disabled": ["reverse-*"],
               "external_dirs": ["~/.agents/skills"], "create_dir": ""},
    "memory": {"enabled": True, "cap_lines": 200, "retention_days": 30,
               "max_facts": 2000},
    "mcp": {"servers": {}},
    # Where the opencode plugin may act. "project" (default) activates only in a
    # project that opted in (a `.opencode/harness.jsonc`, or the `.opencode/harness/`
    # state dir a harness command creates); "global" keeps it on in every
    # session; "off" never activates. Without this the plugin replaced the
    # default agent and registered its tools in unrelated opencode projects.
    "plugin": {"scope": "project"},
    # The ONE model every agent inherits. Empty means "the model this session
    # already runs on" (opencode.json's `model`, or HARNESS_MODEL). There is no
    # per-role routing and no model pinning: agent files carry no `model:` and
    # the orchestrator never passes one on a dispatch, so a worker can never
    # run a different model than the orchestrator.
    "models": {
        "model": "",
        # the model list re-syncs at most this often (6h)
        "sync_ttl_s": 21600,
        # usage ledger retention (tokens/cost only — never message text)
        "usage_days": 7,
        "usage_ledger_cap": 20000,
    },
    # The per-project stage plan the orchestrator reads at task start. The
    # five ids are semantic and always run in this order; a project layer may
    # disable a stage, change its workers, narrow the planning triggers, set
    # and cap the spawn budget. See harness/pipeline.py.
    "pipeline": DEFAULT_PIPELINE,
    "security": {"shell_allowlist": ["git", "pytest", "python", "python3", "npm",
                                      "npx", "rg", "grep", "ls", "cat", "bun",
                                      "node", "uv"]},
    # Secret Broker config: user-only, default enabled, fail-open.
    # `exec_enabled` gates the `secret_exec` native tool (curl only).
    "secrets": {"enabled": True, "redact_output": True, "exec_enabled": True},
}

# Agent-mutable top-level keys. Everything else needs human CLI.
# NOTE: there is intentionally no "router" section (retired) and no model
# chains: every agent inherits the user's configured opencode default model.
MUTABLE_TOP = {"model_profile", "budgets", "categories", "skills", "memory",
               "mcp", "models", "pipeline", "plugin"}

# The intent list, with the legacy dict shape (categories.<name>.{reasoning,
# max_turns}) still accepted so an existing harness.jsonc keeps loading.
def intents(cfg: dict) -> list[str]:
    cats = cfg.get("categories")
    if isinstance(cats, dict):
        return sorted(cats)
    if isinstance(cats, (list, tuple)):
        return [str(c) for c in cats]
    return list(DEFAULT_CONFIG["categories"])


def _strip_jsonc(text: str) -> str:
    """Strip `//`/`/* */` comments and trailing commas outside JSON strings.

    A blind regex cannot do this: `"a // b"`, `"a /* x */ c"` and `"v,}"` are
    string values, not comments or trailing commas. Scan with string/escape
    state instead; a quote escaped by a backslash stays inside the string.
    """
    out: list[str] = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] not in "\r\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i = i + 2 if i + 1 < n else n
                continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)

    # Pass 2: drop a comma only when the next non-space char closes `}` or `]`.
    out = []
    i, n = 0, len(cleaned)
    in_string = False
    while i < n:
        ch = cleaned[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(cleaned[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and cleaned[j] in " \t\r\n":
                j += 1
            if j < n and cleaned[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _load_jsonc(path: Path) -> dict:
    try:
        return json.loads(_strip_jsonc(path.read_text()))
    except FileNotFoundError:
        return {}
    except Exception as e:
        raise ValueError(f"bad config {path}: {e}")


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def user_dir() -> Path:
    return Path(os.environ.get("HARNESS_HOME", str(Path.home() / ".harness")))


def load_config(project_dir: str | Path = ".") -> tuple[dict, dict]:
    """Returns (effective, layers_info). Never raises on missing files.

    A malformed layer is also non-fatal: it is skipped, its message lands in
    `info["errors"]`, and a one-line warning goes to stderr so the bad file is
    noticed without bricking every command (including the one that repairs it).
    """
    proj = Path(project_dir).resolve()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    info: dict = {"user": None, "project": None, "errors": []}
    ufile = user_dir() / "harness.jsonc"
    try:
        udata = _load_jsonc(ufile)
    except ValueError as e:
        info["errors"].append(str(e))
        print(f"harness: {e}", file=sys.stderr)
    else:
        if udata:
            # strip user-only violations silently (project can't set them anyway)
            cfg = _deep_merge(cfg, udata)
            info["user"] = str(ufile)
    # walk from proj up to $HOME for .opencode/harness.jsonc (nearest wins)
    home = Path.home()
    chain: list[Path] = []
    cur = proj
    while True:
        cand = project_config_file(cur)
        if cand.exists():
            chain.append(cand)
        if cur == home or cur == cur.parent or cur == Path("/"):
            break
        cur = cur.parent
    for cand in reversed(chain):  # farthest first so nearest wins
        try:
            pdata = _load_jsonc(cand)
        except ValueError as e:
            info["errors"].append(str(e))
            print(f"harness: {e}", file=sys.stderr)
            continue
        # enforce user-only invariant
        for k in USER_ONLY_KEYS:
            pdata.pop(k, None)
        cfg = _deep_merge(cfg, pdata)
        info["project"] = str(cand)
    # env overrides (non-secret routing prefs only)
    if os.environ.get("HARNESS_MODEL"):
        cfg["model_profile"] = os.environ["HARNESS_MODEL"]
    models = cfg.get("models")
    if isinstance(models, dict):
        for key in REMOVED_MODEL_KEYS:
            models.pop(key, None)
    # Retired dead knob: old configs keep loading, without carrying it forward.
    cfg.pop("compress", None)
    return cfg, info


def plugin_scope(cfg: dict) -> str:
    """`plugin.scope` normalized to project|global|off (default: project)."""
    raw = str(((cfg or {}).get("plugin") or {}).get("scope") or "project").strip().lower()
    return raw if raw in ("project", "global", "off") else "project"


def project_config_files(project_dir: str | Path) -> list[Path]:
    """Every `.opencode/harness.jsonc` from the project up to $HOME, farthest first."""
    proj = Path(project_dir).resolve()
    home = Path.home()
    chain: list[Path] = []
    cur = proj
    while True:
        cand = project_config_file(cur)
        if cand.exists():
            chain.append(cand)
        if cur == home or cur == cur.parent or cur == Path("/"):
            break
        cur = cur.parent
    return list(reversed(chain))


def project_opted_in(project_dir: str | Path) -> bool:
    """True when this project carries harness config or state.

    The plugin parses the same two signals in TS (`pluginGate`): a project
    config file, or the state dir an earlier harness command created. Nothing
    else — a directory nobody opted into must keep its own default agent and
    tool list.
    """
    root = Path(project_dir).resolve()
    if project_config_files(root):
        return True
    return (root / ".opencode" / "harness").is_dir()


def plugin_active(project_dir: str | Path, cfg: dict) -> tuple[bool, str]:
    """(active?, why) for the plugin in `project_dir` under this config."""
    scope = plugin_scope(cfg)
    if scope == "off":
        return False, "plugin.scope=off"
    if scope == "global":
        return True, "plugin.scope=global"
    if project_opted_in(project_dir):
        return True, "project opt-in"
    return False, "no project opt-in — run `harness plugin enable` here"


def _check_mutable(path: str) -> None:
    top = path.split(".")[0]
    if top not in MUTABLE_TOP:
        raise PermissionError(
            f"{top!r} is not agent-mutable (needs human `harness config set`). Mutable: {sorted(MUTABLE_TOP)}"
        )
    if "api_key" in path or "secret" in path or "token" in path:
        raise PermissionError("secrets must be set via `harness setup` or env vars, never via chat/config_set")


def get(cfg: dict, path: str):
    cur: object = cfg
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(f"unknown config path: {path}")
        cur = cur[part]
    return cur


def set_value(project_dir: str | Path, path: str, value, scope: str = "user") -> str:
    """Validate, backup, write atomically. Returns a one-line diff summary.

    Both scopes write exactly where load_config() reads: the user file
    (~/.harness/harness.jsonc) and the nearest existing project file
    (<root>/.opencode/harness.jsonc), falling back to the resolved project
    root when no ancestor carries a project layer yet.
    """
    _check_mutable(path)
    if scope not in ("user", "project"):
        raise ValueError("scope must be user|project")
    top = path.split(".")[0]
    if scope == "project" and top in USER_ONLY_KEYS:
        # load_config() strips these from the project layer, so accepting the
        # write here would look like it worked and change nothing
        raise PermissionError(f"{top!r} is user-only; use --scope user")
    if scope == "project":
        existing = project_config_files(project_dir)
        dest = existing[-1] if existing else project_config_file(project_dir)
    else:
        dest = user_dir() / "harness.jsonc"
    dest.parent.mkdir(parents=True, exist_ok=True)
    old_data = _load_jsonc(dest) if dest.exists() else {}
    old_data.pop("compress", None)  # retired knob: a rewrite drops it
    if dest.exists():
        # project backups belong to the state dir of the project that owns the
        # target file (.gitignore / AGENTS.md only cover .opencode/harness/
        # backups/); the user copy stays beside its file.
        bdir = (state_file(dest.parent.parent, "backups") if scope == "project"
                else dest.parent / "backups")
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = time.time_ns()
        backup = bdir / f"harness-{stamp}.jsonc"
        while backup.exists():
            stamp += 1
            backup = bdir / f"harness-{stamp}.jsonc"
        shutil.copy2(dest, backup)

    parts = path.split(".")
    node = old_data
    for p in parts[:-1]:
        node = node.setdefault(p, {})
        if not isinstance(node, dict):
            raise ValueError(f"cannot descend into non-object at {p}")
    data = _apply(old_data, parts, value)

    # validate the result as it will be read (defaults + this file)
    _validate(_deep_merge(json.loads(json.dumps(DEFAULT_CONFIG)), data))
    tmp = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=dest.parent, delete=False,
        prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with tmp:
            tmp.write(json.dumps(data, indent=2) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, dest)
    except BaseException:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise
    return diff_text(path, value)


def _require_int(where: str, value, minimum: int = 1) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{where} must be an int >= {minimum}")


def _section(cfg: dict, name: str) -> dict:
    value = cfg.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _validate(cfg: dict) -> None:
    """Structural checks on the merged config — the last gate before a write.

    Known sections are closed: an unknown nested key is refused so a typo or a
    retired knob fails the write instead of being stored unread. Map-valued
    sections keep arbitrary names: `mcp.servers` keys are server names and a
    legacy dict `categories` keys are intent names.
    """
    budgets = _section(cfg, "budgets")
    known_budgets = {"max_turns", "max_tokens", "max_cost_usd", "max_parallel",
                     "max_depth", "worker_timeout_s"}
    for key in sorted(set(budgets) - known_budgets):
        raise ValueError(f"budgets.{key} is not a known key")
    for key in ("max_turns", "max_tokens", "max_parallel", "worker_timeout_s"):
        if key in budgets:
            _require_int(f"budgets.{key}", budgets[key])
    if "max_depth" in budgets:
        _require_int("budgets.max_depth", budgets["max_depth"], 0)
    if "max_cost_usd" in budgets:
        v = budgets["max_cost_usd"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ValueError("budgets.max_cost_usd must be a number >= 0")

    cats = cfg.get("categories")
    if cats is not None and not isinstance(cats, (list, dict)):
        raise ValueError("categories must be a list of intent names")

    memory = _section(cfg, "memory")
    known_memory = {"enabled", "cap_lines", "retention_days", "max_facts"}
    for key in sorted(set(memory) - known_memory):
        raise ValueError(f"memory.{key} is not a known key")
    if "enabled" in memory and not isinstance(memory["enabled"], bool):
        raise ValueError("memory.enabled must be true or false")
    for key in ("cap_lines", "retention_days", "max_facts"):
        if key in memory:
            _require_int(f"memory.{key}", memory[key])

    skills = _section(cfg, "skills")
    known_skills = {"disabled", "write_approval", "create_dir", "external_dirs"}
    for key in sorted(set(skills) - known_skills):
        raise ValueError(f"skills.{key} is not a known key")
    if "write_approval" in skills and not isinstance(skills["write_approval"], bool):
        raise ValueError("skills.write_approval must be true or false")
    for key in ("disabled", "external_dirs"):
        if key in skills:
            value = skills[key]
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise ValueError(f"skills.{key} must be a list of strings")
    if "create_dir" in skills and not isinstance(skills["create_dir"], str):
        raise ValueError("skills.create_dir must be a string")

    plugin = _section(cfg, "plugin")
    for key in sorted(set(plugin) - {"scope"}):
        raise ValueError(f"plugin.{key} is not a known key")
    if "scope" in plugin:
        scope = plugin["scope"]
        if not isinstance(scope, str) or scope.strip().lower() not in (
                "project", "global", "off"):
            raise ValueError('plugin.scope must be "project", "global" or "off"')

    mcp = _section(cfg, "mcp")
    for key in sorted(set(mcp) - {"servers"}):
        raise ValueError(f"mcp.{key} is not a known key")
    if not isinstance(mcp.get("servers", {}), dict):
        raise ValueError("mcp.servers must be an object")

    models = _section(cfg, "models")
    for key in REMOVED_MODEL_KEYS:
        if key in models:
            raise ValueError(f"models.{key} was removed with the model router: "
                             "every agent inherits the session model")
    known_models = {"model", "sync_ttl_s", "usage_days", "usage_ledger_cap"}
    for key in sorted(set(models) - known_models - set(REMOVED_MODEL_KEYS)):
        raise ValueError(f"models.{key} is not a known key")
    chosen = models.get("model")
    if chosen not in (None, ""):
        if not isinstance(chosen, str) or "/" not in chosen:
            raise ValueError("models.model must be a provider/model id")
    if "sync_ttl_s" in models:
        _require_int("models.sync_ttl_s", models["sync_ttl_s"], 0)
    for key in ("usage_days", "usage_ledger_cap"):
        if key in models:
            _require_int(f"models.{key}", models[key])
    # The stage plan is validated through the same resolver the CLI and the
    # plugin read, so a bad project override fails the write, not the session.
    _pipeline_plan(cfg)


def _apply(data: dict, parts: list[str], value) -> dict:
    import copy
    out = copy.deepcopy(data)
    node = out
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value
    return out


def diff_text(path: str, value) -> str:
    return f"~ {path} = {json.dumps(value)[:500]}"


def redact(cfg: dict) -> dict:
    import copy, re as _re
    out = copy.deepcopy(cfg)
    blob = json.dumps(out)
    blob = _re.sub(r"(sk-[A-Za-z0-9-_]{4})[A-Za-z0-9-_]+", r"\1***", blob)
    blob = _re.sub(r"(xoxb-[A-Za-z0-9-]{4})[A-Za-z0-9-]+", r"\1***", blob)
    return json.loads(blob)
