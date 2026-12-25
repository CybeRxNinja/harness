"""Bundled agent markdown files: native ownership, risk policy rendering."""
import json
import re
import time
from pathlib import Path

from harness.agents import (
    agent_id,
    agents_dir,
    bundled_agents,
    expected_agent_files,
    install_managed_agents,
    render_agent,
    status,
    uninstall_managed_agents,
)


def test_agent_files_are_native_markdown_and_namespaced(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    installed = install_managed_agents()
    assert len(installed) == 14
    assert all(p.name.startswith("harness-") for p in installed)
    assert (agents_dir() / "harness-orchestrator.md").exists()
    assert not (agents_dir() / "orchestrator.md").exists()
    text = (agents_dir() / "harness-orchestrator.md").read_text()
    assert text.startswith("---\n")
    assert 'mode: "primary"' in text
    assert "permissions:" in text
    assert re.search(r'action: "shell", resource: "git push \*", effect: "ask"', text)
    ask_text = (agents_dir() / "harness-ask.md").read_text()
    assert re.search(r'action: "subagent", resource: "\*", effect: "deny"', ask_text)
    plan_text = (agents_dir() / "harness-plan.md").read_text()
    assert re.search(r'action: "edit", resource: "\*", effect: "deny"', plan_text)
    assert re.search(r'action: "external_directory", resource: "\*", effect: "ask"', plan_text)
    assert "You are the ORCHESTRATOR." in text


def test_agent_files_use_json_as_source_of_truth(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    install_managed_agents()
    prompts = [spec.get("prompt", "") for spec in bundled_agents().values()]
    for expected_path, content in expected_agent_files().items():
        assert expected_path.exists(), expected_path
        live = expected_path.read_text()
        assert live == content
    assert {spec.get("mode") for spec in bundled_agents().values()} <= {"primary", "subagent", None}
    assert any(p.startswith("You explore, you do not change anything.") for p in prompts)


def test_agent_file_status_detects_stale_and_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    install_managed_agents()
    msg, ok = status()
    assert ok and "14 harness agents" in msg

    target = agents_dir() / "harness-orchestrator.md"
    target.write_text(target.read_text()[:-30])
    msg, ok = status()
    assert not ok and "STALE" in msg

    target.write_text("changed by user")
    msg, ok = status()
    assert not ok and "STALE" in msg

    target.unlink()
    msg, ok = status()
    assert not ok and "missing 1 harness agent file" in msg

    install_managed_agents()
    msg, ok = status()
    assert ok

    uninstall_managed_agents()
    msg, ok = status()
    assert not ok and "missing 14 harness agent file" in msg


def test_agent_prompts_are_distinct_for_subagents():
    sub = {n: s for n, s in bundled_agents().items() if s.get("mode") == "subagent"}
    want = {"explore", "quick", "deep", "librarian", "plan-consultant",
            "plan-reviewer", "code-reviewer", "test-engineer", "security-auditor"}
    assert set(sub) == want
    prompts = [s["prompt"] for s in sub.values()]
    assert len(set(prompts)) == len(prompts)
    for name, spec in sub.items():
        assert len(spec["prompt"]) > 80
        assert "model" not in spec


def test_orchestrator_prompt_mentions_all_roles():
    orch = bundled_agents()["orchestrator"]["prompt"]
    for role in ("explore", "quick", "deep", "librarian", "plan-consultant",
                 "plan-reviewer", "code-reviewer", "test-engineer",
                 "security-auditor"):
        assert role in orch, role


def test_bundled_json_has_no_model_pins_or_deprecated_tools():
    for name, spec in bundled_agents().items():
        assert "tools" not in spec, name
        assert "model" not in spec, name
        perms = spec.get("permission", {})
        assert isinstance(perms, dict), name
        bash = perms.get("bash")
        assert bash != "deny", name


def test_rendered_permissions_map_v2_actions_without_overriding_env_guard():
    # opencode prepends its base policy (including `read *.env -> ask`) before
    # agent rules; an implicit `read * -> allow` here would override that guard.
    for path, content in expected_agent_files().items():
        head = content.split("---", 2)[1]
        for line in head.splitlines():
            if not line.strip().startswith("- {action:"):
                continue
            assert not re.search(r'action: "(read|glob|grep)", resource: "\*", effect: "allow"', line), (path.name, line)
    rendered = render_agent("probe", {"permission": {
        "question": "allow", "write": "allow", "patch": "deny",
    }})
    head = rendered.split("---", 2)[1]
    assert '  - {action: "question", resource: "*", effect: "allow"}' in head
    assert '  - {action: "write", resource: "*", effect: "allow"}' in head
    assert '  - {action: "patch", resource: "*", effect: "deny"}' in head
    # JSON shorthand still maps task -> subagent.
    shorthand = render_agent("probe", {"permission": {"task": "deny"}})
    assert '  - {action: "subagent", resource: "*", effect: "deny"}' in shorthand


def test_orchestrator_allows_low_risk_project_edits_and_asks_for_sensitive_paths():
    files = expected_agent_files()
    orch = next(c for p, c in files.items() if p.name == "harness-orchestrator.md")
    head = orch.split("---", 2)[1]
    assert '  - {action: "edit", resource: "*", effect: "allow"}' in head
    assert '  - {action: "external_directory", resource: "*", effect: "ask"}' in head
    for resource in ("*.env", "*.ssh/*", "*.aws/*", "*id_rsa*", "*.netrc",
                     "*.git/config", "*.github/workflows/*"):
        assert f'  - {{action: "edit", resource: "{resource}", effect: "ask"}}' in head, resource
    for resource in ("*.ssh/*", "*.aws/*", "*id_rsa*", "*.netrc",
                     "*.git/config", "*.github/workflows/*"):
        assert f'  - {{action: "read", resource: "{resource}", effect: "ask"}}' in head, resource
    # `.env.example` stays allowed after the `.env.*` ask (last match wins).
    assert head.index('resource: "*.env.*", effect: "ask"') < head.index(
        'resource: "*.env.example", effect: "allow"')
    # read-only agents keep their hard edit deny and do not get a later ask.
    plan = next(c for p, c in files.items() if p.name == "harness-plan.md")
    plan_head = plan.split("---", 2)[1]
    assert '  - {action: "edit", resource: "*", effect: "deny"}' in plan_head
    assert '  - {action: "edit", resource: "*.env", effect: "ask"}' not in plan_head


def test_agent_files_never_pin_a_model(tmp_path, monkeypatch):
    """Every agent inherits the model the live session runs.

    A `model:` line in a generated file would silently override the owner's
    choice, so no agent file — primary or subagent — may carry one, and the
    description carries no tier/free badge. Model choice lives in opencode.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    files = expected_agent_files()
    assert files
    for path, content in files.items():
        head = content.split("---", 2)[1]
        assert "model:" not in head, path.name
        assert "\u00b7 free" not in head, path.name


def test_agent_files_carry_the_v2_identity_colour(tmp_path, monkeypatch):
    """opencode v2's `color:` agent option is emitted for all 12 agents.

    v2 accepts a six-digit hex on an agent (frontmatter or `agents.<id>.color`)
    and uses it to colour the agent in the UI. The bundled JSON is the source
    of truth; render_agent validates the value before writing, so a bad palette
    entry is dropped rather than installed as unusable frontmatter.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    install_managed_agents()
    files = sorted(agents_dir().glob("harness-*.md"))
    assert len(files) == 14
    for path in files:
        head = path.read_text().split("---", 2)[1]
        assert re.search(r'^color: "#[0-9a-f]{6}"$', head, re.M), f"{path.name} has no v2 colour"
        assert "permissions:" in head


def test_a_broken_package_never_prunes_the_agent_directory(tmp_path, monkeypatch):
    """expected_agent_files() is empty only when the bundled JSON is unreadable.
    Installing in that state must not read "nothing expected" as "delete all",
    and a normal install leaves no temp files behind."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    import harness.agents as A
    install_managed_agents()
    before = sorted(p.name for p in agents_dir().glob("harness-*.md"))
    assert before and not list(agents_dir().glob("*.tmp"))
    monkeypatch.setattr(A, "bundled_agents", lambda: {})
    assert A.install_managed_agents() == []
    assert sorted(p.name for p in agents_dir().glob("harness-*.md")) == before
