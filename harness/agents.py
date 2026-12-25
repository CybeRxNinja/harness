"""Render the bundled Harness agents as native Markdown config files.

Harness used to merge agents into ~/.config/opencode/opencode.json. That made
the user's default config a Harness-generated surface. These files are a
lower-churn alternative:

- every file starts with `harness-`, so ownership is visible;
- permissions are generated from risk.py at install time;
- uninstall deletes exactly the harness-* files;
- the user's opencode.json is never read for writing or modified.
"""
from __future__ import annotations

import json
from pathlib import Path

from .paths import opencode_config_dir

PREFIX = "harness-"


def bundled_agents() -> dict:
    """Read the packaged agent definitions without importing the CLI."""
    try:
        from importlib.resources import files as _rf
        text = _rf("harness").joinpath("harness-opencode.json").read_text()
        data = json.loads(text)
        if isinstance(data.get("agent"), dict):
            return data["agent"]
    except Exception:
        pass
    cands = [
        Path(__file__).resolve().parent / "harness-opencode.json",
        Path(__file__).resolve().parent.parent / "harness" / "harness-opencode.json",
    ]
    for cand in cands:
        try:
            return json.loads(cand.read_text())["agent"]
        except Exception:
            continue
    return {}


def agents_dir() -> Path:
    return opencode_config_dir() / "agents"


def agent_id(name: str) -> str:
    return f"{PREFIX}{name}"


# Agents opencode provides itself: a plan may name them with no harness-* file.
BUILTIN_ROLES = frozenset({"general", "build", "plan"})


def installed_roles() -> set[str]:
    """Worker roles whose harness-<role>.md file is present in the agents dir."""
    return {p.stem[len(PREFIX):] for p in agents_dir().glob(f"{PREFIX}*.md")
            if p.is_file()}


def _render_perms(perm: dict | None) -> list[str]:
    if not isinstance(perm, dict):
        perm = {}
    from . import risk as _risk
    if "bash" not in perm:
        perm = dict(perm)
        perm["bash"] = _risk.bash_permission_map()
    out = ["permissions:"]
    # No implicit read/glob/grep allows here: opencode prepends its own base
    # policy (including `read *.env -> ask`) before agent rules, so a later
    # `read * -> allow` from this file would override that guard.
    for action, effect in perm.items():
        if action == "bash" and isinstance(effect, dict):
            for resource, e in effect.items():
                out.append(f"  - {{action: \"shell\", resource: \"{resource}\", effect: \"{e}\"}}")
            continue
        mapped = "subagent" if action == "task" else action
        if isinstance(effect, str) and mapped in {
            "edit", "read", "glob", "grep", "webfetch", "websearch",
            "external_directory", "subagent", "shell", "skill",
            "question", "write", "patch",
        }:
            out.append(f"  - {{action: \"{mapped}\", resource: \"*\", effect: \"{effect}\"}}")
    # Path-scoped sensitive guards go last (opencode matches last-rule-wins).
    # A deny floor (`edit: deny` on read-only agents) stays untouched: a later
    # ask would turn the deny into a prompt.
    def denied(action: str) -> bool:
        return isinstance(perm.get(action), str) and perm[action].strip().lower() == "deny"
    if not denied("edit"):
        for resource, effect in _risk.sensitive_file_rules("edit"):
            out.append(f"  - {{action: \"edit\", resource: \"{resource}\", effect: \"{effect}\"}}")
    if not denied("read"):
        for resource, effect in _risk.sensitive_file_rules("read"):
            out.append(f"  - {{action: \"read\", resource: \"{resource}\", effect: \"{effect}\"}}")
    return out or []


def render_agent(name: str, spec: dict) -> str:
    """One agent as opencode markdown.

    No `model:` line is ever written: every agent inherits the model the live
    session runs, so a worker can never drift to a different one.
    """
    desc = str(spec.get("description", ""))
    lines = ["---", f"description: {json.dumps(desc, ensure_ascii=False)}"]
    mode = spec.get("mode")
    if mode:
        lines.append(f"mode: {json.dumps(str(mode))}")
    # opencode v2 agent option: a six-digit hex the UI uses to colour the
    # agent. Validated here so a bad palette entry is dropped, not installed
    # as an unusable frontmatter value.
    color = str(spec.get("color", "") or "")
    if len(color) == 7 and color.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in color[1:]):
        lines.append(f"color: {json.dumps(color)}")
    lines.extend(_render_perms(spec.get("permission")))
    lines.extend(["---", ""])
    prompt = str(spec.get("prompt", "") or "").rstrip()
    if prompt:
        lines.append(prompt)
        lines.append("")
    return "\n".join(lines)


def expected_agent_files(root: str | Path = ".") -> dict[Path, str]:
    out: dict[Path, str] = {}
    for name, spec in bundled_agents().items():
        out[agents_dir() / f"{agent_id(name)}.md"] = render_agent(name, spec)
    return out


def install_managed_agents(root: str | Path = ".") -> list[Path]:
    installed: list[Path] = []
    files = expected_agent_files(root)
    if not files:
        # expected_agent_files is empty only when the bundled JSON cannot be
        # read (a broken package). Pruning on that would delete every managed
        # agent — the one failure this function must never cause.
        return []
    target = agents_dir()
    target.mkdir(parents=True, exist_ok=True)
    for path, content in files.items():
        existed = path.exists()
        if not existed or path.read_text(errors="replace") != content:
            # Temp + rename: a crash mid-write cannot leave opencode loading a
            # half-written agent prompt. Reuse the shared atomic writer.
            from .skillpack import atomic_write
            atomic_write(path, content)
        installed.append(path)
    # Prune only Harness-managed files from an older package layout.
    for path in target.glob(f"{PREFIX}*.md"):
        if path not in installed:
            path.unlink(missing_ok=True)
    return installed


def uninstall_managed_agents() -> list[Path]:
    removed: list[Path] = []
    for path in agents_dir().glob(f"{PREFIX}*.md"):
        if path.is_file():
            path.unlink()
            removed.append(path)
    return removed


def status(root: str | Path = ".") -> tuple[str, bool]:
    expected = expected_agent_files(root)
    if not expected:
        return "harness agents unreadable from the package", False
    missing = [p.name for p in expected if not p.exists()]
    stale = [p.name for p in expected if p.exists() and p.read_text(errors="replace") != expected[p]]
    if missing:
        return f"{agents_dir()} missing {len(missing)} harness agent file(s): {', '.join(sorted(missing))} — re-run: harness init", False
    if stale:
        return f"{agents_dir()} — STALE: {', '.join(sorted(stale))}; re-run: harness init", False
    return f"{agents_dir()} ({len(expected)} harness agents)", True
