import json, os
from pathlib import Path

import pytest

os.environ["HARNESS_MOCK"] = "1"

def test_models_resolve(tmp_path, monkeypatch):
    from harness.models import resolve_model
    import pytest
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "no-data"))
    monkeypatch.delenv("HARNESS_OPENCODE_DB", raising=False)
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
    # HOME at tmp_path stops the config-ancestor walk before this repo.
    monkeypatch.setenv("HOME", str(tmp_path))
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


def _isolated_home(tmp_path, monkeypatch):
    """Point HOME/HARNESS_HOME/XDG env at tmp so no real user config leaks in."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HARNESS_HOME", str(home / ".harness"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.delenv("HARNESS_SESSION_MODEL", raising=False)
    monkeypatch.delenv("HARNESS_MODEL", raising=False)
    monkeypatch.delenv("HARNESS_OPENCODE_DB", raising=False)
    return home


def test_load_config_skips_malformed_layers_and_warns(tmp_path, monkeypatch, capsys):
    from harness import config
    home = _isolated_home(tmp_path, monkeypatch)
    proj = home / "proj"
    proj.mkdir()
    pfile = proj / ".opencode" / "harness.jsonc"
    pfile.parent.mkdir()
    ufile = home / ".harness" / "harness.jsonc"
    ufile.parent.mkdir()

    # malformed project layer is skipped; the valid user layer still applies
    ufile.write_text('{"budgets": {"max_turns": 13}}')
    pfile.write_text('{"budgets": {"max_turns": 9,,}}')
    cfg, info = config.load_config(proj)
    assert cfg["budgets"]["max_turns"] == 13
    assert info["user"] == str(ufile) and info["project"] is None
    assert len(info["errors"]) == 1 and "bad config" in info["errors"][0]
    err = capsys.readouterr().err
    assert "bad config" in err and "Traceback" not in err

    # malformed user layer is skipped; the valid project layer still applies
    ufile.write_text("{not json")
    pfile.write_text('{"budgets": {"max_turns": 14}}')
    cfg, info = config.load_config(proj)
    assert cfg["budgets"]["max_turns"] == 14
    assert info["user"] is None and info["project"] == str(pfile)
    assert len(info["errors"]) == 1
    err = capsys.readouterr().err
    assert "bad config" in err and "Traceback" not in err

    # both malformed: effective defaults, both errors recorded
    ufile.write_text("{bad")
    pfile.write_text("{worse")
    cfg, info = config.load_config(proj)
    assert cfg["budgets"]["max_turns"] == 25
    assert info["user"] is None and info["project"] is None
    assert len(info["errors"]) == 2
    err = capsys.readouterr().err
    assert err.count("bad config") == 2 and "Traceback" not in err


@pytest.mark.parametrize("text,expected", [
    ('{"note": "a // b"}', {"note": "a // b"}),
    ('{"note": "a /* x */ c"}', {"note": "a /* x */ c"}),
    ('{"note": "v,}"}', {"note": "v,}"}),
    ('{"note": "escaped \\" // not a comment"}',
     {"note": 'escaped " // not a comment'}),
    ('{"note": "trailing backslash \\\\"}', {"note": "trailing backslash \\"}),
])
def test_jsonc_preserves_comment_and_comma_lookalikes_in_strings(text, expected):
    from harness.config import _strip_jsonc
    assert json.loads(_strip_jsonc(text)) == expected


def test_jsonc_strips_real_comments_and_trailing_commas():
    from harness.config import _strip_jsonc
    text = '''{
      // line comment
      "a": 1, /* block
                 comment */
      "list": [1, 2,],
      "nested": {"x": true,},
      "url": "https://example.com/a//b", // trailing
    }'''
    data = json.loads(_strip_jsonc(text))
    assert data == {
        "a": 1,
        "list": [1, 2],
        "nested": {"x": True},
        "url": "https://example.com/a//b",
    }


@pytest.mark.parametrize("path,value", [
    ("memory.enabled", "yes"),
    ("memory.cap_lines", 0),
    ("memory.cap_lines", True),
    ("memory.retention_days", -1),
    ("memory.max_facts", 0),
    ("memory.unknown", 1),
    ("skills.disabled", "reverse-*"),
    ("skills.disabled", [1]),
    ("skills.write_approval", "true"),
    ("skills.external_dirs", "~/.agents/skills"),
    ("skills.create_dir", 3),
    ("skills.unknown", 1),
    ("plugin.scope", "sometimes"),
    ("plugin.scope", True),
    ("plugin.unknown", 1),
    ("models.sync_ttl_s", "6h"),
    ("models.usage_days", 0),
    ("models.usage_ledger_cap", -5),
    ("models.model", "not-a-provider-model"),
    ("models.unknown", 1),
    ("budgets.unknown", 1),
    ("budgets.max_turns", True),
    ("budgets.max_cost_usd", "2"),
    ("mcp.unknown", 1),
    ("mcp.servers", "bad"),
    ("memory", []),
])
def test_config_set_refuses_invalid_nested_values(tmp_path, monkeypatch, path, value):
    from harness import config
    home = _isolated_home(tmp_path, monkeypatch)
    proj = home / "proj"
    proj.mkdir()
    with pytest.raises(ValueError):
        config.set_value(proj, path, value, "project")
    assert not (proj / ".opencode" / "harness.jsonc").exists()


@pytest.mark.parametrize("path,value", [
    ("memory.enabled", False),
    ("memory.cap_lines", 500),
    ("memory.retention_days", 1),
    ("memory.max_facts", 10),
    ("skills.disabled", ["reverse-*", "foo"]),
    ("skills.write_approval", False),
    ("skills.external_dirs", []),
    ("skills.create_dir", "~/.agents/skills"),
    ("plugin.scope", "off"),
    ("plugin.scope", "global"),
    ("models.sync_ttl_s", 3600),
    ("models.usage_days", 14),
    ("models.usage_ledger_cap", 500),
    ("budgets.max_turns", 5),
    ("budgets.max_cost_usd", 1.5),
    ("mcp.servers", {"anything": {"command": "npx", "env": {"K": "V"}}}),
    ("categories", {"quick": {"reasoning": "low"}, "custom": {}}),
])
def test_config_set_accepts_valid_nested_values(tmp_path, monkeypatch, path, value):
    from harness import config
    home = _isolated_home(tmp_path, monkeypatch)
    proj = home / "proj"
    proj.mkdir()
    config.set_value(proj, path, value, "project")
    assert (proj / ".opencode" / "harness.jsonc").exists()


def test_project_scope_writes_the_nearest_existing_config(tmp_path, monkeypatch):
    from harness import config
    home = _isolated_home(tmp_path, monkeypatch)
    proj = home / "proj"
    proj.mkdir()
    config.set_value(proj, "budgets.max_turns", 11, "project")
    nested = proj / "src" / "deep"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    config.set_value(".", "budgets.max_turns", 12, "project")

    data = json.loads((proj / ".opencode" / "harness.jsonc").read_text())
    assert data["budgets"]["max_turns"] == 12
    assert not (nested / ".opencode").exists()
    cfg, _ = config.load_config(nested)
    assert cfg["budgets"]["max_turns"] == 12
    assert list((proj / ".opencode" / "harness" / "backups").glob("*.jsonc"))

    # no existing project layer anywhere -> resolved project root target
    fresh = home / "fresh"
    fresh.mkdir()
    monkeypatch.chdir(fresh)
    config.set_value(".", "budgets.max_turns", 4, "project")
    assert json.loads((fresh / ".opencode" / "harness.jsonc").read_text())[
        "budgets"]["max_turns"] == 4


def test_same_second_config_writes_keep_both_backups_and_use_unique_temps(
        tmp_path, monkeypatch):
    from harness import config
    home = _isolated_home(tmp_path, monkeypatch)
    proj = home / "proj"
    proj.mkdir()
    config.set_value(proj, "budgets.max_turns", 1, "project")
    monkeypatch.setattr(config.time, "time", lambda: 1_700_000_000)
    temps = []
    real_replace = config.os.replace

    def spy_replace(src, dst):
        temps.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(config.os, "replace", spy_replace)
    config.set_value(proj, "budgets.max_turns", 2, "project")
    config.set_value(proj, "budgets.max_turns", 3, "project")

    bdir = proj / ".opencode" / "harness" / "backups"
    backups = sorted(bdir.glob("harness-*.jsonc"))
    assert len(backups) == 2
    saved = sorted(json.loads(p.read_text())["budgets"]["max_turns"] for p in backups)
    assert saved == [1, 2]
    assert len(set(temps)) == 2
    assert all(Path(t).parent == proj / ".opencode" for t in temps)
    assert [p for p in (proj / ".opencode").iterdir() if p.name.endswith(".tmp")] == []


def test_config_write_failure_leaves_the_old_file_and_no_temp(tmp_path, monkeypatch):
    from harness import config
    home = _isolated_home(tmp_path, monkeypatch)
    proj = home / "proj"
    proj.mkdir()
    dest = proj / ".opencode" / "harness.jsonc"
    config.set_value(proj, "budgets.max_turns", 1, "project")
    before = dest.read_text()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(config.os, "replace", boom)
    with pytest.raises(OSError):
        config.set_value(proj, "budgets.max_turns", 2, "project")
    assert dest.read_text() == before
    assert [p for p in dest.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_compress_is_removed_from_defaults_writes_and_loaded_config(
        tmp_path, monkeypatch):
    from harness import config
    home = _isolated_home(tmp_path, monkeypatch)
    proj = home / "proj"
    proj.mkdir()
    assert "compress" not in config.DEFAULT_CONFIG
    assert "compress" not in config.MUTABLE_TOP
    path = proj / ".opencode" / "harness.jsonc"
    path.parent.mkdir()
    path.write_text('{"compress": {"enabled": false}, "budgets": {"max_turns": 7}}')
    cfg, _ = config.load_config(proj)
    assert "compress" not in cfg
    assert cfg["budgets"]["max_turns"] == 7
    with pytest.raises(PermissionError):
        config.set_value(proj, "compress.enabled", True, "project")
    # a later rewrite drops the retired key from the on-disk file
    config.set_value(proj, "budgets.max_turns", 8, "project")
    assert "compress" not in json.loads(path.read_text())


def test_owner_model_reads_the_explicit_project_root(tmp_path, monkeypatch):
    from harness import config
    _isolated_home(tmp_path, monkeypatch)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "opencode.json").write_text(json.dumps({"model": "cwd/model"}))
    root = tmp_path / "root"
    root.mkdir()
    (root / "opencode.json").write_text(json.dumps({"model": "root/model"}))
    monkeypatch.chdir(cwd)
    assert config.owner_model({}, root) == ("root/model", "opencode.json")
    assert config.owner_model({}) == ("cwd/model", "opencode.json")
