"""doctor reported a healthy install as missing: it checked the legacy
single-file plugin path and the pre-migration .harness DB. Both are locked here.
"""
import json, os, subprocess, sys
from pathlib import Path


def _shipped() -> Path:
    return Path(__file__).resolve().parent.parent / "harness" / "plugin"


def test_plugin_status_reads_the_directory_layout(tmp_path):
    from harness.doctor import plugin_status
    plug = tmp_path / "plugins"

    msg, ok = plugin_status(plug)
    assert not ok and "harness plugin install" in msg

    d = plug / "harness"
    d.mkdir(parents=True)
    (d / "server.ts").write_text("// server")
    msg, ok = plugin_status(plug)
    assert not ok, "server-only (no tui.tsx) never shows in the TUI plugin list"
    assert "tui.tsx" in msg, msg

    (d / "server.ts").write_bytes((_shipped() / "harness.ts").read_bytes())
    (d / "tui.tsx").write_bytes((_shipped() / "tui.tsx").read_bytes())
    msg, ok = plugin_status(plug)
    assert ok and "server + tui" in msg, msg

    # the old bare harness.ts is superseded, not accepted
    for f in d.iterdir():
        f.unlink()
    d.rmdir()
    (plug / "harness.ts").write_text("// legacy")
    msg, ok = plugin_status(plug)
    assert not ok and "legacy" in msg, msg


def test_plugin_status_flags_a_stale_install(tmp_path):
    """An installed dir that merely exists can be an old build: that is how
    the old Window formula and the general-only subagents survived an
    already-'installed' system."""
    from harness.doctor import plugin_status
    plug = tmp_path / "plugins"
    d = plug / "harness"
    d.mkdir(parents=True)
    (d / "server.ts").write_bytes((_shipped() / "harness.ts").read_bytes())
    # the pre-fix tui.tsx: lifetime totals over the context limit
    (d / "tui.tsx").write_text(
        "out.push(`${numfmt(total())} / ${numfmt(data.contextLimit)} of window`)")

    msg, ok = plugin_status(plug)
    assert not ok and "STALE" in msg and "tui.tsx" in msg, msg
    assert "harness plugin install" in msg, msg


def test_agents_status_catches_a_config_merged_by_an_older_harness(tmp_path,
                                                                    monkeypatch):
    from harness.doctor import agents_status, run
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))

    msg, ok = agents_status()
    assert not ok and "missing 14 harness agent file" in msg, msg

    from harness.agents import install_managed_agents
    install_managed_agents()
    msg, ok = agents_status()
    assert ok and "harness agents" in msg, msg
    assert run(tmp_path)["checks"]["agents"] == msg


def test_doctor_reports_the_opencode_version_and_lsp_state(tmp_path, monkeypatch):
    """The owner asked "why does opencode's version look wrong?" — doctor must
    print opencode's OWN version, read from the binary itself, plus what the
    LSP config will actually do for this project. Both are informational: they
    must appear without being able to flip `ok` on their own."""
    cfg = tmp_path / "cfg"
    d = cfg / "opencode" / "plugins" / "harness"
    d.mkdir(parents=True)
    (d / "server.ts").write_bytes((_shipped() / "harness.ts").read_bytes())
    (d / "tui.tsx").write_bytes((_shipped() / "tui.tsx").read_bytes())
    # an owner decision in opencode's OWN config file: doctor must report
    # this, not harness's layers (which know nothing about `lsp`)
    (cfg / "opencode" / "opencode.json").write_text('{"lsp": false}')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))

    from harness.doctor import run
    out = run(tmp_path)
    c = out["checks"]
    # the binary's real version ("opencode vX.Y.Z"), or an honest placeholder
    assert c.get("opencode_version"), c
    assert any(ch.isdigit() for ch in c["opencode_version"]) or c["opencode_version"] in (
        "missing", "unknown"), c["opencode_version"]
    # what opencode will do about LSP, read from opencode.json itself
    assert c.get("lsp"), c
    assert c["lsp"].split(" (")[0] in ("enabled", "disabled", "overridden", "unset"), c["lsp"]
    # the pinned case: an explicit owner `false` is reported as disabled
    assert c["lsp"].startswith("disabled (your config)"), c["lsp"]


def test_doctor_reports_optional_agent_reach_as_informational(tmp_path, monkeypatch):
    import harness.doctor as D
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    real_which = D.shutil.which
    monkeypatch.setattr(D.shutil, "which",
                        lambda name: "/usr/bin/agent-reach" if name == "agent-reach" else real_which(name))
    out = D.run(tmp_path)
    assert "installed" in out["checks"]["agent_reach"]
    assert "docs/agent-reach.md" in out["checks"]["agent_reach"]

    monkeypatch.setattr(D.shutil, "which",
                        lambda name: None if name == "agent-reach" else real_which(name))
    out2 = D.run(tmp_path)
    assert "not installed" in out2["checks"]["agent_reach"]
    assert "docs/agent-reach.md" in out2["checks"]["agent_reach"]


def test_doctor_reports_an_installed_plugin_as_ok(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    d = cfg / "opencode" / "plugins" / "harness"
    d.mkdir(parents=True)
    (d / "server.ts").write_bytes((_shipped() / "harness.ts").read_bytes())
    (d / "tui.tsx").write_bytes((_shipped() / "tui.tsx").read_bytes())
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))

    from harness.doctor import run
    out = run(tmp_path)
    assert "server + tui" in out["checks"]["plugin"]
    assert str(d) in out["checks"]["plugin"]
    assert "STALE" not in out["checks"]["plugin"]


def test_doctor_reports_where_the_plugin_acts(tmp_path, monkeypatch):
    """Installed-but-quiet is a normal state and must be visible, not guessed."""
    from harness.doctor import run
    # HOME above the project, so the config chain stops before this repo —
    # which is itself an opted-in project once `harness init` has run here.
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "home" / "proj"
    root.mkdir(parents=True)
    assert "inactive in this project" in run(root)["checks"]["plugin_scope"]
    (root / ".opencode").mkdir()
    (root / ".opencode" / "harness.jsonc").write_text("{}\n")
    line = run(root)["checks"]["plugin_scope"]
    assert "active in this project" in line and "project opt-in" in line, line


def test_doctor_warns_when_the_plugin_is_installed_but_not_opted_in(tmp_path, monkeypatch):
    """Installed here and doing nothing here is the confusing case."""
    cfg = tmp_path / "cfg"
    d = cfg / "opencode" / "plugins" / "harness"
    d.mkdir(parents=True)
    (d / "server.ts").write_bytes((_shipped() / "harness.ts").read_bytes())
    (d / "tui.tsx").write_bytes((_shipped() / "tui.tsx").read_bytes())
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "home" / "proj"
    root.mkdir(parents=True)

    from harness.doctor import run
    note = run(root)["checks"]["plugin_scope_note"]
    assert note.startswith("WARNING") and "harness init" in note, note
    assert "inactive in this project" in run(root)["checks"]["plugin_scope"]

    (root / ".opencode").mkdir()
    (root / ".opencode" / "harness.jsonc").write_text("{}\n")
    assert "plugin_scope_note" not in run(root)["checks"], "active here needs no warning"


    # scope=off is an explicit choice, so it is reported but not warned about
    (root / ".opencode" / "harness.jsonc").write_text('{"plugin":{"scope":"off"}}\n')
    assert "plugin_scope_note" not in run(root)["checks"]


def test_doctor_catches_a_default_model_the_gateways_do_not_serve(tmp_path, monkeypatch):
    """A configured default that is not in the synced list cannot start a
    session (the machine shipped with gpt-6.1-terra -> HTTP 400). Doctor must
    say so instead of reporting a healthy install."""
    cfg = tmp_path / "cfg"
    d = cfg / "opencode" / "plugins" / "harness"
    d.mkdir(parents=True)
    (d / "server.ts").write_bytes((_shipped() / "harness.ts").read_bytes())
    (d / "tui.tsx").write_bytes((_shipped() / "tui.tsx").read_bytes())
    (cfg / "opencode" / "opencode.json").write_text('{"model": "acme/gone"}')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HARNESS_HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (home / "models-available.json").write_text(json.dumps(
        {"refreshed_at": 1, "models": ["acme/good"]}))

    from harness.doctor import run
    out = run(tmp_path)
    assert out["ok"] is False
    assert out["checks"]["user_model"] == "acme/gone"
    assert "not in the synced model list" in out["checks"]["user_model_note"]


def test_doctor_reports_configured_models_model_over_last_session(tmp_path,
                                                                    monkeypatch):
    """`models.model` is a session fallback, so doctor must not report a stale
    DB/recent model instead of the configured default."""
    import sqlite3
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "cfg").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HARNESS_HOME", str(home / "harness"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "no-data"))
    monkeypatch.delenv("HARNESS_OPENCODE_DB", raising=False)
    monkeypatch.delenv("HARNESS_SESSION_MODEL", raising=False)
    root = home / "proj"
    (root / ".opencode").mkdir(parents=True)
    (root / ".opencode" / "harness.jsonc").write_text(
        json.dumps({"models": {"model": "acme/configured"}}))
    db = tmp_path / "opencode.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE session_v2 (id TEXT, parent_id TEXT, "
                "time_archived INTEGER, time_updated INTEGER, model TEXT)")
    con.execute("INSERT INTO session_v2 VALUES (?, NULL, NULL, ?, ?)",
                ("ses", 10, json.dumps({"providerID": "acme",
                                        "id": "last-session"})))
    con.commit()
    con.close()
    monkeypatch.setenv("HARNESS_OPENCODE_DB", str(db))

    from harness.doctor import run
    assert run(root)["checks"]["user_model"] == "acme/configured"


def test_doctor_measures_the_current_db_location(tmp_path, monkeypatch):
    from harness.paths import state_file
    db = state_file(tmp_path, "sessions.db")
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x" * 60_000)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))

    from harness.doctor import run
    assert run(tmp_path)["checks"]["db_mb"] > 0


def test_doctor_still_counts_a_legacy_db(tmp_path, monkeypatch):
    legacy = tmp_path / ".harness"
    legacy.mkdir()
    (legacy / "sessions.db").write_bytes(b"y" * 60_000)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))

    from harness.doctor import run
    assert run(tmp_path)["checks"]["db_mb"] > 0


def test_doctor_does_not_create_state_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    from harness.doctor import run
    run(tmp_path)
    assert not (tmp_path / ".opencode").exists(), "a report must not mutate the project"


def test_module_entrypoint_and_doctor_subcommand(tmp_path):
    env = dict(os.environ, HARNESS_MOCK="1", XDG_CONFIG_HOME=str(tmp_path / "cfg"),
               HARNESS_HOME=str(tmp_path / "home"), HOME=str(tmp_path))

    # Fresh environment: doctor must report unhealthy AND exit nonzero.
    bad = subprocess.run([sys.executable, "-m", "harness", "--root", str(tmp_path / "proj"),
                          "doctor", "--json"], capture_output=True, text=True,
                         env=env, timeout=120)
    assert bad.returncode == 1, bad.stderr
    bad_out = json.loads(bad.stdout)
    assert bad_out["ok"] is False and bad_out["checks"]["python"]

    # After installing the plugin the same check is healthy and exits 0.
    install = subprocess.run([sys.executable, "-m", "harness", "plugin", "install"],
                             capture_output=True, text=True, env=env, timeout=120)
    assert install.returncode == 0, install.stderr
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    r = subprocess.run([sys.executable, "-m", "harness", "--root", str(proj), "doctor"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert json.loads(r.stdout)["checks"]["python"]
    assert r.returncode == (0 if json.loads(r.stdout)["ok"] else 1), r.stderr

    bare = subprocess.run([sys.executable, "-m", "harness"], capture_output=True, text=True,
                          env=env, timeout=120)
    assert bare.returncode == 2 and "usage" in (bare.stdout + bare.stderr).lower()


def test_verbose_doctor_adds_budget_and_category_details(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    from harness.doctor import run
    out = run(tmp_path, verbose=True)
    assert "budgets" in out["checks"] and isinstance(out["checks"]["categories"], list)
    assert "budgets" not in run(tmp_path)["checks"]


def test_doctor_reports_config_errors_and_shell_default(tmp_path, monkeypatch):
    from harness import risk
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home" / ".harness"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("HARNESS_MODEL", raising=False)
    root = tmp_path / "proj"
    (root / ".opencode").mkdir(parents=True)
    (root / ".opencode" / "harness.jsonc").write_text("{ not valid json")
    from harness.doctor import run
    out = run(root, verbose=True)
    assert out["ok"] is False
    assert out["checks"]["config_errors"]
    assert out["checks"]["config_layers"]["errors"] == out["checks"]["config_errors"]
    assert out["checks"]["permissions"]["shell_default"] == risk.bash_permission_map()["*"]
    assert out["checks"]["permissions"]["shell_default"] == "ask"
