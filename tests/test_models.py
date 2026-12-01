"""Model awareness: session default, sync cache, classification, status.

There is no router any more — one model is inherited by every agent — so these
tests cover what the module still owns: resolving the session model, keeping the
local list/registry cache, and describing models (tier, free, context).
"""
import json
import os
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
    cfgdir = tmp_path / "empty"
    cfgdir.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfgdir))
    from harness import models as M
    import pytest
    with pytest.raises(RuntimeError):
        M.resolve_model("", {})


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


def test_model_limits_come_from_the_curated_table():
    from harness import models as M
    rows = M.limits_for("freeco/tiny-free")
    assert isinstance(rows, dict)
