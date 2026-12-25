"""Model awareness, not routing.

Harness no longer picks a model per worker. The owner runs one model in
opencode, and every harness agent and subagent inherits it; `opencode.json`
(or the TUI model switch) is the only place that choice lives.

This module keeps exactly two jobs:

- `resolve_model()` — which `provider/model` the live session runs on, with the
  fix-it error when none is configured.
- the local cache (`available`, `sync`, `sync_auto`) and `models_status()` —
  what this install can name, what it costs, and provider quota, so the sidebar
  and `harness models status` can answer without probing.

Sources of truth, cheapest first:

- `opencode models` — the models this install can actually name. `harness
  models sync` writes it to `<HARNESS_HOME>/models-available.json`.
- models.dev — cost, context and reasoning support, cached by the same command.
- `harness/data/model-tiers.json` — curated tier/strength patterns that work
  offline and cover provider prefixes the registry renames.

Nothing here fetches during an agent install: no cache means no metadata, never
a surprise network call.
"""
from __future__ import annotations

import datetime
import fnmatch
import json
import os
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path

from . import usage
from .config import user_dir
from .paths import opencode_default_model

MODELS_DEV_URL = "https://models.dev/api.json"
AVAILABLE_TTL_S = 7 * 24 * 3600
REGISTRY_TTL_S = 7 * 24 * 3600
BENCH_STALE_DAYS = 90  # after this the curated benchmark table wants a refresh

_TIER_ORDER = ("cheap", "mid", "strong")


# ---------------------------------------------------------------------------
# Session default
# ---------------------------------------------------------------------------

def resolve_model(model: str = "", cfg: dict | None = None,
                  root: str | Path | None = None) -> str:
    """Explicit `provider/model` passes through; otherwise the configured
    `models.model`, `model_profile`, opencode's default, then the latest
    opencode session model and the TUI's recent model. Raises with a fix-it
    message if none.

    `root` scopes the project `opencode.json` probe: an explicit `--root` (or
    a tool call for another project) must not read the caller's cwd model.
    """
    cfg = cfg or {}
    if model and "/" in model:
        return model
    models = cfg.get("models")
    chosen = models.get("model") if isinstance(models, dict) else ""
    if isinstance(chosen, str) and chosen.strip():
        return chosen.strip()
    prof = str((cfg.get("model_profile") or "")).strip()
    if "/" in prof:  # HARNESS_MODEL=provider/model flows through here
        return prof
    user_default = opencode_default_model(root=root)
    if user_default:
        return user_default
    last = last_session_model()
    if last:
        return last
    recent = _recent_default()
    if recent:
        return recent
    raise RuntimeError(
        "no model configured: set `model` in opencode.json (e.g. "
        "\"model\": \"anthropic/claude-sonnet-4-5\"), export "
        "HARNESS_MODEL=provider/model, or pass --model provider/model")


# ---------------------------------------------------------------------------
# Caches (written by `harness models sync`, read everywhere else)
# ---------------------------------------------------------------------------

def _available_path() -> Path:
    return user_dir() / "models-available.json"


def _registry_path() -> Path:
    return user_dir() / "models-dev.json"


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    from .skillpack import atomic_write
    atomic_write(path, json.dumps(data, indent=1) + "\n")


def _age(data: dict) -> int:
    try:
        return max(0, int(time.time()) - int(data.get("refreshed_at") or 0))
    except Exception:
        return 10 ** 9


def _recent_state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    if base:
        return Path(base) / "opencode" / "model.json"
    return Path.home() / ".local" / "state" / "opencode" / "model.json"


def _recent_state() -> dict:
    """Opencode's recent-state file: capable models `opencode models` omits."""
    path = _recent_state_path()
    try:
        data = json.loads(path.read_text())
    except Exception:
        return {"models": [], "variants": {}}
    if not isinstance(data, dict):
        return {"models": [], "variants": {}}
    models: list[str] = []
    seen: set[str] = set()
    for key in ("recent", "favorite"):
        for entry in (data.get(key) or []):
            if not isinstance(entry, dict):
                continue
            pid = entry.get("providerID")
            mid = entry.get("modelID")
            if not isinstance(pid, str) or not isinstance(mid, str):
                continue
            if not pid or not mid or "/" in pid or "/" in mid:
                continue
            model_id = f"{pid}/{mid}"
            if model_id not in seen:
                seen.add(model_id)
                models.append(model_id)
    variants: dict[str, str] = {}
    vmap = data.get("variant")
    if isinstance(vmap, dict):
        for k, v in vmap.items():
            if isinstance(k, str) and isinstance(v, str):
                variants[k] = v
    return {"models": models, "variants": variants}


def _parse_session_model(raw) -> str:
    """`provider/model` from a session row's model JSON; "" if unusable."""
    if not raw:
        return ""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    try:
        data = json.loads(text) if isinstance(text, str) else text
    except Exception:
        data = text
    if isinstance(data, str):
        pid, sep, mid = data.strip().partition("/")
        return f"{pid}/{mid}" if sep and pid and mid else ""
    if not isinstance(data, dict):
        return ""
    provider = str(data.get("providerID") or "").strip()
    mid = data.get("id")
    if not isinstance(mid, str) or not mid.strip():
        mid = data.get("modelID")
    mid = str(mid or "").strip()
    return f"{provider}/{mid}" if provider and mid else ""


def last_session_model() -> str:
    """The model the latest live opencode root session ran, as `provider/model`.

    The TUI's `model.json` recent list can be stale; the session row is the
    durable record. Reads opencode's DB read-only (`session_v2` first, then an
    older `session` table), ignoring child/archived/blank rows. Best-effort:
    missing or unreadable DB/table/column -> "".
    """
    path = usage.db_path()
    try:
        if not path.exists():
            return ""
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except Exception:
        return ""
    try:
        for table in ("session_v2", "session"):
            try:
                row = con.execute(
                    f"SELECT model FROM {table} WHERE parent_id IS NULL "
                    "AND time_archived IS NULL AND model IS NOT NULL "
                    "AND model <> '' ORDER BY time_updated DESC LIMIT 1"
                ).fetchone()
            except sqlite3.Error:
                continue
            model = _parse_session_model(row[0]) if row else ""
            if model:
                return model
        return ""
    except Exception:
        return ""
    finally:
        try:
            con.close()
        except Exception:
            pass


def _recent_default() -> str:
    """The model the OpenCode TUI used last, as `provider/model`; "" if none.

    Unlike `_recent_state()`, ids containing '/' are kept: the provider/model
    split is at the first '/', so `kilo/reflection/beam-free` is provider
    `kilo` and model `reflection/beam-free`.
    """
    try:
        data = json.loads(_recent_state_path().read_text())
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    for entry in (data.get("recent") or []):
        if not isinstance(entry, dict):
            continue
        pid = entry.get("providerID")
        mid = entry.get("modelID")
        if isinstance(pid, str) and isinstance(mid, str) and pid and mid:
            return f"{pid}/{mid}"
    return ""


def _recent_models() -> list[str]:
    return list(_recent_state().get("models") or [])


def available() -> list[str]:
    """`opencode models` ids from the last sync, plus opencode's recent models."""
    data = _load_json(_available_path(), {})
    cached = [str(m) for m in (data.get("models") or []) if "/" in str(m)]
    recent = [str(m) for m in _recent_models() if "/" in str(m)]
    return sorted(set(cached) | set(recent))


def available_age() -> int:
    return _age(_load_json(_available_path(), {}))


# The registry is ~1 MB of JSON and `classify()` asks for it once per model;
# parsing it per call made `models status` take 23 s for 1000 models. Keyed by
# (mtime_ns, size) so `models sync` still invalidates it.
_REGISTRY_CACHE: tuple[int, int, dict] | None = None


def registry() -> dict:
    """provider -> {models: {id: {cost, limit, reasoning_options, tool_call}}}."""
    global _REGISTRY_CACHE
    path = _registry_path()
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _REGISTRY_CACHE is not None and _REGISTRY_CACHE[:2] == key:
        return _REGISTRY_CACHE[2]
    providers = _load_json(path, {}).get("providers") or {}
    _REGISTRY_CACHE = (key[0], key[1], providers)
    return providers


def registry_age() -> int:
    return _age(_load_json(_registry_path(), {}))


def _opencode_models(timeout: int = 60) -> list[str]:
    try:
        r = subprocess.run(["opencode", "models"], capture_output=True, text=True,
                           timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    return sorted({line.strip() for line in (r.stdout or "").splitlines()
                   if "/" in line and not line.lstrip().startswith("#")})


def _fetch_registry(providers: set[str], timeout: int = 30) -> dict:
    """The models.dev catalog, trimmed to the providers this install uses.

    The full file is ~6 MB and lists 230 providers; only the ones `opencode
    models` named can be used, so the cache keeps cost/limits for those and
    stays small.
    """
    req = urllib.request.Request(MODELS_DEV_URL, headers={"User-Agent": "harness"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out: dict = {}
    for pid, prov in (data or {}).items():
        if providers and pid not in providers:
            continue
        rows = {}
        for mid, m in ((prov or {}).get("models") or {}).items():
            rows[mid] = {
                "name": str(m.get("name") or mid),
                "cost": m.get("cost") or {},
                "limit": (m.get("limit") or {}).get("context", 0),
                "reasoning": bool(m.get("reasoning")),
                "tool_call": m.get("tool_call", True),
                "reasoning_options": m.get("reasoning_options") or [],
                "released": str(m.get("release_date") or ""),
                "knowledge": str(m.get("knowledge") or ""),
                "status": str(m.get("status") or ""),
            }
        if rows:
            out[pid] = {"models": rows}
    return out


def sync(with_registry: bool = True, timeout: int = 30) -> dict:
    """Refresh what this install can name: the model list, then metadata.

    A failed `opencode models` call (empty list) never erases a good cache: the
    previous models stay listed, and `attempted_at`/`error` record the miss.
    """
    before = _load_json(_available_path(), {})
    ids = sorted(set(_opencode_models()) | set(_recent_models()))
    now = int(time.time())
    error = ""
    models = ids
    if ids:
        _write_json(_available_path(), {"refreshed_at": now, "attempted_at": now,
                                        "models": ids, "error": ""})
    else:
        models = [str(m) for m in (before.get("models") or []) if "/" in str(m)]
        error = "opencode models returned no models"
        data = {"attempted_at": now, "models": models, "error": error,
                "refreshed_at": (int(before.get("refreshed_at") or 0) if models
                                 else now)}
        _write_json(_available_path(), data)
    providers = {m.partition("/")[0] for m in models}
    result = {"models": len(models), "providers": len(providers), "registry": 0,
              "error": error}
    if with_registry and ids:
        try:
            reg = _fetch_registry(providers, timeout=timeout)
            _write_json(_registry_path(), {"refreshed_at": now, "providers": reg})
            result["registry"] = sum(len(p.get("models") or {}) for p in reg.values())
        except Exception as e:  # offline is not fatal: patterns still classify
            result["error"] = str(e)[:160]
    return result


def limits_for(model_or_provider: str) -> dict:
    """Free-tier limits for a provider id (or a `provider/model` id)."""
    return usage.limits_for(str(model_or_provider).partition("/")[0])


def sync_auto(cfg: dict | None = None, timeout: int = 30) -> dict:
    """Sync only when the cache is stale, recents moved, or the last try failed.

    An flock makes parallel sessions share one sync; never raises.
    """
    cfgm = (cfg or {}).get("models") or {}
    ttl = int(cfgm.get("sync_ttl_s") or 21600)
    data = _load_json(_available_path(), {})
    reason = ""
    if not data or not data.get("models"):
        reason = "empty"
    elif data.get("error"):
        reason = "error"
    elif _age(data) > ttl:
        reason = "stale"
    else:
        try:
            recent_mtime = int(_recent_state_path().stat().st_mtime)
        except Exception:
            recent_mtime = 0
        if recent_mtime > int(data.get("refreshed_at") or 0):
            reason = "recents"
    if not reason:
        return {"ran": False, "reason": "fresh", "sync": {}}
    lock_path = user_dir() / "models-sync.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
    except Exception:
        return {"ran": False, "reason": "unsupported", "sync": {}}
    handle = None
    try:
        handle = open(lock_path, "w")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
        return {"ran": False, "reason": "locked", "sync": {}}
    try:
        result = sync(timeout=timeout)
    except Exception as e:  # never raise into a session hook
        result = {"models": 0, "providers": 0, "registry": 0,
                  "error": str(e)[:160]}
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            handle.close()
        except Exception:
            pass
    return {"ran": True, "reason": reason, "sync": result}


STATUS_CACHE_VERSION = 2
STATUS_CACHE_TTL_S = 30


def _file_sig(path: Path) -> list[int] | None:
    try:
        st = path.stat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def _status_cache_path() -> Path:
    return user_dir() / "models-status-cache.json"


def _status_key(ttl: int) -> str:
    """Input fingerprint: any model/registry/usage/config change recomputes."""
    package = Path(__file__).resolve().parent / "data"
    parts = {
        "ttl": ttl,
        "available": _file_sig(_available_path()),
        "registry": _file_sig(_registry_path()),
        "recent": _file_sig(_recent_state_path()),
        "ledger": _file_sig(usage.ledger_path()),
        "tiers": _file_sig(package / "model-tiers.json"),
        "benchmarks": _file_sig(package / "model-benchmarks.json"),
        "limits": _file_sig(package / "provider-limits.json"),
        "day": datetime.date.today().isoformat(),
    }
    return json.dumps(parts, sort_keys=True, separators=(",", ":"))


def _compute_status_base() -> dict:
    """The expensive half: classify models, aggregate usage, build quotas."""
    avail = available()
    rec = usage.records()
    rows = [classify(m) for m in avail]
    # Status must answer the same question as `models list`: a model that is
    # not a tool-calling coding agent (an embedding/tts model) is not runnable,
    # so it counts nowhere — not in the totals, provider rows, or quotas.
    eligible = [r for r in rows
                if r["tool_call"] and not excluded(r["model"])]
    by_prov: dict[str, list[dict]] = {}
    for row in eligible:
        by_prov.setdefault(row["model"].partition("/")[0], []).append(row)
    providers = sorted(by_prov)
    usage_rows = {str(r.get("key")): r for r in
                  (usage.summary(hours=24, by="provider", rows=rec).get("rows") or [])}
    quotas: dict[str, dict] = {}
    provider_rows = []
    for prov in providers:
        quotas[prov] = usage.quota_state(prov, rows=rec)
        urow = usage_rows.get(prov) or {}
        mine = by_prov[prov]
        provider_rows.append({
            "provider": prov,
            "models": len(mine),
            "free": sum(1 for r in mine if r["free"]),
            "usage_24h": {"calls": int(urow.get("calls") or 0),
                          "input": int(urow.get("input") or 0),
                          "output": int(urow.get("output") or 0),
                          "cost": float(urow.get("cost") or 0.0)},
            "limits": usage.limits_for(prov),
            "quota": quotas[prov],
        })
    recent = []
    for model in (_recent_state().get("models") or [])[:10]:
        cand = classify(model)
        recent.append({"model": model, "tier": cand["tier"],
                       "free": cand["free"],
                       "context": int(cand.get("context") or 0),
                       "strengths": list(cand.get("strengths") or []),
                       "released": cand.get("released") or "",
                       "knowledge": cand.get("knowledge") or "",
                       "deprecated": bool(cand.get("deprecated"))})
    return {
        "available": len(avail),
        "eligible": len(eligible),
        "providers": provider_rows,
        "recent": recent,
        "quotas": quotas,
        "counts": {"available": len(eligible),
                   "free": sum(1 for r in eligible if r["free"]),
                   "strong_free": sum(1 for r in eligible
                                      if r["free"] and r["tier"] == "strong")},
        "providers_count": len(providers),
    }


def models_status(cfg: dict, project: str | Path = ".") -> dict:
    """Fast model awareness for the sidebar and CLI: cached data only, no probes.

    The expensive half (classify each model, parse the usage ledger, build
    quotas) is cached by input fingerprint for a short TTL. The dynamic fields
    (`now`, sync age/stale, warnings) are rebuilt on every call.
    """
    cfgm = cfg.get("models") or {}
    ttl = int(cfgm.get("sync_ttl_s") or 21600)
    data = _load_json(_available_path(), {})
    key = _status_key(ttl)
    cached = _load_json(_status_cache_path(), {})
    base: dict | None = None
    if (isinstance(cached, dict) and cached.get("version") == STATUS_CACHE_VERSION
            and cached.get("key") == key
            and 0 <= time.time() - float(cached.get("at") or 0) <= STATUS_CACHE_TTL_S):
        candidate = cached.get("base")
        if isinstance(candidate, dict) and "counts" in candidate:
            base = candidate
    if base is None:
        base = _compute_status_base()
        try:
            from .skillpack import atomic_write
            atomic_write(_status_cache_path(), json.dumps({
                "version": STATUS_CACHE_VERSION, "at": time.time(),
                "key": key, "base": base,
            }, separators=(",", ":")) + "\n")
        except Exception:
            pass
    age_s = available_age()
    warnings: list[str] = []
    if not base.get("available"):
        warnings.append("no models — run `harness models sync`")
    if age_s > ttl:
        warnings.append(f"model list is {age_s // 3600}h old — run `harness models sync --auto`")
    if data.get("error"):
        warnings.append(f"last sync failed: {str(data.get('error'))[:120]}")
    bench_days = _bench_age_days()
    if base.get("available") and bench_days > BENCH_STALE_DAYS:
        warnings.append(f"benchmark table is {bench_days}d old — refresh "
                        "harness/data/model-benchmarks.json from the benchmark sites")
    for prov, quota in (base.get("quotas") or {}).items():
        if quota.get("exhausted"):
            warnings.append(f"provider quota exhausted: {prov}")
    return {
        "schema": 1,
        "now": int(time.time()),
        "sync": {"models": int(base.get("eligible") or 0),
                 "providers": int(base.get("providers_count") or 0),
                 "age_s": age_s, "stale": age_s > ttl,
                 "last_error": str(data.get("error") or "")},
        "counts": base["counts"],
        "recent": base.get("recent") or [],
        "providers": base.get("providers") or [],
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Classification: tier, free/paid, strengths
# ---------------------------------------------------------------------------

_PATTERNS: list[dict] | None = None
_EXCLUDE: list[str] = []
_BENCH_PATTERNS: list[dict] | None = None
_BENCH_AS_OF = ""


def _patterns() -> list[dict]:
    global _PATTERNS, _EXCLUDE
    if _PATTERNS is None:
        try:
            data = json.loads((Path(__file__).resolve().parent / "data" /
                               "model-tiers.json").read_text())
            _PATTERNS = [p for p in (data.get("patterns") or [])
                         if isinstance(p, dict) and p.get("match")]
            _EXCLUDE = [str(p).lower() for p in (data.get("exclude") or [])]
        except Exception:
            _PATTERNS, _EXCLUDE = [], []
    return _PATTERNS


def _benchmarks() -> tuple[list[dict], str]:
    """(patterns, as_of) from the shipped harness/data/model-benchmarks.json.

    Curated benchmark evidence, refreshed by editing the file — nothing here
    fetches at read time. First matching pattern wins. An entry's `tier`
    overrides the curated pattern tier when the sites contradict it, and its
    `score` grades the model for display. Same shape as `_patterns()`, same
    cache lifetime.
    """
    global _BENCH_PATTERNS, _BENCH_AS_OF
    if _BENCH_PATTERNS is None:
        try:
            data = json.loads((Path(__file__).resolve().parent / "data" /
                               "model-benchmarks.json").read_text())
            _BENCH_PATTERNS = [p for p in (data.get("patterns") or [])
                               if isinstance(p, dict) and p.get("match")]
            _BENCH_AS_OF = str(data.get("as_of") or "")
        except Exception:
            _BENCH_PATTERNS, _BENCH_AS_OF = [], ""
    return _BENCH_PATTERNS, _BENCH_AS_OF


def _bench_age_days() -> int:
    """Days since the benchmark table's `as_of`; 0 when unreadable."""
    _, as_of = _benchmarks()
    try:
        return max(0, (datetime.date.today() -
                       datetime.date.fromisoformat(as_of)).days)
    except Exception:
        return 0


def excluded(model_id: str) -> bool:
    """True for models that are not coding agents at all."""
    _patterns()  # fills _EXCLUDE
    low = str(model_id).lower()
    return any(fnmatch.fnmatch(low, pat) for pat in _EXCLUDE)


def _guess_strengths(model_id: str) -> list[str]:
    low = str(model_id).lower()
    out = []
    for key, tag in (("code", "code"), ("reason", "reasoning"), ("think", "reasoning"),
                     ("vision", "vision"), ("vl", "vision"),
                     ("flash", "fast"), ("mini", "fast"), ("nano", "fast"),
                     ("lightning", "fast")):
        if key in low and tag not in out:
            out.append(tag)
    return out


def classify(model_id: str, reg: dict | None = None) -> dict:
    """One model's facts: tier, free, cost, context, strengths.

    A curated pattern wins over cost (a cheap haiku is still 'cheap' whatever a
    gateway charges); cost fills the gap for models no pattern knows, so a new
    model is described by what it costs rather than hidden.
    """
    reg = registry() if reg is None else reg
    prov, _, mid = str(model_id).partition("/")
    meta = (((reg.get(prov) or {}).get("models") or {}).get(mid)) or {}
    cost = meta.get("cost") or {}
    inp = float(cost.get("input") or 0)
    outp = float(cost.get("output") or 0)
    known_cost = bool(cost)
    free = bool(known_cost and inp == 0 and outp == 0) or str(model_id).lower().endswith(
        ("-free", ":free"))
    tier, strengths = "", []
    low = str(model_id).lower()
    for pat in _patterns():
        if fnmatch.fnmatch(low, str(pat.get("match", "")).lower()):
            tier = str(pat.get("tier") or "")
            strengths = [str(s) for s in (pat.get("strengths") or [])]
            if "free" in pat:
                free = bool(pat["free"]) or free
            break
    # Curated benchmark evidence (model-benchmarks.json): a tier entry wins
    # over the pattern because the sites contradict it; a score entry grades
    # the model for display. Unbenchmarked models keep the pattern.
    bench, bench_source = None, ""
    for pat in _benchmarks()[0]:
        if fnmatch.fnmatch(low, str(pat.get("match", "")).lower()):
            try:
                bench = int(pat["score"]) if pat.get("score") is not None else None
            except Exception:
                bench = None
            if str(pat.get("tier") or "") in ("cheap", "mid", "strong"):
                tier = str(pat["tier"])
            bench_source = str(pat.get("source") or "")
            break
    if not tier:
        tier = ("cheap" if inp <= 1.0 else "mid" if inp <= 5.0 else "strong") \
            if known_cost else "mid"
    status = str(meta.get("status") or "").lower()
    # Curated strengths lead; name evidence the pattern did not mention (a
    # `-vl-` vision model, a `mini` fast model) is appended, never dropped.
    merged = list(strengths)
    merged += [s for s in _guess_strengths(model_id) if s not in merged]
    return {
        "model": model_id, "tier": tier, "free": free,
        "cost_in": inp, "cost_out": outp,
        "context": int((meta.get("limit") or 0) or 0),
        "reasoning": bool(meta.get("reasoning")),
        "tool_call": bool(meta.get("tool_call", True)),
        "strengths": merged,
        "score": bench,
        "bench": bench_source,
        "released": str(meta.get("released") or ""),
        "knowledge": str(meta.get("knowledge") or ""),
        "deprecated": status == "deprecated",
        "known": bool(meta),
    }
