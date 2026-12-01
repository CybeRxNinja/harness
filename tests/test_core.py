import json, os
os.environ["HARNESS_MOCK"] = "1"

def test_models_resolve(tmp_path, monkeypatch):
    from harness.models import resolve_model
    import pytest
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
    assert resolve_model("acme/foo", {}) == "acme/foo"
    with pytest.raises(RuntimeError):
        resolve_model("tag:reasoning", {})  # legacy id, no user default configured

def test_config_layers(tmp_path, monkeypatch):
    from harness import config
    cfg, info = config.load_config(tmp_path)
    assert "budgets" in cfg
    try:
        config.set_value(tmp_path, "token", "x", "user")
        assert False
    except PermissionError:
        pass

def test_plugin_is_scoped_to_opted_in_projects(tmp_path, monkeypatch):
    """Default scope: only a project carrying harness config or state.

    The plugin used to replace the default agent and register its tools in
    EVERY opencode session; a directory nobody opted into must stay untouched,
    and `plugin.scope` is the one knob that widens or closes it.
    """
    from harness import config
    # HOME above the project, so the config chain stops there: the repo this
    # test lives in is itself an opted-in project.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    proj = tmp_path / "home" / "proj"
    proj.mkdir(parents=True)
    assert config.plugin_active(proj, config.load_config(proj)[0])[0] is False

    config.set_value(proj, "plugin.scope", "project", scope="project")
    active, why = config.plugin_active(proj, config.load_config(proj)[0])
    assert active and why == "project opt-in"

    config.set_value(proj, "plugin.scope", "off", scope="project")
    assert config.plugin_active(proj, config.load_config(proj)[0])[0] is False

    # a state dir alone (harness has run here) is opt-in too
    state = tmp_path / "home" / "state"
    (state / ".opencode" / "harness").mkdir(parents=True)
    assert config.plugin_active(state, config.load_config(state)[0])[0] is True

    # user layer can widen it to every session
    config.set_value(proj, "plugin.scope", "global", scope="user")
    other = tmp_path / "home" / "other"
    other.mkdir()
    assert config.plugin_active(other, config.load_config(other)[0])[0] is True


def test_plugin_enable_creates_the_project_opt_in(tmp_path, monkeypatch):
    from harness.cli import main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    assert main(["plugin", "enable"]) == 0
    data = json.loads((tmp_path / ".opencode" / "harness.jsonc").read_text())
    assert data["plugin"]["scope"] == "project"


def test_skill_discovery_does_not_create_state_dir(tmp_path, monkeypatch):
    # scan() only probes its candidate roots with .exists(); resolving a path
    # must not mkdir. state_dir() did, so merely LISTING skills left an
    # .opencode/ behind in every project a session touched.
    from harness import skills as S
    from harness.config import load_config
    from pathlib import Path
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    cfg, _ = load_config(root)
    S.scan(root, cfg)
    assert not (root / ".opencode").exists(), "a read must not mkdir"

def test_skills_scan(tmp_path, monkeypatch):
    from harness import skills as S
    from harness.config import load_config
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    assert "using-agent-skills" in S.ensure_seed_skills()
    # A temp project, not cwd: `skills add` writes project skills into the
    # repo, and a local install must not decide what this seed test sees.
    root = tmp_path / "proj"
    root.mkdir()
    cfg, _ = load_config(root)
    names = [s["name"] for s in S.scan(root, cfg)]
    assert "using-agent-skills" in names
