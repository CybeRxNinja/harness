"""The effective stage plan the orchestrator follows for one project.

The five stage ids are semantic and always run in ``STAGE_ORDER``; project
config decides which of them run, who runs them, when planning is needed, and
the spawn budget. ``harness pipeline`` and the plugin's ``pipeline`` tool both
read this module, so the agent prompt never hard-codes a project's process.
"""
from __future__ import annotations

from pathlib import Path

STAGE_ORDER = ("triage", "plan", "build", "verify", "report")

# Roles opencode provides itself; every other role is installed as a native
# `harness-<role>.md` file. The plan must name what a dispatch actually takes,
# or an orchestrator that follows it literally spawns an id that does not exist.
BUILTIN_ROLES = frozenset({"general", "build", "plan"})

PLAN_TRIGGERS = {
    "multi_file": "the task touches more than one file or module",
    "ambiguous": "the design is ambiguous or has competing options",
    "interface": "it changes a public interface, schema, config or permission",
    "security": "it is security or trust-boundary sensitive",
    "hard_to_undo": "the change is hard to undo",
}

# Per-stage defaults. A stage's `enabled` is a bool except plan, where
# "auto" means triage decides and true means always plan. `optional` is for
# verify: those workers run only for a named concrete risk.
STAGE_DEFAULTS = {
    "triage": {"enabled": True, "workers": [], "optional": [], "note": ""},
    "plan": {"enabled": "auto",
             "workers": ["plan-consultant", "plan-reviewer"],
             "optional": [], "note": ""},
    "build": {"enabled": True, "workers": ["general"], "optional": [], "note": ""},
    "verify": {"enabled": True, "workers": ["test-engineer"],
               "optional": ["code-reviewer"], "note": ""},
    "report": {"enabled": True, "workers": [], "optional": [], "note": ""},
}

DEFAULT_PIPELINE = {
    "stages": {sid: dict(spec) for sid, spec in STAGE_DEFAULTS.items()},
    "plan_when": list(PLAN_TRIGGERS),
    "max_spawns": 8,
}

_FIELDS = {"enabled", "workers", "optional", "note"}


def _fail(where: str, message: str) -> None:
    raise ValueError(f"pipeline.{where} {message}")


def _roles(value, where: str) -> list[str]:
    if not isinstance(value, list):
        _fail(where, "must be a list of worker role names")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            _fail(where, "must contain non-empty role names")
        out.append(item.strip())
    if len(set(out)) != len(out):
        _fail(where, "must not repeat a role")
    return out


def _pipeline(cfg: dict) -> dict:
    p = (cfg or {}).get("pipeline")
    if p is None:
        return DEFAULT_PIPELINE
    if not isinstance(p, dict):
        raise ValueError("pipeline must be an object")
    return p


def stages(cfg: dict) -> list[dict]:
    """Validated, ordered stage rows, including disabled stages."""
    p = _pipeline(cfg)
    raw = p.get("stages", DEFAULT_PIPELINE["stages"])
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        _fail("stages", "must be an object keyed by stage id")
    unknown = sorted(set(raw) - set(STAGE_ORDER))
    if unknown:
        _fail("stages", f"has unknown stage(s): {', '.join(unknown)} "
                        f"(known: {', '.join(STAGE_ORDER)})")

    out: list[dict] = []
    for order, sid in enumerate(STAGE_ORDER, 1):
        spec = raw.get(sid, {})
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            _fail(f"stages.{sid}", "must be an object")
        extra = sorted(set(spec) - _FIELDS)
        if extra:
            _fail(f"stages.{sid}", f"has unknown key(s): {', '.join(extra)}")
        s = dict(STAGE_DEFAULTS[sid])
        s.update(spec)

        if sid == "plan":
            if type(s["enabled"]) is not bool and s["enabled"] != "auto":
                _fail("stages.plan.enabled", 'must be true, false or "auto"')
            # Normalize so the JSON document and summary agree: only a real
            # bool or the literal "auto" survives (0/1 are not accepted).
            s["enabled"] = (s["enabled"] if type(s["enabled"]) is bool else "auto")
        else:
            if not isinstance(s["enabled"], bool):
                _fail(f"stages.{sid}.enabled", "must be true or false")

        s["workers"] = _roles(s.get("workers"), f"stages.{sid}.workers")
        s["optional"] = _roles(s.get("optional"), f"stages.{sid}.optional")
        if sid in ("triage", "report") and s["workers"]:
            _fail(f"stages.{sid}.workers", "must be empty — the orchestrator runs this stage")
        if sid in ("plan", "build", "verify") and not s["workers"]:
            _fail(f"stages.{sid}.workers", "must name at least one worker")
        if s["optional"] and sid != "verify":
            _fail(f"stages.{sid}.optional", "is only valid on the verify stage")

        note = s.get("note", "")
        if not isinstance(note, str):
            _fail(f"stages.{sid}.note", "must be a string")
        if len(note) > 500:
            _fail(f"stages.{sid}.note", "must be at most 500 characters")
        s["note"] = " ".join(note.split())

        out.append({"order": order, "id": sid, **s})
    # Resolve each role to its dispatchable agent id once, so the summary the
    # orchestrator reads names `harness-plan-consultant`, not a bare role.
    for s in out:
        s["dispatch"] = [dispatch_id(r) for r in s["workers"]]
        s["optional_dispatch"] = [dispatch_id(r) for r in s["optional"]]
    return out


def dispatch_id(role: str) -> str:
    """The agent id a stage role is spawned as. Unknown roles keep the shape
    `harness-<role>` so `pipeline --check` reports the missing file by name."""
    role = str(role)
    if role in BUILTIN_ROLES:
        return role
    return role if role.startswith("harness-") else f"harness-{role}"


def plan_when(cfg: dict) -> list[dict]:
    """The trigger rows triage uses to decide whether planning is needed."""
    p = _pipeline(cfg)
    raw = p.get("plan_when", DEFAULT_PIPELINE["plan_when"])
    if not isinstance(raw, list):
        _fail("plan_when", "must be a list of trigger ids")
    unknown = sorted({str(t) for t in raw} - set(PLAN_TRIGGERS))
    if unknown:
        _fail("plan_when", f"has unknown trigger(s): {', '.join(unknown)} "
                           f"(known: {', '.join(PLAN_TRIGGERS)})")
    seen: list[str] = []
    for trigger in raw:
        if not isinstance(trigger, str) or not trigger.strip():
            _fail("plan_when", "must contain non-empty trigger ids")
        if trigger not in seen:
            seen.append(trigger)
    return [{"id": t, "text": PLAN_TRIGGERS[t]} for t in seen]


def max_spawns(cfg: dict) -> int:
    p = _pipeline(cfg)
    raw = p.get("max_spawns", DEFAULT_PIPELINE["max_spawns"])
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 50:
        _fail("max_spawns", "must be an int from 1 to 50")
    return raw


def effective(cfg: dict, info: dict | None = None, root: str = ".") -> dict:
    """The plan document shared by `harness pipeline` and the plugin tool."""
    info = info or {}
    doc = {
        "root": str(root),
        "sources": {
            "defaults": True,
            "user": info.get("user"),
            "project": info.get("project"),
        },
        # The owner's one model choice is part of the plan: every worker in
        # every stage inherits it. It defaults to the model opencode itself
        # runs with; empty only when no model is configured anywhere. Keeping
        # it in the document is what makes the sidebar row change when the
        # model moves.
        "model": _owner(cfg, root)[0],
        "model_source": _owner(cfg, root)[1],
        "stages": stages(cfg),
        "plan_when": plan_when(cfg),
        "max_spawns": max_spawns(cfg),
    }
    doc["summary"] = summary(doc)
    return doc


def _owner(cfg: dict, root: str | Path | None = None) -> tuple[str, str]:
    from .config import owner_model  # config imports this module at import time
    return owner_model(cfg or {}, root)


def summary(doc: dict) -> str:
    """One-screen text plan; the plugin returns this verbatim."""
    sources = []
    if doc.get("sources", {}).get("project"):
        sources.append(f"project {doc['sources']['project']}")
    if doc.get("sources", {}).get("user"):
        sources.append(f"user {doc['sources']['user']}")
    lines = [
        f"pipeline for {doc.get('root') or '.'}",
        f"source: {'; '.join(sources) or 'defaults'}",
        f"model: {doc.get('model') or 'unresolved (set models.model or opencode.json)'}"
        + (f" (from {doc['model_source']})"
           if doc.get("model") and doc.get("model_source") != "models.model" else ""),
    ]
    plan_disabled = False
    for s in doc.get("stages") or []:
        label = f"{s['order']}. {s['id']}"
        if s.get("enabled") is False:
            if s["id"] == "plan":
                plan_disabled = True
            lines.append(f"{label} — SKIPPED")
            continue
        who = " + ".join(s.get("dispatch") or s.get("workers") or []) or "orchestrator (no spawn)"
        bits = []
        if s["id"] == "plan":
            bits.append("when: always" if s.get("enabled") is True
                        else "when: auto (triage decides)")
        line = f"{label} — {who}"
        if bits:
            line += "; " + "; ".join(bits)
        lines.append(line)
        if s.get("optional"):
            opt = s.get("optional_dispatch") or s["optional"]
            lines.append(f"   optional for a named risk: {' + '.join(opt)}")
        if s.get("note"):
            lines.append(f"   note: {s['note']}")
    plan = next((s for s in doc.get("stages") or [] if s["id"] == "plan"), None)
    if plan_disabled:
        lines.append("plan when: disabled")
    elif plan and plan.get("enabled") is True:
        lines.append("plan when: always")
    elif doc.get("plan_when"):
        lines.append("plan when: " + "; ".join(
            f"{t['id']}: {t['text']}" for t in doc["plan_when"]))
    else:
        lines.append("plan when: never automatically — no trigger applies; "
                     "set stages.plan.enabled true to always plan")
    lines.append(f"spawn budget: {doc.get('max_spawns', 8)}")
    lines.append("Follow this order. A SKIPPED stage does not run; each "
                 "`note` is a binding instruction.")
    return "\n".join(lines)


def check(doc: dict, known: set[str] | list[str]) -> dict:
    """Every worker role the plan names must resolve to a spawnable agent.

    `known` is what this install can actually dispatch: the roles whose
    `harness-<role>.md` file is installed plus opencode's own builtins. A
    disabled stage is checked too — enabling it later must not turn a typo
    into a failed spawn at task time.
    """
    known_roles = {str(r) for r in known}

    def resolvable(role: str) -> bool:
        """A role is fine either bare (installed role, builtin) or prefixed."""
        if role in known_roles:
            return True
        return role.startswith("harness-") and role[len("harness-"):] in known_roles

    roles: list[dict] = []
    for s in doc.get("stages") or []:
        for kind in ("workers", "optional"):
            for role in s.get(kind) or []:
                role = str(role)
                roles.append({"stage": s["id"], "kind": kind, "role": role,
                              "agent": dispatch_id(role),
                              "ok": resolvable(role)})
    missing = [r for r in roles if not r["ok"]]
    return {"ok": not missing, "roles": roles, "missing": missing}
