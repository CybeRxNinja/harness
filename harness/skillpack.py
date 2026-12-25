"""Skill packs: import proven packs, and draft one from this project's memory.

opencode already does the "automatic" half of skills: it discovers every
`SKILL.md` under `<project>/.opencode/skills` and `~/.config/opencode/skills`,
advertises each one (id + name + description) at every model step, and loads a
body only when the model asks for it. A skill in a location the host does not
watch is invisible no matter how good it is — so "use the right skill
automatically" is mostly a placement problem.

This module adds the missing halves:

- `install_pack()` — fetch a pack from GitHub (or use a local checkout), scan it
  for `SKILL.md`, refuse credentials/binaries/oversized files, and install each
  skill where the host discovers it, with provenance beside it.
- `sources()` — the curated packs worth importing (license + note + the
  subdirectory their skills live in).
- `draft_skill()` — turn this project's durable memory (MEMORY.md lessons and
  classified facts) into a staged `skill-create`, so a repeated procedure found
  in the work can become a skill without writing it from a blank page.

Imported skills are untrusted text: the importer copies only files (never
symlinks), refuses anything that looks like a credential, and records the repo,
commit and license next to the skill so a review can start from facts.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .memory import is_secretish, memory_file, normalize
from .paths import opencode_config_dir, state_file
from .skills import _frontmatter, seed_source

SOURCE_FILE = ".harness-source.json"
MAX_SKILLS = 40
MAX_FILES = 40
MAX_FILE_BYTES = 200_000
MAX_SKILL_BYTES = 2_000_000
MAX_DEPTH = 8
CLONE_TIMEOUT = 120
EXCLUDED = {".git", "node_modules", "__pycache__"}
AGENTS_FILE = ".harness-agents.json"


class SkillPackError(RuntimeError):
    """A pack could not be read or installed; the message is user-facing."""


def atomic_write(path: str | Path, data: bytes | str) -> None:
    """Write one file atomically: unique temp in the same dir, fsync, replace.

    Existing permissions are preserved; a new file gets 0644 (the mode plain
    write_bytes/write_text produced under the usual umask). A failed write
    leaves the old file intact and removes its temp file.
    """
    path = Path(path)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                    dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Curated sources
# ---------------------------------------------------------------------------

def catalog_path() -> Path:
    """`harness/data/skill-sources.json` from the package, repo checkout, or tree."""
    try:
        from importlib.resources import files as _rf
        p = _rf("harness") / "data" / "skill-sources.json"
        if p.is_file():
            return Path(str(p))
    except Exception:
        pass
    for cand in (
        Path(__file__).resolve().parent / "data" / "skill-sources.json",
        Path(__file__).resolve().parent.parent / "harness" / "data" / "skill-sources.json",
    ):
        if cand.is_file():
            return cand
    return Path(__file__).resolve().parent / "data" / "skill-sources.json"


def load_sources() -> list[dict]:
    try:
        data = json.loads(catalog_path().read_text())
    except Exception:
        return []
    out = []
    for row in data.get("sources", []):
        if not isinstance(row, dict) or not row.get("repo"):
            continue
        out.append({
            "alias": str(row.get("alias", "")),
            "repo": str(row["repo"]),
            "path": str(row.get("path", "")),
            "license": str(row.get("license", "")),
            "note": str(row.get("note", "")),
        })
    return out


def find_source(spec: str) -> dict | None:
    """Match a curated entry by alias or repo (case-insensitive)."""
    want = str(spec or "").strip().lower()
    for row in load_sources():
        if want and want in (row["alias"].lower(), row["repo"].lower()):
            return row
    return None


def sources(query: str = "") -> list[dict]:
    """Curated packs, optionally filtered by a term in alias/repo/note."""
    q = normalize(query).lower()
    rows = load_sources()
    if q:
        rows = [r for r in rows if q in f"{r['alias']} {r['repo']} {r['note']}".lower()]
    return rows


# ---------------------------------------------------------------------------
# Specs: local dir | owner/repo[@ref] | github URL (optionally /tree/<ref>/<sub>)
# ---------------------------------------------------------------------------

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def parse_spec(spec: str, ref: str = "") -> dict:
    """Normalise a pack spec to {kind, path|owner/repo, ref, subpath}."""
    raw = str(spec or "").strip()
    if not raw:
        raise SkillPackError("skills add needs a repo (owner/repo), a GitHub URL, or a local directory")
    local = Path(raw.replace("~", str(Path.home()))).expanduser()
    if local.is_dir():
        return {"kind": "local", "path": str(local.resolve()), "repo": str(local.resolve()),
                "ref": "", "subpath": ""}
    if "://" in raw:
        u = urlsplit(raw)
        if u.netloc.lower() not in ("github.com", "www.github.com"):
            raise SkillPackError(f"unsupported host {u.netloc!r}: use a github.com repo or a local directory")
        parts = [p for p in u.path.split("/") if p]
        if len(parts) < 2:
            raise SkillPackError(f"not a repository URL: {raw}")
        owner, repo = parts[0], parts[1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        use_ref, subpath = (u.fragment or ref), ""
        if len(parts) > 3 and parts[2] in ("tree", "blob"):
            use_ref = parts[3]
            subpath = "/".join(parts[4:])
        return _remote(owner, repo, use_ref, subpath)
    use_ref, left = ref, raw
    if "@" in raw and "://" not in raw:
        left, _, inline = raw.partition("@")
        if inline:
            use_ref = inline
    parts = [p for p in left.split("/") if p]
    if len(parts) != 2:
        raise SkillPackError(f"not a repo spec: {raw!r} (expected owner/repo, a GitHub URL, or a local directory)")
    return _remote(parts[0], parts[1], use_ref, "")


_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _member(base: Path, rel: str) -> Path | None:
    """Return a path inside `base`, or None for an absolute/escaping member."""
    text = str(rel or "").strip()
    if not text or "\x00" in text:
        return None
    p = Path(text)
    if p.is_absolute() or ".." in p.parts:
        return None
    try:
        base_r = base.resolve()
        target = base / p
        resolved = target.resolve()
    except OSError:
        return None
    if resolved != base_r and base_r not in resolved.parents:
        return None
    return target


def _remote(owner: str, repo: str, ref: str, subpath: str) -> dict:
    for part in (owner, repo):
        if not _NAME_RE.match(part) or part in (".", ".."):
            raise SkillPackError(f"invalid repository name: {owner}/{repo}")
    if repo.endswith(".git"):
        repo = repo[:-4]
    ref_text = str(ref or "")
    if ref_text and (len(ref_text) > 200 or not _REF_RE.match(ref_text) or ".." in ref_text):
        raise SkillPackError(f"invalid git ref: {ref_text!r}")
    return {"kind": "github", "owner": owner, "repo": repo, "path": "",
            "ref": ref_text, "subpath": str(subpath or "")}


def _git(args: list[str], cwd: Path | None = None) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None,
                           capture_output=True, text=True, timeout=CLONE_TIMEOUT)
    except FileNotFoundError:
        raise SkillPackError("git is not installed — install git, or pass a local directory")
    except subprocess.TimeoutExpired:
        raise SkillPackError(f"git {args[0]} timed out after {CLONE_TIMEOUT}s")
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        raise SkillPackError(f"git {args[0]} failed: {tail[-1][:240] if tail else 'unknown error'}")
    return r.stdout


def _pull(dest: Path, ref: str = "") -> bool:
    """Move a cached clone to the remote head. False when that is impossible.

    A cached clone is a snapshot, not upstream. `skills update` used to diff
    against the last clone, so a pack that moved on after the import reported
    "unchanged" until `--refresh` re-cloned it. Fetching in place is the same
    shallow clone, current.
    """
    try:
        _git(["fetch", "--depth", "1", "origin", ref or "HEAD"], cwd=dest)
        _git(["reset", "--hard", "FETCH_HEAD"], cwd=dest)
        return True
    except SkillPackError:
        return False


def fetch_pack(spec: str, cache_root: Path, refresh: bool = False, ref: str = "",
               pull: bool = False) -> dict:
    """Resolve a spec to a local pack root; clones GitHub packs into the cache.

    `pull` asks the cached clone for upstream's current head (what an update
    means); an unreachable remote is reported as `stale` instead of raising, so
    an offline run still repairs drift it can see locally.
    """
    src = parse_spec(spec, ref)
    if src["kind"] == "local":
        return {**src, "root": src["path"], "commit": "", "stale": False}
    dest = Path(cache_root) / f"{src['owner']}--{src['repo']}"
    if refresh and dest.exists():
        shutil.rmtree(dest)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        args = ["clone", "--depth", "1", "--single-branch"]
        if src["ref"]:
            args += ["--branch", src["ref"]]
        args += [f"https://github.com/{src['owner']}/{src['repo']}.git", str(dest)]
        _git(args)
    stale = False
    if pull and not refresh and dest.exists():
        stale = not _pull(dest, src["ref"])
    commit = ""
    try:
        commit = _git(["rev-parse", "HEAD"], cwd=dest).strip()
    except SkillPackError:
        commit = ""
    return {**src, "root": str(dest), "commit": commit, "stale": stale}


def _resolve_pack(spec: str, ref: str, root: Path, *, refresh: bool = False,
                  pull: bool = False) -> dict:
    """Provenance spec -> pack root, or {error}. One rule for skills and agents."""
    local = Path(spec).expanduser()
    if local.is_dir():
        return {"root": str(local.resolve()), "commit": "", "stale": False}
    if "/" not in spec:
        return {"error": f"{spec!r} is neither an owner/repo nor a local directory"}
    try:
        return fetch_pack(f"{spec}@{ref}" if ref else spec,
                          state_file(root, "skill-cache"), refresh=refresh, pull=pull)
    except SkillPackError as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Reading a pack
# ---------------------------------------------------------------------------

def _skill_id(name: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    return out[:64]


MAX_SCANNED = 2_000


def _pack_base(root: str | Path, subpath: str) -> Path:
    """The directory a pack's skills are scanned from, confined to the pack."""
    base = Path(root).resolve()
    if not subpath:
        return base
    target = (base / subpath).resolve()
    # `..` in a --path must not walk out of the checkout.
    if target != base and base not in target.parents:
        raise SkillPackError(f"path escapes the pack: {subpath}")
    if not target.is_dir():
        raise SkillPackError(f"no such directory in the pack: {subpath}")
    return target


def discover(root: str | Path, subpath: str = "",
             wanted: set[str] | None = None) -> tuple[list[Path], bool]:
    """SKILL.md paths under `subpath` (or the pack root), confined and bounded.

    Returns (paths, truncated). The cap applies to the KEPT list and the scan
    itself is bounded, so `--only skill-44` can reach skill 44 of a large pack
    — filtering after the cap made everything past MAX_SKILLS unimportable.
    """
    base = _pack_base(root, subpath)
    eligible = (
        md for md in sorted(base.rglob("SKILL.md"))
        if not any(part.startswith(".") or part in EXCLUDED
                   for part in md.relative_to(base).parts)
        and len(md.relative_to(base).parts) <= MAX_DEPTH
    )
    found: list[Path] = []
    scanned = 0
    truncated = False
    for md in eligible:
        scanned += 1
        if scanned > MAX_SCANNED:
            truncated = True
            break
        if wanted is not None and _skill_id(md.parent.name).lower() not in wanted:
            continue
        found.append(md)
        if len(found) >= MAX_SKILLS:
            # Only claim "left behind" when something actually was.
            truncated = wanted is None and next(eligible, None) is not None
            break
    return found, truncated


def _seed_ids() -> set[str]:
    """Ids of the bundled seed skills, for the shadow notice."""
    root = seed_source()
    return {_skill_id(p.parent.name) for p in root.rglob("SKILL.md")} if root else set()


def _available_ids(root: str | Path, subpath: str, limit: int = 20) -> list[str]:
    """Ids in a pack, for the "--only matched nothing" message. No file reads."""
    base = _pack_base(root, subpath)
    ids: set[str] = set()
    for n, md in enumerate(base.rglob("SKILL.md")):
        if n >= MAX_SCANNED:
            break
        rel = md.relative_to(base)
        if any(part.startswith(".") or part in EXCLUDED for part in rel.parts):
            continue
        i = _skill_id(md.parent.name)
        if i:
            ids.add(i)
    return sorted(ids)[:limit]


def _skill_files(skill_dir: Path) -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    total = 0
    for p in sorted(skill_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(skill_dir)
        if any(part.startswith(".") or part in EXCLUDED for part in rel.parts):
            continue
        size = p.stat().st_size
        if size > MAX_FILE_BYTES:
            raise SkillPackError(f"{rel} is {size} bytes (cap {MAX_FILE_BYTES})")
        total += size
        if total > MAX_SKILL_BYTES:
            raise SkillPackError(f"skill is larger than {MAX_SKILL_BYTES} bytes")
        files.append((p, str(rel)))
        if len(files) > MAX_FILES:
            raise SkillPackError(f"more than {MAX_FILES} files")
    return files


def read_skill(md: Path) -> dict:
    """One pack skill as {id,name,description,files} or {skip: reason}."""
    fm = _frontmatter(md)
    sid = _skill_id(md.parent.name)
    if not sid:
        return {"skip": f"{md.parent.name!r} does not make a usable id"}
    description = " ".join(str(fm.get("description") or "").split())
    if not description:
        # The host only advertises skills that have a description, so installing
        # one would add a file the model can never be shown.
        return {"id": sid, "skip": "no description in frontmatter"}
    try:
        files = _skill_files(md.parent)
    except SkillPackError as e:
        return {"id": sid, "skip": str(e)}
    payload: list[tuple[Path, str, bytes]] = []
    for path, rel in files:
        try:
            data = path.read_bytes()
        except OSError as e:
            return {"id": sid, "skip": f"unreadable {rel}: {e}"}
        if b"\x00" in data[:4096]:
            return {"id": sid, "skip": f"{rel} is binary"}
        text = data.decode("utf-8", "replace")
        if is_secretish(text):
            return {"id": sid, "skip": f"{rel} looks like it contains a credential"}
        payload.append((path, rel, data))
    return {
        "id": sid,
        "name": str(fm.get("name") or md.parent.name),
        "description": description[:240],
        "dir": md.parent,
        "files": payload,
    }


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------

def _target_root(root: Path, global_: bool) -> Path:
    return (opencode_config_dir() if global_ else root / ".opencode") / "skills"


def install_root(root: str | Path, global_: bool = False) -> Path:
    """Where skills land — a directory the host itself discovers.

    Public because the CLI's `skills approve` needs the same answer: an
    approved draft written to harness' private overlay would never be
    advertised to the model, which is the one failure this module exists to
    prevent.
    """
    return _target_root(Path(root).resolve(), global_)


def _source_id(fetched: dict) -> str:
    """Provenance repo id: `owner/repo` for GitHub packs, the resolved path
    for local ones. The bare repo name is not enough to fetch again (and an
    alias like "agent-skills" is not a repo at all), so `skills update` can
    only re-resolve what this records."""
    owner = str(fetched.get("owner") or "")
    if owner:
        return f"{owner}/{fetched.get('repo', '')}"
    return str(fetched.get("path") or fetched.get("repo") or "")


def install_pack(spec: str, root: str | Path, *, path: str = "", ref: str = "",
                 global_: bool = False, only: str = "", force: bool = False,
                 update: bool = False, refresh: bool = False, dry_run: bool = False) -> dict:
    """Fetch, verify and install a pack. Returns a printable report."""
    root = Path(root).resolve()
    entry = find_source(spec)
    if entry:
        # A curated alias (`skills add agent-skills`) is a NAME for the pack,
        # not a repo spec: resolve it before parse_spec, or "not-a-repo" is
        # the answer for exactly the command the docs recommend.
        spec = entry["repo"]
        if not path:
            path = entry["path"]
    fetched = fetch_pack(spec, state_file(root, "skill-cache"), refresh=refresh, ref=ref)
    subpath = path or fetched.get("subpath") or ""
    wanted = [w.strip().lower() for w in str(only or "").split(",") if w.strip()]
    # Filter while walking: `--only` is how a big pack is imported, and a cap
    # applied before the filter made every skill past MAX_SKILLS unreachable.
    found, truncated = discover(fetched["root"], subpath, wanted=set(wanted) or None)
    if not found:
        raise SkillPackError(
            f"no SKILL.md found in {fetched['repo']}"
            + (f" under {subpath}" if subpath else "")
            + (f" matching --only {', '.join(wanted)}"
               f" (available: {', '.join(_available_ids(fetched['root'], subpath))})"
               if wanted else " — pass --path <subdir> if the pack nests its skills")
        )
    target = _target_root(root, global_)
    src_id = _source_id(fetched)
    report = {
        "source": {"repo": src_id, "ref": fetched.get("ref", ""),
                   "commit": fetched.get("commit", ""), "path": subpath,
                   "license": (entry or {}).get("license", "")},
        "target": str(target),
        "dry_run": bool(dry_run),
        "truncated": truncated,
        "skills": [],
    }
    matched = 0
    seen: dict[str, str] = {}
    for md in found:
        sid = _skill_id(md.parent.name)
        # Two categories may each hold `<id>/SKILL.md`; both would install under
        # one id, the second silently replacing the first. First wins, and the
        # loser is reported instead of vanishing.
        if sid in seen:
            if not wanted or sid in wanted:
                report["skills"].append({
                    "id": sid, "action": "skipped",
                    "reason": f"duplicate id {sid!r}: already imported from {seen[sid]}"})
            continue
        info = read_skill(md)
        sid = info.get("id") or sid
        if wanted and sid not in wanted and str(info.get("name", "")).lower() not in wanted:
            continue
        matched += 1
        seen[sid] = str(md.parent.relative_to(Path(fetched["root"]).resolve()))
        if info.get("skip"):
            report["skills"].append({"id": sid, "action": "skipped", "reason": info["skip"]})
            continue
        dest = target / sid
        exists = dest.exists()
        if exists and not (force or update):
            report["skills"].append({"id": sid, "name": info["name"], "description": info["description"],
                                     "action": "exists", "reason": "use --update to refresh it"})
            continue
        changed = False
        created_dir = not dest.exists()
        try:
            if not dry_run:
                dest.mkdir(parents=True, exist_ok=True)
            for _path, rel, data in info["files"]:
                out = dest / rel
                if out.exists() and out.read_bytes() == data:
                    continue
                changed = True
                if not dry_run:
                    atomic_write(out, data)
            if dry_run:
                # "would update" for an identical skill is a lie about the plan.
                action = (("would update" if exists else "would install") if changed
                          else "unchanged")
            elif not exists:
                action = "installed"
            else:
                action = "updated" if changed else "unchanged"
            if not dry_run and (changed or not exists):
                provenance = {
                    "repo": src_id,
                    "ref": fetched.get("ref", ""),
                    "commit": fetched.get("commit", ""),
                    "path": str(md.parent.relative_to(Path(fetched["root"]).resolve())),
                    "license": (entry or {}).get("license", ""),
                    "installed_at": int(time.time()),
                    "files": [rel for _p, rel, _d in info["files"]],
                }
                atomic_write(dest / SOURCE_FILE,
                             json.dumps(provenance, indent=2) + "\n")
        except BaseException:
            if not dry_run and created_dir:
                shutil.rmtree(dest, ignore_errors=True)
            raise
        report["skills"].append({"id": sid, "name": info["name"], "description": info["description"],
                                 "action": action})
    if wanted and not matched:
        raise SkillPackError(f"--only matched nothing in this pack (available: {', '.join(_available_ids(fetched['root'], subpath))})")
    written = {s["id"] for s in report["skills"]
               if s["action"] in ("installed", "updated", "would install", "would update")}
    report["installed"] = len(written)
    # A project skill outranks the bundled seed of the same id in scan(), so the
    # model sees the pack's version. That is a legitimate choice, but not a
    # silent one: the pack ships ids the seeds already use.
    report["shadows"] = sorted(written & _seed_ids())
    return report


def agents_root(root: str | Path, global_: bool = False) -> Path:
    """Where opencode discovers agent markdown (host design): the project's
    `.opencode/agents`, or the user's `~/.config/opencode/agents`.

    The same rule as skills: an agent in a directory nothing watches is
    invisible, and packs ship theirs as plain `agents/*.md` with
    name/description frontmatter — which is exactly the shape opencode reads.
    """
    return (opencode_config_dir() if global_ else Path(root).resolve() / ".opencode") / "agents"


AGENT_MAX_BYTES = 100_000


def _read_agent(md: Path) -> dict:
    """One pack agent as {id, data} or {skip: reason}.

    Only the frontmatter is interpreted, the body is copied verbatim: an
    agent is a system prompt, and rewriting someone else's prompt during
    import is how a review stops matching what actually runs. A missing
    description is a refusal — opencode would never advertise the agent.
    """
    fm = _frontmatter(md)
    aid = _skill_id(fm.get("name") or md.stem)
    if not aid:
        return {"skip": f"{md.name} has no usable name"}
    description = " ".join(str(fm.get("description") or "").split())
    if not description:
        return {"skip": "no description in frontmatter (the host would not advertise it)"}
    if md.is_symlink():
        return {"skip": "symlink"}  # before reading: never follow one out of the pack
    try:
        data = md.read_bytes()
    except OSError as e:
        return {"skip": f"unreadable: {e}"}
    if len(data) > AGENT_MAX_BYTES:
        return {"skip": f"{len(data)} bytes (cap {AGENT_MAX_BYTES})"}
    if b"\x00" in data[:4096]:
        return {"skip": "binary"}
    if is_secretish(data.decode("utf-8", "replace")):
        return {"skip": "looks like it contains a credential"}
    return {"id": aid, "data": data}


def _read_agent_prov(sidecar: Path) -> dict[str, dict]:
    """id -> {repo, ref, commit, path}, upgrading the first flat shape.

    Shape 1 stored one repo for the whole directory plus `{id: path}`, so a
    second pack's import took over the first pack's agents. Reading it here (and
    rewriting it on the next sync) keeps an existing install upgradable.
    """
    try:
        data = json.loads(sidecar.read_text())
    except Exception:
        return {}
    rows = data.get("agents") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return {}
    base = {"repo": str(data.get("repo") or ""), "ref": str(data.get("ref") or ""),
            "commit": str(data.get("commit") or "")}
    out: dict[str, dict] = {}
    for aid, val in rows.items():
        if isinstance(val, dict):
            out[str(aid)] = {"repo": str(val.get("repo") or base["repo"]),
                             "ref": str(val.get("ref") or ""),
                             "commit": str(val.get("commit") or ""),
                             "path": str(val.get("path") or "")}
        elif isinstance(val, str) and val:
            out[str(aid)] = {**base, "path": val}
    return out


def _sidecar_is_flat(sidecar: Path) -> bool:
    """True for shape 1, which the next sync rewrites in the per-agent shape."""
    try:
        rows = json.loads(sidecar.read_text()).get("agents") or {}
    except Exception:
        return False
    return any(isinstance(v, str) for v in rows.values())


def install_agents(spec: str, root: str | Path, *, path: str = "agents", ref: str = "",
                   global_: bool = False, only: str = "", force: bool = False,
                   update: bool = False, refresh: bool = False, dry_run: bool = False) -> dict:
    """Import a pack's `agents/*.md` where opencode discovers agents.

    Companion to install_pack: same fetch (shared cache), same refusal rules,
    same provenance habit — one sidecar, `.harness-agents.json`, in the agents
    directory, so `skills update` can re-sync the agent prompts too. Ids are
    the frontmatter name, so an import never clobbers a `harness-*` agent
    (those are ours) unless the pack really defines that name.
    """
    root = Path(root).resolve()
    entry = find_source(spec)
    if entry:
        spec = entry["repo"]
    fetched = fetch_pack(spec, state_file(root, "skill-cache"), refresh=refresh, ref=ref)
    base = Path(str(fetched["root"])) / str(path or "agents")
    if not base.is_dir():
        raise SkillPackError(
            f"no agents directory in {fetched.get('repo') or spec}: expected {path or 'agents'}/")
    wanted = {w.strip().lower() for w in str(only or "").split(",") if w.strip()}
    target = agents_root(root, global_)
    sidecar = target / AGENTS_FILE
    existing = _read_agent_prov(sidecar)
    legacy = _sidecar_is_flat(sidecar)
    report = {
        "source": {"repo": _source_id(fetched), "ref": fetched.get("ref", ""),
                   "commit": fetched.get("commit", ""), "path": str(path or "agents")},
        "target": str(target), "dry_run": bool(dry_run), "agents": [],
    }
    matched = 0
    prov: dict[str, dict] = dict(existing)
    prov_dirty = False
    src_id = _source_id(fetched)
    for md in sorted(base.glob("*.md")):
        info = _read_agent(md)
        aid = info.get("id", _skill_id(md.stem))
        if wanted and aid not in wanted:
            continue
        matched += 1
        if info.get("skip"):
            report["agents"].append({"id": aid, "action": "skipped", "reason": info["skip"]})
            continue
        dest = target / f"{aid}.md"
        data = info["data"]
        exists = dest.exists()
        if exists and dest.read_bytes() != data and not (force or update):
            # Same rule as install_pack for skills: an already-written file is
            # left alone until the caller says --update (refresh it) or
            # --force (adopt this content and own it from here on). A local
            # edit is never silently overwritten.
            reason = ("differs from the pack; use --update to refresh it or --force to adopt it"
                      if aid in existing else
                      "differs from the pack; use --force to adopt it")
            report["agents"].append({"id": aid, "action": "exists", "reason": reason})
            continue
        changed = (not exists) or dest.read_bytes() != data
        if not dry_run and changed:
            target.mkdir(parents=True, exist_ok=True)
            atomic_write(dest, data)
        action = (("would install" if not exists else
                   ("would update" if changed else "unchanged")) if dry_run else
                  ("installed" if not exists else ("updated" if changed else "unchanged")))
        if changed or aid not in existing:
            # Per-agent provenance: one repo for the whole directory meant a
            # second pack's import claimed the first pack's agents, so
            # `skills update` then looked for them in the wrong repo.
            prov[aid] = {"repo": src_id, "ref": str(fetched.get("ref") or ""),
                         "commit": str(fetched.get("commit") or ""),
                         "path": str(md.relative_to(Path(str(fetched["root"])).resolve()))}
            prov_dirty = True
        report["agents"].append({"id": aid, "action": action})
    if wanted and not matched:
        raise SkillPackError(f"--only matched no agents in {fetched.get('repo') or spec}")
    if not dry_run and prov and (prov_dirty or legacy):
        target.mkdir(parents=True, exist_ok=True)
        atomic_write(sidecar, json.dumps({
            "installed_at": int(time.time()),
            "agents": prov,
        }, indent=2) + "\n")
    report["installed"] = sum(
        1 for a in report["agents"]
        if a["action"] in ("installed", "updated", "would install", "would update"))
    return report


def update_agents(root: str | Path, *, global_: bool = False, dry_run: bool = False,
                  refresh: bool = False, packs: dict | None = None) -> dict:
    """Re-sync imported agents from the pack each one came from."""
    root = Path(root).resolve()
    target = agents_root(root, global_)
    sidecar = target / AGENTS_FILE
    report: dict = {"target": str(target), "agents": [], "updated": 0, "unchanged": 0,
                    "skipped": 0, "failed": 0}
    if not sidecar.is_file():
        return report
    prov = _read_agent_prov(sidecar)
    legacy = _sidecar_is_flat(sidecar)
    if not prov:
        report["failed"] = 1
        report["agents"].append({"id": AGENTS_FILE, "action": "failed",
                                 "reason": "no usable agent provenance — re-import the pack"})
        return report

    def note(aid: str, action: str, reason: str = "") -> None:
        report["agents"].append({"id": aid, "action": action, "reason": reason, "kind": "agent"})
        bucket = {"failed": "failed", "skipped": "skipped", "updated": "updated",
                  "unchanged": "unchanged", "would update": "updated"}.get(action)
        if bucket:
            report[bucket] += 1

    cache = packs if packs is not None else {}
    changed = False
    for aid, meta in sorted(prov.items()):
        spec, ref, rel = meta.get("repo", ""), meta.get("ref", ""), meta.get("path", "")
        if not spec or not rel:
            note(aid, "failed", "no usable provenance — re-import the agent to track its source")
            continue
        key = (spec, ref)
        if key not in cache:
            cache[key] = _resolve_pack(spec, ref, root, refresh=refresh, pull=not refresh)
        pack = cache[key]
        if pack.get("error"):
            note(aid, "failed", str(pack["error"])[:120])
            continue
        root_base = Path(str(pack["root"])).resolve()
        upstream = _member(root_base, rel)
        if upstream is None:
            note(aid, "failed", f"unsafe provenance path: {rel}")
            continue
        dest = _member(target, f"{aid}.md")
        if dest is None:
            note(aid, "failed", f"unsafe agent id: {aid}")
            continue
        if not upstream.is_file():
            note(aid, "failed", f"{rel} is gone upstream")
            continue
        info = _read_agent(upstream)
        if info.get("skip"):
            note(aid, "failed", f"{rel}: {info['skip']}")
            continue
        blob = info["data"]
        if dest.exists() and dest.read_bytes() == blob:
            note(aid, "unchanged",
                 "cached copy — upstream fetch failed (offline?)" if pack.get("stale") else "")
            continue
        if not dry_run:
            atomic_write(dest, blob)
        prov[aid] = {**meta, "commit": str(pack.get("commit") or meta.get("commit") or "")}
        changed = True
        note(aid, "would update" if dry_run else "updated")
    if not dry_run and prov and (changed or legacy):
        atomic_write(sidecar, json.dumps({"installed_at": int(time.time()),
                                          "agents": prov}, indent=2) + "\n")
    return report


def cache_id(spec: str) -> str:
    """Cache directory name for a GitHub-style `owner/repo` spec, else ""."""
    spec = str(spec or "").strip()
    if not spec or spec.startswith("harness-"):
        return ""
    if Path(spec).expanduser().is_dir():
        return ""
    owner, sep, repo = spec.partition("/")
    if not sep or not owner or not repo or "/" in repo:
        return ""
    if not _NAME_RE.match(owner) or not _NAME_RE.match(repo):
        return ""
    return f"{owner}--{repo}"


def prune_cache(root: str | Path, *, global_: bool = False,
                dry_run: bool = False) -> dict:
    """Delete cached pack clones no installed skill or agent references."""
    root = Path(root).resolve()
    cache_root = state_file(root, "skill-cache")
    used: set[str] = set()
    for row in imported(root, global_):
        cid = cache_id(str(row.get("repo") or ""))
        if cid:
            used.add(cid)
    for sidecar in (root / ".opencode" / "agents" / AGENTS_FILE,
                    agents_root(root, True) / AGENTS_FILE):
        for meta in _read_agent_prov(sidecar).values():
            cid = cache_id(str(meta.get("repo") or ""))
            if cid:
                used.add(cid)
    report = {"cache_root": str(cache_root), "dry_run": bool(dry_run),
              "removed": [], "kept": [], "bytes": 0}
    if not cache_root.is_dir():
        return report
    for entry in sorted(cache_root.iterdir()):
        if entry.name in used:
            report["kept"].append(entry.name)
            continue
        if entry.is_dir() and not entry.is_symlink():
            size = 0
            try:
                size = sum(p.stat().st_size for p in entry.rglob("*") if p.is_file())
            except OSError:
                pass
        else:
            try:
                size = entry.stat().st_size
            except OSError:
                size = 0
        report["removed"].append(entry.name)
        report["bytes"] += size
        if not dry_run:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
    return report


def imported(root: str | Path, global_: bool = False) -> list[dict]:
    """Installed skills that carry provenance, as {id, dir, ...provenance}.

    Hand-written skills have no SOURCE_FILE and are therefore not managed:
    nothing here ever rewrites content that did not come from a pack.
    """
    target = _target_root(Path(root).resolve(), global_)
    out: list[dict] = []
    for src_file in sorted(target.glob(f"*/{SOURCE_FILE}")):
        try:
            prov = json.loads(src_file.read_text())
        except Exception:
            continue
        if isinstance(prov, dict):
            out.append({"id": src_file.parent.name, "dir": src_file.parent, **prov})
    return out


def update_installed(root: str | Path, *, global_: bool = False,
                     dry_run: bool = False, refresh: bool = False) -> dict:
    """Re-fetch the pack each imported skill came from and apply the diff.

    This is the "update" half of a pack: `skills add` places, `skills update`
    keeps the placement current. Each skill is matched back to its source via
    the provenance recorded at install time (repo, ref, path inside the pack),
    so 40 skills from one repo share one fetch. Only files the provenance
    lists are touched; a local edit to an imported skill is overwritten (that
    is what "update" means) and a file removed upstream is deleted here too,
    but never a file the pack did not claim. Drafted skills (repo
    "harness-memory") and untracked ones are reported, never guessed at.
    """
    skills_root = _target_root(Path(root).resolve(), global_)
    report: dict = {
        "target": str(skills_root),
        "dry_run": bool(dry_run),
        "skills": [],
        "updated": 0,
        "unchanged": 0,
        "skipped": 0,
        "failed": 0,
    }
    packs: dict[tuple[str, str], dict] = {}
    for row in imported(root, global_):
        sid = str(row.get("id", ""))
        spec = str(row.get("repo") or "")
        rel = str(row.get("path") or "")
        ref = str(row.get("ref") or "")

        def note(action: str, reason: str = "", **extra) -> None:
            report["skills"].append({"id": sid, "action": action, "reason": reason, **extra})
            bucket = {"failed": "failed", "skipped": "skipped",
                      "unchanged": "unchanged", "updated": "updated",
                      "would update": "updated"}.get(action)
            if bucket:
                report[bucket] += 1

        if spec.startswith("harness-"):
            note("skipped", f"drafted from this project's memory ({spec}), nothing upstream")
            continue
        if not spec or not rel:
            note("failed", "no usable provenance — re-import the skill to track its source")
            continue
        key = (spec, ref)
        if key not in packs:
            # `update` means "ask upstream", not "read whatever we cloned last
            # time": the cached clone is moved to the remote head first.
            packs[key] = _resolve_pack(spec, ref, root, refresh=refresh, pull=not refresh)
        pack = packs[key]
        if pack.get("error"):
            note("failed", str(pack["error"]))
            continue
        root_base = Path(str(pack["root"])).resolve()
        upstream = _member(root_base, rel)
        if upstream is None:
            note("failed", f"unsafe provenance path: {rel}")
            continue
        if not (upstream / "SKILL.md").is_file():
            note("failed", f"{rel}/SKILL.md is gone upstream — the pack moved or the skill was dropped")
            continue
        info = read_skill(upstream / "SKILL.md")
        if info.get("skip"):
            note("failed", str(info["skip"]))
            continue
        dest = Path(row["dir"])
        try:
            dest_resolved = dest.resolve()
            root_resolved = skills_root.resolve()
        except OSError:
            note("failed", "skill directory cannot be resolved")
            continue
        if dest_resolved == root_resolved or root_resolved not in dest_resolved.parents:
            note("failed", "skill directory escapes the skills root")
            continue
        dest = dest_resolved
        writes: list[tuple[str, bytes, Path]] = []
        bad = ""
        for _p, rel_path, data in info["files"]:
            out = _member(dest, rel_path)
            if out is None:
                bad = f"unsafe path in skill: {rel_path}"
                break
            writes.append((rel_path, data, out))
        if bad:
            note("failed", bad)
            continue
        new_files = [r for r, _d, _out in writes]
        changed = [r for r, d, out in writes
                   if not out.exists() or out.read_bytes() != d]
        removed_paths: dict[str, Path] = {}
        for raw in (str(f) for f in (row.get("files") or [])):
            if raw in new_files:
                continue
            out = _member(dest, raw)
            if out is None:
                continue
            if out.is_file() or out.is_symlink():
                removed_paths[raw] = out
        removed = list(removed_paths)
        prov_stale = {str(f) for f in (row.get("files") or [])} != set(new_files)
        if not changed and not removed and not prov_stale:
            note("unchanged",
                 "cached copy — upstream fetch failed (offline?)" if pack.get("stale") else "")
            continue
        if not dry_run:
            for _rel_path, data, out in writes:
                if out.exists() and out.read_bytes() == data:
                    continue
                atomic_write(out, data)
            for rel_path, out in removed_paths.items():
                out.unlink(missing_ok=True)
            prov = {k: v for k, v in row.items() if k not in ("id", "dir")}
            prov.update({"commit": pack.get("commit", ""),
                         "installed_at": int(time.time()), "files": new_files})
            atomic_write(dest / SOURCE_FILE, json.dumps(prov, indent=2) + "\n")
        note("would update" if dry_run else "updated",
             f"{len(changed)} file(s) changed" + (f", {len(removed)} removed" if removed else ""),
             files=changed, removed=removed)
    # Imported agents ride along: same command, same fetch cache, same rules.
    agents = update_agents(root, global_=global_, dry_run=dry_run, refresh=refresh, packs=packs)
    report["skills"].extend(agents["agents"])
    for key in ("updated", "unchanged", "skipped", "failed"):
        report[key] += agents[key]
    return report


# ---------------------------------------------------------------------------
# Draft a skill from this project's memory
# ---------------------------------------------------------------------------

_FACT_KIND_PREFIXES = (
    ("decision", "procedure"), ("decided", "procedure"), ("root cause", "procedure"),
    ("fix", "procedure"), ("fixed", "procedure"), ("lesson", "procedure"),
    ("blocker", "pitfall"), ("blocked", "pitfall"), ("blocking", "pitfall"), ("error", "pitfall"),
    ("verified", "verification"), ("tests passed", "verification"), ("passed", "verification"),
)
_LESSON_RE = re.compile(r"^- \[([^\]]+)\]\s+(.+)$")


def _fact_kind(text: str) -> str:
    low = normalize(text).lower()
    if re.match(r"^(progress|done) \[", low):
        return "progress"
    if re.match(r"^blocked \[", low):
        return "pitfall"
    for prefix, bucket in _FACT_KIND_PREFIXES:
        if low.startswith(prefix):
            return bucket
    return "note"


def _skill_name(name: str) -> str:
    out = _skill_id(name)
    if not out:
        raise SkillPackError("draft needs a skill name (lowercase letters, digits, dashes)")
    return out


def _lesson_lines(root: Path) -> list[str]:
    try:
        text = memory_file(root).read_text(errors="replace")
    except Exception:
        return []
    out: list[str] = []
    for line in text.splitlines():
        m = _LESSON_RE.match(line.strip())
        if m:
            out.append(m.group(2).strip())
    return out


def draft_skill(con, root: str | Path, name: str, query: str = "", limit: int = 12,
                dry_run: bool = False) -> dict:
    """Compose a SKILL.md from durable memory and stage it for approval.

    Nothing is installed here: a skill changes how every later turn behaves, so
    it goes through the same `pending` queue as lessons (`skills approve`).
    """
    from .memory import terms

    root = Path(root).resolve()
    sid = _skill_name(name)
    topic = normalize(query) or sid.replace("-", " ")
    words = terms(topic)
    want = {w.lower() for w in words}

    def relevant(text: str) -> bool:
        low = text.lower()
        return any(w in low for w in want) if want else True

    buckets: dict[str, list[str]] = {"procedure": [], "pitfall": [], "verification": []}
    seen: set[str] = set()
    lessons = [l for l in _lesson_lines(root) if relevant(l)]
    for line in lessons:
        key = line.lower()[:80]
        if key in seen:
            continue
        seen.add(key)
        buckets["procedure"].append(line)
    try:
        rows = con.execute("SELECT text, source FROM facts ORDER BY id DESC LIMIT 400").fetchall()
    except Exception:
        rows = []
    for text, _source in rows:
        line = normalize(str(text))
        kind = _fact_kind(line)
        if kind == "progress" or not relevant(line):
            continue
        # strip the writer/fact marker; the section already says what it is
        body = re.sub(r"^(decision|decided|root cause|fix|fixed|blocker|blocked|blocking|verified|lesson|note|error)\s*:\s*", "", line, flags=re.I)
        body = re.sub(r"\s+", " ", body).strip()
        key = body.lower()[:80]
        if len(body) < 20 or key in seen:
            continue
        seen.add(key)
        buckets[kind if kind in buckets else "procedure"].append(body)
        if sum(len(v) for v in buckets.values()) >= max(3, limit):
            break
    bodies = sum(len(v) for v in buckets.values())
    if bodies < 3:
        return {"staged": 0, "id": sid,
                "reason": f"not enough evidence for {sid!r}: {bodies} durable line(s) matched — keep working, or pass --query"}
    description = f"Use when {topic}. Built from this project's durable memory."
    title = sid.replace("-", " ").title()
    lines = [
        "---",
        f"name: {sid}",
        f"description: {description}",
        "license: MIT",
        "source: harness-memory",
        f"generated: {time.strftime('%Y-%m-%d')}",
        "---",
        f"# {title}",
        "## When to Use",
        description,
        "## Procedure",
    ]
    procedure = buckets["procedure"][:limit]
    lines += [f"{i}. {step}" for i, step in enumerate(procedure, 1)] or ["1. (no procedure captured yet)"]
    if buckets["pitfall"]:
        lines += ["## Pitfalls"] + [f"- {cut}" for cut in buckets["pitfall"][:limit]]
    if buckets["verification"]:
        lines += ["## Verification"] + [f"- {cut}" for cut in buckets["verification"][:limit]]
    else:
        lines += ["## Verification", "- Re-run the check that proved this procedure the first time."]
    text = "\n".join(lines) + "\n"
    if is_secretish(text):
        return {"staged": 0, "id": sid, "reason": "draft refused: it would contain a credential"}
    if dry_run:
        return {"staged": 0, "id": sid, "text": text, "lines": bodies}
    # Same evidence queue as lessons: a human approves what becomes a skill.
    cur = con.execute("INSERT INTO pending(kind,name,diff,gist,ts) VALUES(?,?,?,?,?)",
                      ("skill-create", sid, text[:8000], description[:200], int(time.time())))
    con.commit()
    return {"staged": int(cur.lastrowid or 0), "id": sid, "lines": bodies, "text": text}
