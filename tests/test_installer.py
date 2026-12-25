"""install.sh: default git install/update, --local install, and a clean
--uninstall that leaves every pre-existing config, plugin, skill and agent
alone."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "install.sh"


def _env(home: Path) -> dict:
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "HARNESS_HOME": str(home / ".harness"),
        "HARNESS_MOCK": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    })
    # Keep opencode (and other user-local tools) off PATH so the test never
    # touches a real install or calls a model API.
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep)
        if "opencode" not in p.lower()
    )
    for key in ("HARNESS_REPO", "HARNESS_REPO_URL", "HARNESS_SRC", "HARNESS_VENV",
                "HARNESS_INSTALL_REF"):
        env.pop(key, None)
    return env


def _seed_foreign(home: Path) -> Path:
    """Files the installer must never edit or delete."""
    cfg = home / ".config" / "opencode"
    (cfg / "plugins" / "mine").mkdir(parents=True)
    (cfg / "agents").mkdir(parents=True)
    (cfg / "skills" / "myskill").mkdir(parents=True)
    (home / ".harness" / "skills" / "local" / "localskill").mkdir(parents=True)
    (home / ".local" / "bin").mkdir(parents=True)
    (cfg / "opencode.json").write_text('{"model": "mine/model", "plugin": ["mine"]}\n')
    (cfg / "plugins" / "mine" / "plugin.ts").write_text("// my plugin\n")
    (cfg / "agents" / "mine.md").write_text("# my agent\n")
    (cfg / "skills" / "myskill" / "SKILL.md").write_text("---\nname: myskill\n---\nmine\n")
    (home / ".harness" / "skills" / "local" / "localskill" / "SKILL.md").write_text(
        "---\nname: localskill\n---\nlocal\n")
    (home / ".harness" / "harness.jsonc").write_text('{"plugin": {"scope": "project"}}\n')
    (home / ".local" / "bin" / "harness").write_text("#!/bin/sh\necho old\n")
    return cfg


def _run(*args, env, timeout=240):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True,
                          text=True, env=env, timeout=timeout)


def test_local_install_only_adds_files_and_uninstall_removes_them(tmp_path):
    home = tmp_path / "home"
    cfg = _seed_foreign(home)
    env = _env(home)
    old_open = (cfg / "opencode.json").read_bytes()
    old_plugin = (cfg / "plugins" / "mine" / "plugin.ts").read_bytes()
    old_agent = (cfg / "agents" / "mine.md").read_bytes()
    old_skill = (cfg / "skills" / "myskill" / "SKILL.md").read_bytes()
    old_local = (home / ".harness" / "skills" / "local" / "localskill" / "SKILL.md").read_bytes()

    r = _run("--local", str(REPO), env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (home / ".harness" / "venv" / "bin" / "harness").is_file()
    assert (cfg / "plugins" / "harness" / "server.ts").is_file()
    assert (cfg / "plugins" / "harness" / "tui.tsx").is_file()
    assert (cfg / "agents" / "harness-orchestrator.md").is_file()
    # never edits or deletes pre-existing configs, plugins or skills
    assert (cfg / "opencode.json").read_bytes() == old_open
    assert (cfg / "plugins" / "mine" / "plugin.ts").read_bytes() == old_plugin
    assert (cfg / "agents" / "mine.md").read_bytes() == old_agent
    assert (cfg / "skills" / "myskill" / "SKILL.md").read_bytes() == old_skill
    assert (home / ".harness" / "skills" / "local" / "localskill" / "SKILL.md").read_bytes() == old_local
    # a pre-existing harness binary is saved, not destroyed
    backups = list((home / ".local" / "bin").glob("harness.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_text() == "#!/bin/sh\necho old\n"
    # seeded skills are added under ~/.harness/skills
    assert (home / ".harness" / "skills" / "build" / "ponytail" / "SKILL.md").is_file()
    # local mode never creates or claims the managed clone
    assert not (home / ".harness" / "src").exists()
    assert (home / ".harness" / "install-manifest.tsv").is_file()

    r = _run("--uninstall", env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (home / ".harness" / "venv").exists()
    assert not (cfg / "plugins" / "harness").exists()
    assert not list((cfg / "agents").glob("harness-*.md"))
    assert not (home / ".harness" / "skills" / "build").exists()
    assert not (home / ".harness" / "install-manifest.tsv").exists()
    assert not backups[0].exists()
    # restored the pre-existing binary exactly
    assert (home / ".local" / "bin" / "harness").read_text() == "#!/bin/sh\necho old\n"
    # foreign files and user configs are intact
    assert (cfg / "opencode.json").read_bytes() == old_open
    assert (cfg / "plugins" / "mine" / "plugin.ts").read_bytes() == old_plugin
    assert (cfg / "agents" / "mine.md").read_bytes() == old_agent
    assert (cfg / "skills" / "myskill" / "SKILL.md").read_bytes() == old_skill
    assert (home / ".harness" / "skills" / "local" / "localskill" / "SKILL.md").read_bytes() == old_local
    assert (home / ".harness" / "harness.jsonc").exists()
    assert (REPO / "pyproject.toml").is_file()


def test_default_install_clones_updates_newer_remote_and_uninstalls_cleanly(tmp_path):
    # Build a small git remote from this working tree (no network).
    origin = tmp_path / "origin-work"
    origin.mkdir()
    shutil.copy(REPO / "pyproject.toml", origin / "pyproject.toml")
    shutil.copy(REPO / "README.md", origin / "README.md")
    shutil.copy(REPO / ".gitignore", origin / ".gitignore")
    shutil.copytree(REPO / "harness", origin / "harness",
                    ignore=shutil.ignore_patterns("__pycache__"))

    def git(*args, cwd=origin):
        subprocess.run(["git", *args], cwd=cwd, check=True,
                       capture_output=True, text=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("add", "-A")
    git("commit", "-qm", "first")
    bare = tmp_path / "remote.git"
    git("clone", "-q", "--bare", str(origin), str(bare))

    home = tmp_path / "home"
    cfg = _seed_foreign(home)
    env = _env(home)
    env["HARNESS_REPO_URL"] = str(bare)

    r = _run(env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    clone = home / ".harness" / "src"
    assert (clone / ".git").exists()
    first = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert "// marker-v2" not in (cfg / "plugins" / "harness" / "server.ts").read_text()

    # The remote gets a new commit: the next default run must grab it.
    plugin_file = origin / "harness" / "plugin" / "harness.ts"
    plugin_file.write_text(plugin_file.read_text() + "\n// marker-v2\n")
    git("add", "-A")
    git("commit", "-qm", "second")
    git("push", "-q", str(bare), "main")

    r = _run(env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    second = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    assert second != first
    assert "updated" in r.stdout
    assert "// marker-v2" in (clone / "harness" / "plugin" / "harness.ts").read_text()
    assert "// marker-v2" in (cfg / "plugins" / "harness" / "server.ts").read_text()

    r = _run("--uninstall", env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not clone.exists()
    assert not (home / ".harness" / "venv").exists()
    assert not (cfg / "plugins" / "harness").exists()
    assert not list((cfg / "agents").glob("harness-*.md"))
    assert (cfg / "opencode.json").exists()
    assert (cfg / "plugins" / "mine" / "plugin.ts").exists()
    assert (home / ".harness" / "skills" / "local" / "localskill" / "SKILL.md").exists()
    assert not (home / ".harness" / "skills" / "build").exists()
    # the local repo checkout used as the origin is untouched
    assert (origin / "harness" / "plugin" / "harness.ts").exists()
