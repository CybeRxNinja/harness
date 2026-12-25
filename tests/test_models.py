"""Model awareness: session default, sync cache, classification, status.

There is no router any more — one model is inherited by every agent — so these
tests cover what the module still owns: resolving the session model, keeping the
local list/registry cache, and describing models (tier, free, context).
"""
import json
import os
import sqlite3
import time

os.environ["HARNESS_MOCK"] = "1"


def _user_model_home(tmp_path, monkeypatch, model="acme/bar-1"):
    cfgdir = tmp_path / "cfg"
    (cfgdir / "opencode").mkdir(parents=True)
    (cfgdir / "opencode" / "opencode.json").write_text(json.dumps({"model": model}))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfgdir))
    return model


def _meta(cost_in=0.0, cost_out=0.0, ctx=128000):
    return {"cost": {"input": cost_in, "output": cost_out}, "limit": ctx,
            "reasoning": True, "tool_call": True, "released": "2026-04-29",
            "status": "active"}


def _home(tmp_path, monkeypatch):
    """A synced machine with a free model and a paid one."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HARNESS_HOME", str(home))
    _user_model_home(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "no-data"))
    monkeypatch.delenv("HARNESS_OPENCODE_DB", raising=False)
    now = int(time.time())
    (home / "models-available.json").write_text(json.dumps(
        {"refreshed_at": now, "models": ["freeco/tiny-free", "acme/strong-one"]}))
    (home / "models-dev.json").write_text(json.dumps({
        "refreshed_at": now,
        "providers": {
            "freeco": {"models": {"tiny-free": _meta(0, 0)}},
            "acme": {"models": {"strong-one": _meta(10, 30),
                                "old-one": {**_meta(10, 30), "status": "deprecated"}}},
        },
    }))
    return home


def _no_model_config(tmp_path, monkeypatch):
    cfgdir = tmp_path / "empty"
    cfgdir.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfgdir))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "no-data"))
    monkeypatch.delenv("HARNESS_OPENCODE_DB", raising=False)


def _recent_state(tmp_path, monkeypatch, recent):
    state = tmp_path / "state" / "opencode"
    state.mkdir(parents=True)
    (state / "model.json").write_text(json.dumps({"recent": recent}))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _session_db(tmp_path, monkeypatch, rows, table="session_v2", name="opencode.db"):
    db = tmp_path / name
    con = sqlite3.connect(db)
    con.execute(f"CREATE TABLE {table} (id TEXT, parent_id TEXT, "
                "time_archived INTEGER, time_updated INTEGER, model TEXT)")
    con.executemany(f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    monkeypatch.setenv("HARNESS_OPENCODE_DB", str(db))
    return db


# ---------------------------------------------------------------------------
# Session default
# ---------------------------------------------------------------------------

def test_resolve_explicit_passthrough(tmp_path, monkeypatch):
    _user_model_home(tmp_path, monkeypatch)
    from harness import models as M
    assert M.resolve_model("acme/other", {}) == "acme/other"


def test_resolve_bare_falls_back_to_user_default(tmp_path, monkeypatch):
    want = _user_model_home(tmp_path, monkeypatch, "acme/bar-1")
    from harness import models as M
    assert M.resolve_model("", {}) == want
    assert M.resolve_model("tag:reasoning", {}) == want  # legacy router id
    assert M.resolve_model("auto-fastest", {}) == want


def test_resolve_profile_with_slash(tmp_path, monkeypatch):
    _user_model_home(tmp_path, monkeypatch)
    from harness import models as M
    assert M.resolve_model("", {"model_profile": "acme/via-env"}) == "acme/via-env"


def test_resolve_missing_raises(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    from harness import models as M
    import pytest
    with pytest.raises(RuntimeError):
        M.resolve_model("", {})


def test_resolve_falls_back_to_recent_tui_model(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "acme", "modelID": "last-used"}])
    from harness import models as M
    assert M.resolve_model("", {}) == "acme/last-used"


def test_resolve_recent_keeps_slash_in_model_id(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "kilo", "modelID": "reflection/beam-free"}])
    from harness import models as M
    assert M.resolve_model("", {}) == "kilo/reflection/beam-free"


def test_resolve_falls_back_to_recent_when_db_unreadable(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "acme", "modelID": "recent-only"}])
    bad = tmp_path / "bad.db"
    bad.write_text("not a sqlite database")
    monkeypatch.setenv("HARNESS_OPENCODE_DB", str(bad))
    from harness import models as M
    assert M.last_session_model() == ""
    assert M.resolve_model("", {}) == "acme/recent-only"


def test_resolve_prefers_last_session_over_stale_recent(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "acme", "modelID": "stale-recent"}])
    _session_db(tmp_path, monkeypatch, [
        ("ses_old", None, None, 100,
         json.dumps({"providerID": "acme", "id": "old"})),
        ("ses_new", None, None, 300,
         json.dumps({"providerID": "acme", "id": "session-latest"})),
        ("ses_child", "ses_new", None, 900,
         json.dumps({"providerID": "acme", "id": "child"})),
        ("ses_archived", None, 400, 800,
         json.dumps({"providerID": "acme", "id": "archived"})),
        ("ses_blank", None, None, 950, ""),
    ])
    from harness import models as M
    assert M.last_session_model() == "acme/session-latest"
    assert M.resolve_model("", {}) == "acme/session-latest"


def test_last_session_model_parses_modelid_and_string_models(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    _session_db(tmp_path, monkeypatch, [
        ("ses", None, None, 10,
         json.dumps({"providerID": "acme", "modelID": "legacy-id"})),
    ], table="session", name="legacy.db")
    from harness import models as M
    assert M.last_session_model() == "acme/legacy-id"

    _session_db(tmp_path, monkeypatch, [
        ("ses", None, None, 10, json.dumps("other/string-model")),
    ], name="string.db")
    assert M.last_session_model() == "other/string-model"


def test_last_session_model_guards_broken_table_and_falls_back(tmp_path,
                                                               monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    db = tmp_path / "broken-schema.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE session_v2 (id TEXT, parent_id TEXT, "
                "time_updated INTEGER, model TEXT)")
    con.execute("CREATE TABLE session (id TEXT, parent_id TEXT, "
                "time_archived INTEGER, time_updated INTEGER, model TEXT)")
    con.execute("INSERT INTO session VALUES (?, NULL, NULL, ?, ?)",
                ("ses", 20, json.dumps({"providerID": "acme", "id": "fallback"})))
    con.commit()
    con.close()
    monkeypatch.setenv("HARNESS_OPENCODE_DB", str(db))
    from harness import models as M
    assert M.last_session_model() == "acme/fallback"


def test_resolve_models_model_wins_over_last_session_and_recent(tmp_path,
                                                                 monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "acme", "modelID": "recent"}])
    _session_db(tmp_path, monkeypatch, [
        ("ses", None, None, 10,
         json.dumps({"providerID": "acme", "id": "last-session"})),
    ])
    from harness import models as M
    cfg = {"models": {"model": "acme/configured"},
           "model_profile": "acme/profile"}
    assert M.resolve_model("", cfg) == "acme/configured"
    assert M.resolve_model("explicit/model", cfg) == "explicit/model"


def test_owner_model_falls_back_to_last_session_then_recent(tmp_path,
                                                              monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    monkeypatch.delenv("HARNESS_SESSION_MODEL", raising=False)
    from harness.config import owner_model
    assert owner_model({}) == ("", "")
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "acme", "modelID": "recent"}])
    assert owner_model({}) == ("acme/recent", "recent")
    _session_db(tmp_path, monkeypatch, [
        ("ses", None, None, 10,
         json.dumps({"providerID": "acme", "id": "session"})),
    ])
    assert owner_model({}) == ("acme/session", "last-session")
    assert owner_model({"models": {"model": "cfg/model"}}) == (
        "cfg/model", "models.model")
    monkeypatch.setenv("HARNESS_SESSION_MODEL", "live/session")
    assert owner_model({"models": {"model": "cfg/model"}}) == (
        "live/session", "session")


def test_resolve_user_default_wins_over_recents(tmp_path, monkeypatch):
    want = _user_model_home(tmp_path, monkeypatch, "acme/configured")
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "acme", "modelID": "last-used"}])
    _session_db(tmp_path, monkeypatch, [
        ("ses", None, None, 10,
         json.dumps({"providerID": "acme", "id": "last-session"})),
    ])
    from harness import models as M
    assert M.resolve_model("", {}) == want


def test_resolve_profile_wins_over_recents(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    _recent_state(tmp_path, monkeypatch,
                  [{"providerID": "acme", "modelID": "last-used"}])
    from harness import models as M
    assert M.resolve_model("", {"model_profile": "acme/via-env"}) == "acme/via-env"


# ---------------------------------------------------------------------------
# Cache: list, sync, status
# ---------------------------------------------------------------------------

def test_sync_never_erases_a_good_list(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    from harness import models as M
    monkeypatch.setattr(M, "_opencode_models", lambda *a, **k: [])
    out = M.sync(with_registry=False)
    assert out["error"] and out["models"] == 2
    data = json.loads((home / "models-available.json").read_text())
    assert data["models"] == ["freeco/tiny-free", "acme/strong-one"]
    assert data["error"]


def test_sync_auto_skips_a_fresh_cache(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    from harness import models as M
    monkeypatch.setattr(M, "sync", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("fresh cache must not sync")))
    assert M.sync_auto({})["ran"] is False


def test_sync_auto_runs_when_the_cache_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    from harness import models as M
    monkeypatch.setattr(M, "sync", lambda *a, **k: {"models": 1, "providers": 1,
                                                   "registry": 0, "error": ""})
    out = M.sync_auto({})
    assert out["ran"] is True and out["reason"] == "empty"


def test_available_merges_recent_models(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    state = tmp_path / "state" / "opencode"
    state.mkdir(parents=True)
    (state / "model.json").write_text(json.dumps(
        {"recent": [{"providerID": "recentco", "modelID": "new-one"}]}))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    from harness import models as M
    assert "recentco/new-one" in M.available()


def test_models_status_reports_counts_and_recent_without_probing(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    state = tmp_path / "state" / "opencode"
    state.mkdir(parents=True)
    (state / "model.json").write_text(json.dumps(
        {"recent": [{"providerID": "acme", "modelID": "strong-one"}]}))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # A stale health ledger from an older install must not be read at all.
    (home / "models-health.json").write_text(json.dumps(
        {"acme/strong-one#high": {"ok": False, "reason": "boom",
                                  "checked_at": int(time.time())}}))
    from harness import models as M
    st = M.models_status({}, tmp_path)
    assert st["counts"]["available"] == 2
    assert st["counts"]["free"] == 1
    assert st["counts"]["strong_free"] == 0
    assert st["recent"][0]["model"] == "acme/strong-one"
    assert "health" not in st["recent"][0]
    assert st["providers"][0]["provider"] == "acme"
    assert isinstance(st["warnings"], list)


def test_models_status_reuses_cache_until_inputs_change(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    from harness import models as M
    calls = []
    real = M.usage.records

    def spy(ledger=None):
        calls.append(ledger)
        return real(ledger)

    monkeypatch.setattr(M.usage, "records", spy)
    first = M.models_status({}, tmp_path)
    second = M.models_status({}, tmp_path)
    assert calls and len(calls) == 1, "second status call must reuse the cache"
    assert first["counts"] == second["counts"]
    # Any model-list change invalidates the fingerprint.
    (home / "models-available.json").write_text(json.dumps(
        {"refreshed_at": int(time.time()), "models": ["freeco/tiny-free"]}))
    third = M.models_status({}, tmp_path)
    assert len(calls) == 2 and third["counts"]["available"] == 1


def test_models_status_classifies_each_model_once(tmp_path, monkeypatch):
    """One classify per model and one ledger read: the old shape asked three
    times per model and re-parsed the ledger per provider (23 s at 1k models)."""
    _home(tmp_path, monkeypatch)
    from harness import models as M
    monkeypatch.setattr(M, "available", lambda: ["acme/a", "acme/b", "other/c"])
    monkeypatch.setattr(M, "_recent_state", lambda: {"models": [], "variants": {}})
    monkeypatch.setattr(M.usage, "records", lambda ledger=None: [])
    calls = []
    real = M.classify

    def spy(model_id, reg=None):
        calls.append(str(model_id))
        return real(model_id, {})

    monkeypatch.setattr(M, "classify", spy)
    st = M.models_status({}, tmp_path)
    assert sorted(calls) == ["acme/a", "acme/b", "other/c"]
    assert st["counts"]["available"] == 3


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def test_classify_tier_free_context_and_release(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    from harness import models as M
    tiny = M.classify("freeco/tiny-free")
    strong = M.classify("acme/strong-one")
    assert (tiny["tier"], tiny["free"]) == ("cheap", True)
    assert (strong["tier"], strong["free"]) == ("strong", False)
    assert strong["context"] == 128000
    assert strong["released"] == "2026-04-29"
    assert M.classify("acme/old-one")["deprecated"] is True


def test_excluded_keeps_non_coding_models_out(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    from harness import models as M
    assert M.excluded("kilo/google/lyria-3-clip-preview") is True
    assert M.excluded("acme/strong-one") is False


def test_models_status_counts_only_eligible_models(tmp_path, monkeypatch):
    """Status answers the same question as `models list`: a non-tool-calling
    embedding model or an excluded model is not runnable, so it counts nowhere
    — not in totals, provider rows, or quotas."""
    home = _home(tmp_path, monkeypatch)
    now = int(time.time())
    (home / "models-available.json").write_text(json.dumps(
        {"refreshed_at": now, "models": [
            "freeco/tiny-free", "acme/strong-one", "acme/embed-1",
            "kilo/google/lyria-3-clip-preview"]}))
    (home / "models-dev.json").write_text(json.dumps({
        "refreshed_at": now,
        "providers": {
            "freeco": {"models": {"tiny-free": _meta(0, 0)}},
            "acme": {"models": {
                "strong-one": _meta(10, 30),
                "embed-1": {**_meta(0, 0), "tool_call": False}}},
            "kilo": {"models": {
                "google/lyria-3-clip-preview": _meta(0, 0)}},
        },
    }))
    from harness import models as M
    monkeypatch.setattr(M.usage, "records", lambda ledger=None: [])
    st = M.models_status({}, tmp_path)
    assert M.excluded("kilo/google/lyria-3-clip-preview") is True
    assert st["counts"]["available"] == 2
    assert st["counts"]["free"] == 1, "embed-1 must not count as a free model"
    assert st["counts"]["strong_free"] == 0
    assert [p["provider"] for p in st["providers"]] == ["acme", "freeco"]
    acme = next(p for p in st["providers"] if p["provider"] == "acme")
    assert acme["models"] == 1 and acme["free"] == 0
    assert st["sync"]["models"] == 2 and st["sync"]["providers"] == 2


def test_resolve_explicit_root_opencode_json_beats_cwd(tmp_path, monkeypatch):
    _no_model_config(tmp_path, monkeypatch)
    root = tmp_path / "project"
    root.mkdir()
    (root / "opencode.json").write_text(json.dumps({"model": "acme/from-root"}))
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    (cwd / "opencode.json").write_text(json.dumps({"model": "acme/from-cwd"}))
    monkeypatch.chdir(cwd)
    from harness import models as M
    assert M.resolve_model("", {}, root=root) == "acme/from-root"
    # precedence is preserved: explicit models.model still beats opencode.json
    assert M.resolve_model("", {"models": {"model": "acme/configured"}},
                           root=root) == "acme/configured"
    # without root the cwd probe still applies (old behavior)
    assert M.resolve_model("", {}) == "acme/from-cwd"


def test_model_limits_come_from_the_curated_table():
    from harness import models as M
    rows = M.limits_for("freeco/tiny-free")
    assert isinstance(rows, dict)
