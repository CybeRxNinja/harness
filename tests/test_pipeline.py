"""The stage plan is per project: defaults, project overrides and validation."""
import json
from pathlib import Path

import pytest


def _project(tmp_path, monkeypatch, name="proj"):
    # tmp_path as HOME stops the project-config ancestor walk at tmp_path,
    # before this repo's own .opencode/harness.jsonc.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "no-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    monkeypatch.delenv("HARNESS_OPENCODE_DB", raising=False)
    monkeypatch.delenv("HARNESS_SESSION_MODEL", raising=False)
    root = tmp_path / name
    root.mkdir()
    return root


def _write_pipeline(root: Path, pipeline: dict) -> None:
    path = root / ".opencode" / "harness.jsonc"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pipeline": pipeline}))


def test_default_plan_is_the_five_stages_in_order(tmp_path, monkeypatch):
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    cfg, info = load_config(root)
    doc = effective(cfg, info, root)

    assert [s["id"] for s in doc["stages"]] == [
        "triage", "plan", "build", "verify", "report"]
    assert [s["order"] for s in doc["stages"]] == [1, 2, 3, 4, 5]
    plan = next(s for s in doc["stages"] if s["id"] == "plan")
    assert plan["enabled"] == "auto"
    assert "council" not in plan
    assert plan["workers"] == ["plan-consultant", "plan-reviewer"]
    verify = next(s for s in doc["stages"] if s["id"] == "verify")
    assert verify["workers"] == ["test-engineer"]
    assert verify["optional"] == ["code-reviewer"]
    assert doc["max_spawns"] == 8
    assert doc["model"] == ""
    assert [t["id"] for t in doc["plan_when"]] == [
        "multi_file", "ambiguous", "interface", "security", "hard_to_undo"]
    assert "1. triage — orchestrator (no spawn)" in doc["summary"]
    assert "model: unresolved" in doc["summary"]
    assert "spawn budget: 8" in doc["summary"]


def test_the_plan_names_dispatchable_agent_ids(tmp_path, monkeypatch):
    """A stage role is a config label; the summary must print what is spawned.

    `test-engineer` does not exist as an agent id (the installed file is
    `harness-test-engineer.md`), so a plan that printed the bare role led a
    literal dispatch to a failed spawn — and `--check` hid it by validating the
    same bare role.
    """
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    cfg, info = load_config(root)
    doc = effective(cfg, info, root)
    plan = next(s for s in doc["stages"] if s["id"] == "plan")
    verify = next(s for s in doc["stages"] if s["id"] == "verify")
    build = next(s for s in doc["stages"] if s["id"] == "build")
    assert plan["dispatch"] == ["harness-plan-consultant", "harness-plan-reviewer"]
    assert verify["dispatch"] == ["harness-test-engineer"]
    assert verify["optional_dispatch"] == ["harness-code-reviewer"]
    assert build["dispatch"] == ["general"], "a builtin keeps its own id"
    assert "harness-test-engineer" in doc["summary"]
    assert "test-engineer" not in doc["summary"].replace("harness-test-engineer", "")


def test_a_project_override_touches_only_what_it_names(tmp_path, monkeypatch):
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    _write_pipeline(root, {
        "stages": {
            "plan": {"enabled": False},
            "build": {"workers": ["general"], "note": "keep the diff small"},
            "verify": {"enabled": False},
        },
        "plan_when": ["security"],
        "max_spawns": 4,
    })
    cfg, info = load_config(root)
    doc = effective(cfg, info, root)

    plan = next(s for s in doc["stages"] if s["id"] == "plan")
    build = next(s for s in doc["stages"] if s["id"] == "build")
    verify = next(s for s in doc["stages"] if s["id"] == "verify")
    triage = next(s for s in doc["stages"] if s["id"] == "triage")
    assert plan["enabled"] is False
    assert build["enabled"] is True and build["note"] == "keep the diff small"
    assert verify["enabled"] is False
    assert triage["enabled"] is True, "a partial override must inherit the other stages"
    assert [t["id"] for t in doc["plan_when"]] == ["security"]
    assert doc["max_spawns"] == 4
    assert "2. plan — SKIPPED" in doc["summary"]
    assert "plan when: disabled" in doc["summary"]
    assert "note: keep the diff small" in doc["summary"]
    assert str(root / ".opencode" / "harness.jsonc") in doc["summary"]


def test_the_plan_carries_the_owner_model(tmp_path, monkeypatch):
    """`models.model` belongs to the plan, so a change to it re-renders the plan.

    The sidebar caches the document by config mtime+size; unless the document
    itself contains the model, a `models.model`-only edit still looks stale.
    """
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    path = root / ".opencode" / "harness.jsonc"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"models": {"model": "acme/reason-9"}}))

    cfg, info = load_config(root)
    doc = effective(cfg, info, root)
    assert doc["model"] == "acme/reason-9"
    assert "model: acme/reason-9" in doc["summary"]

    # the same layer, one key changed: the document moves with it
    path.write_text(json.dumps({"models": {"model": "other/fast-1"}}))
    cfg, info = load_config(root)
    again = effective(cfg, info, root)
    assert again["model"] == "other/fast-1"
    assert again["summary"] != doc["summary"]


def test_the_plan_defaults_to_the_session_model(tmp_path, monkeypatch):
    """Empty `models.model` is not 'no model': it is the model opencode runs.

    The plan feeds the sidebar and the orchestrator, so it must name the same
    model `models route` dispatches instead of claiming the tier router.
    """
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    cfgdir = tmp_path / "cfg"
    (cfgdir / "opencode").mkdir(parents=True)
    (cfgdir / "opencode" / "opencode.json").write_text(
        json.dumps({"model": "acme/session-1"}))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfgdir))

    cfg, info = load_config(root)
    doc = effective(cfg, info, root)
    assert doc["model"] == "acme/session-1"
    assert doc["model_source"] == "opencode.json"
    assert "model: acme/session-1 (from opencode.json)" in doc["summary"]


def test_the_plan_reads_the_model_from_the_project_root_not_cwd(
        tmp_path, monkeypatch):
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-cfg"))
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "opencode.json").write_text(json.dumps({"model": "cwd/model"}))
    (root / "opencode.json").write_text(json.dumps({"model": "root/model"}))
    monkeypatch.chdir(cwd)

    cfg, info = load_config(root)
    doc = effective(cfg, info, root)
    assert doc["model"] == "root/model"
    assert doc["model_source"] == "opencode.json"
    assert "model: root/model (from opencode.json)" in doc["summary"]


def test_another_project_keeps_the_default_plan(tmp_path, monkeypatch):
    """Per project means per project: a sibling checkout must not inherit it."""
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch, "one")
    _write_pipeline(root, {"stages": {"plan": {"enabled": True}},
                           "max_spawns": 2})
    sibling = tmp_path / "two"
    sibling.mkdir()

    got, info = load_config(root)
    one = effective(got, info, root)
    got, info = load_config(sibling)
    two = effective(got, info, sibling)

    assert one["max_spawns"] == 2
    assert next(s for s in one["stages"] if s["id"] == "plan")["enabled"] is True
    assert two["max_spawns"] == 8
    assert next(s for s in two["stages"] if s["id"] == "plan")["enabled"] == "auto"


def test_config_set_writes_the_project_layer_only(tmp_path, monkeypatch):
    from harness.config import load_config, set_value
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    set_value(root, "pipeline.stages.plan.enabled", False, "project")
    data = json.loads((root / ".opencode" / "harness.jsonc").read_text())
    assert data == {"pipeline": {"stages": {"plan": {"enabled": False}}}}

    cfg, info = load_config(root)
    doc = effective(cfg, info, root)
    assert next(s for s in doc["stages"] if s["id"] == "plan")["enabled"] is False

    # the same project's user layer is untouched
    assert not (tmp_path / "home" / "harness.jsonc").exists()


@pytest.mark.parametrize("pipeline", [
    {"stages": {"verfiy": {}}},
    {"stages": {"build": {"enabled": "auto"}}},
    {"stages": {"plan": {"enabled": 0}}},
    {"stages": {"plan": {"enabled": 1}}},
    {"stages": {"plan": {"enabled": "always"}}},
    {"stages": {"plan": {"workers": []}}},
    {"stages": {"build": {"optional": ["code-reviewer"]}}},
    {"stages": {"plan": {"council": "sometimes"}}},
    {"stages": {"build": {"workers": ["general", "general"]}}},
    {"stages": {"build": {"note": "x" * 501}}},
    {"plan_when": ["whenever"]},
    {"max_spawns": 0},
])
def test_bad_stage_config_is_refused(tmp_path, monkeypatch, pipeline):
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    _write_pipeline(root, pipeline)
    cfg, info = load_config(root)
    with pytest.raises(ValueError):
        effective(cfg, info, root)


def test_config_set_refuses_a_bad_stage_value(tmp_path, monkeypatch):
    from harness.config import set_value

    root = _project(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        set_value(root, "pipeline.stages.plan.enabled", "sometimes", "project")
    with pytest.raises(ValueError):
        set_value(root, "pipeline.stages.plan.nope", True, "project")
    assert not (root / ".opencode" / "harness.jsonc").exists()


@pytest.mark.parametrize("value", [0, 1, None, "always"])
def test_plan_enabled_refuses_non_bool_non_auto_and_writes_nothing(
        tmp_path, monkeypatch, value):
    from harness.config import set_value

    root = _project(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        set_value(root, "pipeline.stages.plan.enabled", value, "project")
    assert not (root / ".opencode" / "harness.jsonc").exists()


def test_plan_enabled_reports_boolean_and_auto_in_json(tmp_path, monkeypatch):
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch)
    _write_pipeline(root, {"stages": {"plan": {"enabled": True}}})
    cfg, info = load_config(root)
    doc = effective(cfg, info, root)
    plan = next(s for s in doc["stages"] if s["id"] == "plan")
    assert plan["enabled"] is True
    assert json.loads(json.dumps(doc))["stages"][1]["enabled"] is True
    assert "when: always" in doc["summary"]

    auto = _project(tmp_path, monkeypatch, "auto")
    _write_pipeline(auto, {"stages": {"plan": {"enabled": "auto"}}})
    cfg, info = load_config(auto)
    doc = effective(cfg, info, auto)
    plan = next(s for s in doc["stages"] if s["id"] == "plan")
    assert plan["enabled"] == "auto"
    assert json.loads(json.dumps(doc))["stages"][1]["enabled"] == "auto"
    assert "when: auto (triage decides)" in doc["summary"]


def test_check_validates_roles_against_installed_agents(tmp_path, monkeypatch, capsys):
    """`pipeline --check` fails before a task hits a role that cannot spawn."""
    from harness import agents
    from harness.cli import main

    root = _project(tmp_path, monkeypatch)
    where = tmp_path / "agents"
    where.mkdir()
    for role in ("plan-consultant", "plan-reviewer", "code-reviewer"):
        (where / f"harness-{role}.md").write_text("---\n---\n")
    monkeypatch.setattr(agents, "agents_dir", lambda: where)

    assert main(["--root", str(root), "pipeline", "--check"]) == 1
    out = capsys.readouterr().out
    assert "test-engineer" in out and "harness-test-engineer.md" in out
    assert "harness plugin install" in out
    # the build stage's default worker is opencode's own builtin, not a file
    assert "general" not in out

    (where / "harness-test-engineer.md").write_text("---\n---\n")
    assert main(["--root", str(root), "pipeline", "--check"]) == 0
    assert "pipeline check: ok" in capsys.readouterr().out

    assert main(["--root", str(root), "pipeline", "--check", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and not report["missing"]
    assert report["agents_dir"] == str(where)
    assert {r["role"] for r in report["roles"]} == {
        "plan-consultant", "plan-reviewer", "general", "test-engineer", "code-reviewer"}


@pytest.mark.parametrize("enabled", [True, False, "auto"])
def test_check_covers_skipped_stages_too(enabled):
    """Turning a stage back on must not surface a missing agent at task time."""
    from harness.pipeline import check

    doc = {"stages": [{"id": "plan", "enabled": enabled,
                      "workers": ["plan-consultant"], "optional": []}]}
    report = check(doc, set())
    assert [r["role"] for r in report["missing"]] == ["plan-consultant"]
    assert report["roles"][0]["stage"] == "plan"


def test_cli_prints_the_effective_plan_and_json(tmp_path, monkeypatch, capsys):
    from harness.cli import main

    root = _project(tmp_path, monkeypatch)
    _write_pipeline(root, {"stages": {"verify": {"enabled": False}}})

    assert main(["--root", str(root), "pipeline"]) == 0
    out = capsys.readouterr().out
    assert "pipeline for" in out
    assert "4. verify — SKIPPED" in out
    assert "spawn budget: 8" in out

    assert main(["--root", str(root), "pipeline", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert [s["id"] for s in doc["stages"]] == [
        "triage", "plan", "build", "verify", "report"]
    assert doc["summary"].startswith("pipeline for")


def test_an_empty_trigger_list_says_whether_planning_still_runs(tmp_path, monkeypatch):
    """No trigger is not the same plan as "never plans".

    The old summary printed "never automatically — enable the plan stage" even
    when the plan stage was already `enabled: true`, contradicting the very
    line above it.
    """
    from harness.config import load_config
    from harness.pipeline import effective

    root = _project(tmp_path, monkeypatch, "always")
    _write_pipeline(root, {"stages": {"plan": {"enabled": True}}, "plan_when": []})
    cfg, info = load_config(root)
    always = effective(cfg, info, root)
    assert "plan when: always" in always["summary"]
    assert "never automatically" not in always["summary"]

    auto_root = _project(tmp_path, monkeypatch, "auto")
    _write_pipeline(auto_root, {"plan_when": []})
    cfg, info = load_config(auto_root)
    auto = effective(cfg, info, auto_root)
    assert "plan when: never automatically" in auto["summary"]
    assert "set stages.plan.enabled true" in auto["summary"]


def test_cli_reports_a_bad_project_plan_without_crashing(tmp_path, monkeypatch, capsys):
    from harness.cli import main

    root = _project(tmp_path, monkeypatch)
    _write_pipeline(root, {"stages": {"missing": {}}})

    assert main(["--root", str(root), "pipeline"]) == 2
    out = capsys.readouterr().out
    assert "pipeline:" in out and "unknown stage" in out
