"""The model council: variants of the owner-chosen model, cross-checked by vote."""
import json
import os
import time

os.environ["HARNESS_MOCK"] = "1"


def _meta(cost_in=0.0, cost_out=0.0, released="", variants=("low", "medium", "high", "max")):
    return {"cost": {"input": cost_in, "output": cost_out}, "limit": 128000,
            "reasoning": True, "tool_call": True, "released": released,
            "release_date": released,
            "reasoning_options": [{"type": "effort", "values": list(variants)}]}


def _home(tmp_path, monkeypatch, health=None, model="supernova/reason-9"):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HARNESS_HOME", str(home))
    cfgdir = tmp_path / "cfg"
    (cfgdir / "opencode").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfgdir))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "no-state"))
    now = int(time.time())
    rows = {
        "supernova/reason-9": _meta(12, 30, "2026-08-01"),
        "midlane/reason-mid": _meta(2, 6, "2026-06-01"),
    }
    (home / "models-available.json").write_text(json.dumps(
        {"refreshed_at": now, "models": list(rows)}))
    providers: dict = {}
    for name, meta in rows.items():
        prov, _, mid = name.partition("/")
        providers.setdefault(prov, {"models": {}})["models"][mid] = meta
    (home / "models-dev.json").write_text(json.dumps(
        {"refreshed_at": now, "providers": providers}))
    (home / "models-health.json").write_text(json.dumps(health or {}))
    if model:
        (home / "harness.jsonc").write_text(json.dumps(
            {"models": {"model": model}}))
    return home


def _cfg(model="supernova/reason-9"):
    from harness.config import DEFAULT_CONFIG
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["models"]["model"] = model
    return cfg


def _ok():
    return {"ok": True, "reason": "", "cost": 0.0,
            "checked_at": int(time.time())}


def _fail(reason="provider.quota: no credits"):
    return {"ok": False, "reason": reason, "cost": 0.0,
            "checked_at": int(time.time())}


def _healthy():
    return {f"supernova/reason-9#{v}": _ok()
            for v in ("low", "medium", "high", "max")}


def _build(tmp_path, monkeypatch, health=None, size=3):
    _home(tmp_path, monkeypatch, health or _healthy())
    from harness import council as C
    return C.build(tmp_path, _cfg(), topic="feature-x", size=size)


def test_build_seats_variants_of_the_chosen_model(tmp_path, monkeypatch):
    doc, path = _build(tmp_path, monkeypatch)
    assert path.exists() and json.loads(path.read_text()) == doc
    assert doc["version"] == 2 and doc["mode"] == "variants"
    assert doc["topic"] == "feature-x" and doc["round"] == 0
    assert doc["model"] == "supernova/reason-9"
    seats = doc["seats"]
    assert [s["role"] for s in seats] == ["panel-lead", "panel-peer", "panel-skeptic"]
    assert [s["pin"] for s in seats] == [
        "supernova/reason-9#max",
        "supernova/reason-9#high",
        "supernova/reason-9#medium",
    ]
    assert [s["variant"] for s in seats] == ["max", "high", "medium"]
    assert {s["model"] for s in seats} == {"supernova/reason-9"}
    assert all(s["health"] == "ok" for s in seats)
    assert all(s["strengths"] for s in seats)
    assert seats[0]["released"] == "2026-08-01"
    assert set(seats[0]) >= {"role", "pin", "model", "variant", "upstream",
                             "health", "tier", "free", "context", "strengths",
                             "released", "knowledge", "wins", "losses",
                             "streak", "score", "fallback_pin"}
    assert doc["retired"] == [] and doc["collusion"] == []
    assert doc["model_replaced"] == []


def test_size_four_adds_the_low_edge_variant(tmp_path, monkeypatch):
    doc, _ = _build(tmp_path, monkeypatch, size=4)
    assert [s["role"] for s in doc["seats"]] == [
        "panel-lead", "panel-peer", "panel-skeptic", "panel-edge"]
    assert [s["variant"] for s in doc["seats"]] == ["max", "high", "medium", "low"]
    assert len({s["pin"] for s in doc["seats"]}) == 4


def test_config_size_is_used_when_the_call_omits_one(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    cfg = _cfg()
    cfg["models"]["council"]["size"] = 4
    doc, _ = C.build(tmp_path, cfg, topic="config-size")
    assert len(doc["seats"]) == 4


def test_losses_never_retire_a_variant_seat(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    cfg = _cfg()
    first, _ = C.build(tmp_path, cfg, topic="x")
    lead = first["seats"][0]
    doc = first
    for _ in range(3):
        doc, _ = C.record(tmp_path, cfg, topic="x",
                          votes=[f"{lead['role']}=loss:weak"])
    seat = next(s for s in doc["seats"] if s["role"] == lead["role"])
    assert doc["round"] == 3
    assert seat["pin"] == lead["pin"] and seat["losses"] == 3
    assert doc["retired"] == []
    assert [s["pin"] for s in doc["seats"]] == [s["pin"] for s in first["seats"]]
    # A win resets the streak; no survival rule changes the roster.
    doc, _ = C.record(tmp_path, cfg, topic="x", votes=[f"{lead['role']}=win"])
    seat = next(s for s in doc["seats"] if s["role"] == lead["role"])
    assert seat["wins"] == 1 and seat["streak"] == 1


def test_votes_are_attributed_and_self_votes_are_refused(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    cfg = _cfg()
    doc, _ = C.build(tmp_path, cfg, topic="x")
    a, b = [s["role"] for s in doc["seats"][:2]]
    got, _ = C.record(tmp_path, cfg, topic="x",
                      votes=[f"{a}>{a}=win", f"nobody>{a}=win"])
    assert got["round"] == 0, "a refused ballot must not advance the round"
    assert not any(s["wins"] for s in got["seats"])
    assert any("own answer" in w for w in got["warnings"])
    assert any("not a seat" in w for w in got["warnings"])
    got, _ = C.record(tmp_path, cfg, topic="x", votes=[f"{a}>{b}=win"])
    vote = got["rounds"][-1]["votes"][0]
    assert (vote["voter"], vote["role"], vote["verdict"]) == (a, b, "win")
    target = next(s for s in got["seats"] if s["role"] == b)
    assert target["wins"] == 1 and target["streak"] == 1


def test_history_survives_a_rebuild(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    cfg = _cfg()
    doc, _ = C.build(tmp_path, cfg, topic="x")
    lead = doc["seats"][0]
    C.record(tmp_path, cfg, topic="x", votes=[f"{lead['role']}=win"])
    again, _ = C.build(tmp_path, cfg, topic="x")
    seat = next(s for s in again["seats"] if s["role"] == lead["role"])
    assert seat["pin"] == lead["pin"] and seat["wins"] == 1 and seat["streak"] == 1


def test_phase_roles_keep_the_full_variant_roster(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    cfg = _cfg()
    first, _ = C.build(tmp_path, cfg, topic="phase", size=4)
    pins = {s["role"]: s["pin"] for s in first["seats"]}
    phase, _ = C.build(tmp_path, cfg, topic="phase", size=4,
                       roles=["panel-skeptic", "panel-edge"])
    assert {s["role"]: s["pin"] for s in phase["seats"]} == pins
    assert len(phase["seats"]) == 4


def test_failed_variant_is_reported_not_replaced(tmp_path, monkeypatch):
    health = _healthy()
    health["supernova/reason-9#max"] = _fail("provider.no-route: unsupported effort")
    _home(tmp_path, monkeypatch, health)
    from harness import council as C
    doc, _ = C.build(tmp_path, _cfg(), topic="broken")
    lead = next(s for s in doc["seats"] if s["role"] == "panel-lead")
    assert lead["pin"] == "supernova/reason-9#max"
    assert lead["health"] == "failed"
    assert any("panel-lead supernova/reason-9#max failed" in w
               for w in doc["warnings"])
    assert doc["model_replaced"] == []
    assert {s["pin"] for s in doc["seats"]} == {
        "supernova/reason-9#max", "supernova/reason-9#high",
        "supernova/reason-9#medium"}


def test_a_round_keeps_the_roster_warnings(tmp_path, monkeypatch):
    """A probe failure is about the SEATED ROSTER, not about one round.

    A vote used to replace the whole warnings list, so the next stage lost the
    one line saying a variant was already known dead — and could dispatch it
    with a clean-looking roster.
    """
    health = _healthy()
    health["supernova/reason-9#max"] = _fail("provider.no-route: unsupported effort")
    _home(tmp_path, monkeypatch, health)
    from harness import council as C
    cfg = _cfg()
    first, _ = C.build(tmp_path, cfg, topic="keep-warnings")
    assert any("panel-lead supernova/reason-9#max failed" in w
               for w in first["warnings"])

    doc, _ = C.record(tmp_path, cfg, topic="keep-warnings",
                      votes=["panel-peer>panel-lead=win"])
    assert any("panel-lead supernova/reason-9#max failed" in w
               for w in doc["warnings"])
    # the round's own turnout warning lands on top, never instead
    assert any("one voice" in w for w in doc["warnings"])


def test_missing_model_warns_without_seats(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, model="")
    from harness import council as C
    doc, _ = C.build(tmp_path, _cfg(model=""), topic="none")
    assert doc["seats"] == []
    assert any("no model" in w.lower() for w in doc["warnings"])


def test_sparse_config_still_varies_the_reasoning_depth(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    doc, _ = C.build(tmp_path, {"models": {"model": "supernova/reason-9"}},
                     topic="sparse")
    assert [s["variant"] for s in doc["seats"]] == ["max", "high", "medium"]


def test_cli_council_builds_and_records(tmp_path, monkeypatch, capsys):
    _home(tmp_path, monkeypatch, _healthy())
    from harness.cli import main
    assert main(["--root", str(tmp_path), "models", "council", "--topic", "cli",
                 "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["model"] == "supernova/reason-9"
    role = first["seats"][0]["role"]
    assert main(["--root", str(tmp_path), "models", "council", "--topic", "cli",
                 "--vote", f"{role}=loss", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["round"] == 1 and doc["seats"][0]["losses"] == 1


def test_round_verdict_names_the_seat_the_ballots_backed(tmp_path, monkeypatch):
    """A round is a decision: the most-voted seat and its pin are recorded,
    and a rebuild cannot forget what the round decided."""
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    cfg = _cfg()
    first, _ = C.build(tmp_path, cfg, topic="verdict")
    a, b, c = [s["role"] for s in first["seats"]]
    doc, _ = C.record(tmp_path, cfg, topic="verdict",
                      votes=[f"{a}>{b}=win", f"{c}>{b}=win", f"{b}>{a}=loss"])
    v = doc["verdict"]
    assert (v["role"], v["round"], v["wins"]) == (b, 1, 2)
    assert (v["ballots"], v["voters"]) == (3, 3)
    assert v["pin"] == next(s["pin"] for s in first["seats"] if s["role"] == b)
    again, _ = C.build(tmp_path, cfg, topic="verdict")
    assert again["verdict"]["role"] == b and again["verdict"]["pin"] == v["pin"]


def test_a_single_ballot_round_warns_it_is_one_voice(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    cfg = _cfg()
    first, _ = C.build(tmp_path, cfg, topic="one")
    a, b = [s["role"] for s in first["seats"][:2]]
    doc, _ = C.record(tmp_path, cfg, topic="one", votes=[f"{a}>{b}=win"])
    assert doc["verdict"]["role"] == b and doc["verdict"]["voters"] == 1
    assert any("one voice" in w for w in doc["warnings"])


def test_votes_feed_the_cross_topic_pin_standing(tmp_path, monkeypatch):
    """The topic file is per project; a pin's record follows the model, so
    routing can see it in a later session or another topic."""
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    from harness import models as M
    cfg = _cfg()
    first, _ = C.build(tmp_path, cfg, topic="stand")
    lead, peer, skeptic = [s["role"] for s in first["seats"]]
    C.record(tmp_path, cfg, topic="stand",
             votes=[f"{peer}>{lead}=loss", f"{skeptic}>{lead}=loss"])
    book = M.standing()
    pin = first["seats"][0]["pin"]
    assert book[pin]["losses"] == 2
    assert book[pin]["wins"] == 0


# ---------------------------------------------------------------------------
# Blind judge pass: each seat scores the OTHER seats' anonymized answers
# ---------------------------------------------------------------------------

def _fake_judge(captured, fail_pin=""):
    def ask(pin, prompt, cwd, timeout_s):
        # (pin, prompt): two judge requests run at once, so the fake appends in
        # COMPLETION order — callers must key expectations by pin, not position.
        captured.append((pin, prompt))
        if fail_pin and pin == fail_pin:
            return {"ok": False, "reason": "provider.quota: no credits",
                    "cost": 0.0, "text": "", "error": "provider.quota"}
        sections = {}
        for chunk in prompt.split("### ")[1:]:
            label, _, body = chunk.partition("\n")
            sections[label.strip()] = body.strip()
        scores = {label: (9 if "GOOD" in body else 1 if "BAD" in body else 5)
                  for label, body in sections.items()}
        return {"ok": True, "reason": "", "cost": 0.0,
                "text": json.dumps(scores), "error": ""}
    return ask


def _answers():
    return [{"role": "panel-lead", "text": "BAD plan"},
            {"role": "panel-peer", "text": "GOOD plan"},
            {"role": "panel-skeptic", "text": "MEH plan"}]


def test_judge_scores_anonymized_answers_and_records_ballots(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    from harness import models as M
    cfg = _cfg()
    built, _ = C.build(tmp_path, cfg, topic="judge")
    captured = []
    monkeypatch.setattr(M, "ask_model", _fake_judge(captured))
    doc, _ = C.judge(tmp_path, cfg, topic="judge", answers=_answers())
    assert doc["round"] == 1, "a judge pass is a recorded round"
    assert doc["verdict"]["role"] == "panel-peer" and doc["verdict"]["wins"] == 2
    votes = doc["rounds"][-1]["votes"]
    assert votes and all(v["source"] == "judge" for v in votes)
    assert all(v["voter"] != v["role"] for v in votes), "no seat judges itself"
    assert not any(v["role"] == "panel-lead" for v in votes), \
        "the BAD answer was nobody's best"
    # Blind: every seat was asked, and each prompt omits that judge's own
    # answer, so no judge can see (or score) its own text. Keyed by job pin:
    # with two requests in flight the fakes complete out of seat order, and
    # that completion order is not a contract — the omission is.
    assert len(captured) == 3
    role_of = {str(s["pin"]): str(s["role"]) for s in built["seats"]}
    texts = {a["role"]: a["text"] for a in _answers()}
    assert len(role_of) == 3, role_of
    for pin, prompt in captured:
        own = texts[role_of[pin]]
        assert own not in prompt, (role_of[pin], prompt)
        assert all(t in prompt for r, t in texts.items() if r != role_of[pin]), prompt


def test_judge_needs_two_answers_and_spends_no_request(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    from harness import models as M
    cfg = _cfg()
    C.build(tmp_path, cfg, topic="thin")
    monkeypatch.setattr(M, "ask_model", lambda *a: (_ for _ in ()).throw(
        AssertionError("called without enough answers")))
    doc, _ = C.judge(tmp_path, cfg, topic="thin",
                     answers=[{"role": "panel-lead", "text": "only one"}])
    assert doc["round"] == 0
    assert any("at least two" in w for w in doc["warnings"])


def test_a_failed_judge_warns_instead_of_inventing_a_vote(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    from harness import models as M
    cfg = _cfg()
    first, _ = C.build(tmp_path, cfg, topic="fail")
    lead_pin = first["seats"][0]["pin"]
    monkeypatch.setattr(M, "ask_model", _fake_judge([], fail_pin=lead_pin))
    doc, _ = C.judge(tmp_path, cfg, topic="fail", answers=_answers())
    assert any("judge panel-lead failed" in w for w in doc["warnings"])
    assert doc["round"] == 1, "the other judges still decide the round"
    votes = doc["rounds"][-1]["votes"]
    assert all(v["voter"] != "panel-lead" for v in votes)


def test_a_two_seat_council_cannot_blind_judge(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import council as C
    from harness import models as M
    cfg = _cfg()
    C.build(tmp_path, cfg, topic="two", size=2)
    monkeypatch.setattr(M, "ask_model", lambda *a: (_ for _ in ()).throw(
        AssertionError("a one-other judge cannot rank two answers")))
    doc, _ = C.judge(tmp_path, cfg, topic="two", size=2,
                     answers=[{"role": "panel-lead", "text": "A"},
                              {"role": "panel-peer", "text": "B"}])
    assert doc["round"] == 0
    assert any("fewer than two other answers" in w for w in doc["warnings"])


def test_cli_judges_answers_from_a_file(tmp_path, monkeypatch, capsys):
    _home(tmp_path, monkeypatch, _healthy())
    from harness import models as M
    from harness.cli import main
    monkeypatch.setattr(M, "ask_model", _fake_judge([]))
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(_answers()))
    args = ["--root", str(tmp_path), "models", "council", "--topic", "cli-judge",
            "--answers", str(path), "--json"]
    assert main(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["round"] == 1 and doc["verdict"]["role"] == "panel-peer"
