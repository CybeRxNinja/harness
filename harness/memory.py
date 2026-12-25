"""Memory: durable facts, keyword+FTS recall, progress notes, auto-promoted lessons.

Four defects this module used to have, all fixed here:

1. **Recall almost never matched.** The query was matched as one phrase
   (`text LIKE '%<first 40 chars of the turn>%'`), so a question recalled
   nothing. Recall now tokenizes into terms and ORs them, exactly like the
   plugin's `memory_recall` reads the same table from disk.
2. **Nothing was ever remembered.** Facts only appeared if the model called
   `memory save`. `capture_turn()` now extracts the durable lines from a turn
   (decisions, root causes, migrations, blockers) and stores them, deduped and
   capped, so the next session starts with them.
3. **Lessons were written where nothing read them.** `harness memory refine`
   and `harness skills approve` disagreed with each other about the file, and
   the repo root is a published location no per-project state belongs in.
   `memory_file()` is now the single answer, and it points at
   `<project>/.opencode/harness/MEMORY.md` beside the other harness state.
4. **The `memory` config block did nothing.** `enabled`, `cap_lines` and
   `retention_days` were read by nothing; they are all honored now (cap by the
   writer, retention by `prune()`).

The lessons file ranks above `AGENTS.md` in the project's precedence chain, so
promotions are evidence-gated: a lesson is only auto-written when at least
`min_evidence` distinct excerpts back it (`/refine`'s rule). Everything else
stays staged.
"""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

from .paths import state_file

MEMORY_NAME = "MEMORY.md"

MAX_FACT_LEN = 1000
MAX_EVIDENCE_LEN = 8000
# Rows the staging queue may hold before the oldest are dropped. Un-promotable
# buckets ("outcome", "verified", ...) are never consumed, so without a cap the
# table grows with every session forever.
PENDING_CAP = 500
MEMORY_HEADER = "# MEMORY.md — durable facts (cap {cap} lines, evidence-backed lessons only)"

# A marker at the start of a line says "this was meant to be kept".
IMPORTANT_MARKERS = (
    "decision:", "decided", "root cause", "fixed:", "fix:", "fixed ", "added:",
    "verified:", "verified ", "lesson:", "migration", "breaking", "blocked",
    "blocker:", "next step", "todo:", "note:", "important:", "gotcha",
    "remember:", "constraint:", "requirement:", "must ", "never ", "always ",
)
# A line that narrates the model's next move instead of stating knowledge:
# "I'll check the log…", "Let me run the suite", "Now the panel…". Turn output
# is mostly this, and storing it as a durable fact is what filled the panel
# with `Posted both. Updating the…` fragments no later turn can use.
NARRATION_RE = re.compile(
    r"^(i\b|i['\u2019]|we\b|we['\u2019]|my\b|me\b|let me\b|let['\u2019]s\b|now\b|next\b|"
    r"first\b|second\b|then\b|okay\b|ok\b|hmm\b|wait\b|so\b|also\b|but\b|"
    r"actually\b|here['\u2019]s\b|looking\b|checking\b|reading\b|running\b)",
    re.I)
# A line cut off by the writer is a fragment, not a statement.
FRAGMENT_TAIL = ("\u2026", "...")
# A line carrying a failure/verification result is worth keeping too.
OUTCOME_RE = re.compile(
    r"\b(passed|failing|failed|regression|tests? (pass|fail)|reproduced|timeout"
    r"|permission denied|not found|traceback|done\b|fixed\b|verified\b|success\b)", re.I)

_GENERIC_SECRET = re.compile(
    r"\b(api[_-]?key|password|passwd|secret|token)\b\s*[:=]\s*(?P<val>\S{8,})", re.I)
# `secret: process.env.SESSION_SECRET` is code that READS a credential, not a
# credential. Treating it as one made the security skill of a pack unimportable
# ("looks like it contains a credential") and would refuse a safe memory line.
_PLACEHOLDER_VALUE = re.compile(
    r"^(?:process\.env|os\.(?:environ|getenv)|env(?:iron)?\[|\$\{?[A-Za-z_]|<[^<>]{1,}>"
    r"|your[_-]|xxx+|\*{3,}|\.{3,}|redacted|changeme|placeholder|example"
    r"|\[\[hb:[a-f0-9]{8}-\d+\]\])",
    re.I,
)

# Never remember anything that looks like a credential.
SECRET_RES = (
    re.compile(r"\b(sk|xoxb|ghp|gho|aiza|AKIA)[-_A-Za-z0-9]{12,}"),
    _GENERIC_SECRET,
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"),  # JWT
)


def _positive_int(value, default: int) -> int:
    """Clamp a config integer to >= 1; unusable or non-positive values fall
    back to `default` so a zero/negative knob cannot wipe remembered state."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = 0
    return max(1, n if n > 0 else int(default))


def normalize(text: str) -> str:
    """One-line form used for storage and duplicate detection.

    Only a real list marker is stripped (`- item`, `1. item`). An earlier
    version stripped every leading `-`/`.`/digit, which quietly ate the opening
    dashes of a PEM header before the secret check could see them.
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    t = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", t)
    return t


def is_secretish(text: str) -> bool:
    """True when `text` contains a literal credential.

    The generic `name = value` rule skips values that point at the environment
    or are obvious placeholders, so a doc whose example is
    `secret: process.env.SESSION_SECRET` documents safe practice instead of
    being refused as a leak. Everything with a credential-shaped literal is
    still caught.
    """
    t = text or ""
    if any(r.search(t) for r in SECRET_RES if r is not _GENERIC_SECRET):
        return True
    return any(not _PLACEHOLDER_VALUE.match(m.group("val"))
               for m in _GENERIC_SECRET.finditer(t))


def memory_file(root: str | Path) -> Path:
    """Where lessons live: <project>/.opencode/harness/MEMORY.md.

    Project state, not a published doc: it sits beside sessions.db so nothing
    per-project is committed, and so every other harness artifact is in one
    place. `AGENTS.md`'s precedence chain still ranks the lessons above
    `AGENTS.md` — the file moved, the rule did not.
    """
    return state_file(root, MEMORY_NAME)


def terms(query: str) -> list[str]:
    """Words worth matching: >2 chars, no duplicates, at most 5."""
    ws = [w.strip("\"'(),.:;!?") for w in str(query or "").split()]
    return [w for w in dict.fromkeys(w for w in ws if len(w) > 2)][:5]


def _fts_query(ws: list[str]) -> str:
    """Quote each term so FTS5 syntax in user text cannot break the query."""
    return " OR ".join('"' + w.replace('"', "") + '"' for w in ws if w)


def fact_count(con) -> int:
    try:
        return int(con.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
    except Exception:
        return 0


def _dupe(con, norm: str) -> bool:
    try:
        return con.execute("SELECT 1 FROM facts WHERE lower(text)=lower(?) LIMIT 1",
                           (norm,)).fetchone() is not None
    except Exception:
        return False


def _clip(text: str, limit: int) -> str:
    """Cut to `limit` on a word boundary, marking the cut.

    A hard slice leaves a fragment the next session cannot read. A live
    204-byte MEMORY.md ended in ``... GitHub runners (Azure)`` because a 200-
    char slice of the gist was written verbatim; the paragraph was lost and
    the line looked like a corrupted file.
    """
    t = str(text or "")
    if len(t) <= limit:
        return t
    cut = t[:limit]
    sp = cut.rfind(" ")
    if sp >= max(1, int(limit * 0.6)):
        cut = cut[:sp]
    return cut.rstrip(" ,;:-—") + "\u2026"


def save_fact(con, text: str, source: str = "chat", max_facts: int = 2000) -> int:
    """Store one durable fact. Returns its id, or 0 when it was a duplicate.

    Dedupe is on the normalized text; secrets are refused outright (a memory
    that leaks a key is worse than a forgetful one). The unique expression
    index on `lower(text)` (store._migrate) is the real guard: a writer that
    loses the check-then-insert race gets 0 instead of a second row.
    """
    norm = _clip(normalize(text), MAX_FACT_LEN)
    # both forms: normalization must never be able to hide a credential
    if len(norm) < 8 or is_secretish(norm) or is_secretish(text) or _dupe(con, norm):
        return 0
    max_facts = _positive_int(max_facts, 2000)
    try:
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        cur = con.execute("INSERT OR IGNORE INTO facts(text,source,ts) VALUES(?,?,?)",
                          (norm, source, int(time.time())))
        if int(cur.rowcount or 0) <= 0:
            con.commit()
            return 0
        _enforce_fact_cap(con, max_facts)
        con.commit()
    except sqlite3.IntegrityError:
        try:
            con.rollback()
        except Exception:
            pass
        return 0
    return int(cur.lastrowid or 0)


def _enforce_fact_cap(con, max_facts: int) -> None:
    """Keep the newest `max_facts` rows; older ones are dropped."""
    if max_facts <= 0:
        return
    try:
        n = fact_count(con)
        if n > max_facts:
            con.execute(
                "DELETE FROM facts WHERE id NOT IN "
                "(SELECT id FROM facts ORDER BY id DESC LIMIT ?)", (max_facts,))
    except Exception:
        pass


def important_lines(text: str, limit: int = 3) -> list[str]:
    """Pull the durable lines out of a turn's output.

    Deliberately conservative: a line must carry an explicit marker or an
    outcome verb, be long enough to mean something, and not sit inside a code
    fence or a diff/table row. Three lines per turn, in document order.
    """
    out: list[str] = []
    fenced = False
    for raw in str(text or "").splitlines():
        stripped = raw.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fenced = not fenced
            continue
        if fenced:
            continue
        line = normalize(raw)
        if len(line) < 20 or len(line) > 400:
            continue
        if line.startswith(("|", "+", ">", "$", "/", "#!")):
            continue
        if re.match(r"^(\.\.\.|\d+\s*[|:])", line):
            continue
        # Narration and truncation are turn chatter: "I'll load the skill" is
        # where the work WAS, not something the next session can rely on.
        if NARRATION_RE.match(line) or line.endswith(FRAGMENT_TAIL):
            continue
        low = line.lower()
        if not (any(low.startswith(m) or f" {m}" in low for m in IMPORTANT_MARKERS)
                or OUTCOME_RE.search(line)):
            continue
        if line not in out:
            out.append(line)
    return out[:limit]


def headline(text: str, error: str = "", limit: int = 160) -> str:
    """One-line summary of a turn, for the progress note.

    The FIRST line is usually the model announcing its next move ("I'll load
    the ponytail skill."), which reads as nothing in the sidebar a minute later.
    Skip those and any truncated fragment, and take the first line that still
    says something; with only narration to choose from, keep the first line so
    the note is never lost.
    """
    first = ""
    for raw in str(text or "").splitlines():
        line = normalize(raw)
        if len(line) < 8:
            continue
        if line.startswith(("```", "~~~", "#", "|", "+", ">")):
            continue
        if not first:
            first = line
        if NARRATION_RE.match(line) or line.endswith(FRAGMENT_TAIL):
            continue
        return _clip(line, limit)
    if first:
        return _clip(first, limit)
    if error:
        return f"error: {_clip(normalize(error), limit)}"
    return ""


def _is_junk_turn(headline_text: str, has_facts: bool = False) -> bool:
    """True when a turn deserves no progress note.

    Empty output never did (`progress()` refuses it; this just skips the
    call). A mock-model echo (`[mock:…] echo: …`) is the harness talking
    to itself for tests — but it stays the turn's only trace when the
    turn captured nothing durable, so only an echo *alongside* real facts
    is junk: the facts already say where the work got to, and the echo
    headline would just add another `progress [s_x]: [mock:…` sidebar row.
    """
    h = normalize(headline_text)
    return not h or (h.startswith("[mock:") and has_facts)


def remember(con, text: str, source: str = "agent", limit: int = 3,
             max_facts: int = 2000) -> list[int]:
    """Auto-capture the durable lines of `text`. Returns the new fact ids."""
    ids: list[int] = []
    for line in important_lines(text, limit):
        fid = save_fact(con, line, source, max_facts=max_facts)
        if fid:
            ids.append(fid)
    return ids


def progress(con, session: str, text: str, status: str = "note") -> int:
    """Record where the work got to. `status` is note|done|blocked."""
    line = normalize(text)
    if not line:
        return 0
    tag = {"done": "done", "blocked": "blocked"}.get(status, "progress")
    return save_fact(con, _clip(f"{tag} [{session[:24]}]: {line}", MAX_FACT_LEN), tag)


def _like_escape(term: str) -> str:
    """Escape LIKE wildcards so a term is matched literally (plugin parity)."""
    return str(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fact_hits(con, ws: list[str], cap: int) -> list[tuple]:
    """Fact rows (text, source, id) worth scoring for `ws`, newest first.

    `facts_fts` is queried first: the index is maintained by the insert/delete
    triggers, so it is always current. It is only a fast path though — when the
    database predates the table (or FTS5 refuses the query, or the index comes
    back empty), the `text LIKE` scan below is the floor and must not lose a
    row the caller would have gotten without it.
    """
    fq = _fts_query(ws)
    if fq:
        try:
            rows = con.execute(
                "SELECT f.text, f.source, f.id FROM facts f "
                "JOIN facts_fts ON facts_fts.rowid = f.id "
                "WHERE facts_fts MATCH ? ORDER BY f.id DESC LIMIT ?",
                (fq, cap)).fetchall()
            if rows:
                return rows
        except Exception:
            pass
    try:
        where = " OR ".join("text LIKE ? ESCAPE '\\'" for _ in ws)
        return con.execute(
            f"SELECT text,source,id FROM facts WHERE {where} ORDER BY id DESC LIMIT ?",
            (*[f"%{_like_escape(w)}%" for w in ws], cap)).fetchall()
    except Exception:
        return []


def recall(con, query: str, limit: int = 3) -> list[dict]:
    """Facts + session snippets relevant to `query`.

    Returns nothing when the query has no searchable term: answering an
    unrelated question with the newest handful of facts reads as recall but is
    only noise the caller would cite. Facts matching more of the query's terms
    come first, then newest.

    Facts come from the `facts_fts` index — recall runs on every compaction,
    and a `LIKE '%term%'` scan gets no help from a btree. The index is a fast
    path, not a required one: when it is missing or answers nothing, the same
    substring scan that used to be the only path still finds the rows.
    """
    ws = terms(query)
    if not ws:
        whole = normalize(query)
        if len(whole) <= 2:
            return []
        ws = [whole[:40]]
    hits: list[dict] = []
    scored = []
    for text, source, fid in _fact_hits(con, ws, max(limit * 4, 8)):
        # the score counts the query's terms in the RAW text, never in the
        # stemmed index: FTS5's porter tokenizer would hand "running" credit
        # for "run" that the stored fact does not spell out
        low = text.lower()
        score = sum(1 for w in ws if w.lower() in low)
        scored.append((_source_priority(source), -score, -fid, text, source))
    scored.sort()
    hits += [{"text": t, "source": s, "score": -neg_score} for _, neg_score, _, t, s in scored]
    try:
        from .store import search
        fq = _fts_query(ws)
        if fq:
            for h in search(con, fq, limit):
                hits.append({"text": h["snippet"], "source": f"session:{h['session']}"})
    except Exception:
        pass
    seen: set[str] = set()
    out: list[dict] = []
    for h in hits:
        key = normalize(h["text"])[:120].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(h)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Lessons: staged -> evidence-gated promotion
# ---------------------------------------------------------------------------

def stage_lesson(con, name: str, diff: str, gist: str) -> int:
    """Stage one evidence excerpt for a lesson (one row = one excerpt)."""
    # The gist is the durable line that gets promoted; clipping it mid-word is
    # what wrote the unreadable MEMORY.md these sessions tripped over.
    cur = con.execute("INSERT INTO pending(kind,name,diff,gist,ts) VALUES(?,?,?,?,?)",
                      ("lesson", name[:80], diff[:MAX_EVIDENCE_LEN], _clip(gist, 200), int(time.time())))
    try:
        n = con.execute("SELECT COUNT(*) FROM pending WHERE kind='lesson'").fetchone()[0]
        if n > PENDING_CAP:
            con.execute("DELETE FROM pending WHERE kind='lesson' AND id NOT IN "
                        "(SELECT id FROM pending WHERE kind='lesson' ORDER BY id DESC LIMIT ?)",
                        (PENDING_CAP,))
    except Exception:
        pass
    con.commit()
    return int(cur.lastrowid or 0)


def prune_pending(con, retention_days: int = 30, cap: int = PENDING_CAP) -> dict:
    """Drop staged rows nothing will promote: expired, then lessons over `cap`.

    Two kinds of dead weight accumulate. An excerpt older than the retention
    window is not going to gain the second piece of evidence that promotion
    needs, and un-promotable buckets ("outcome", "verified") are never consumed
    at all — that is what let this table reach 731 rows. Skill drafts are the
    exception: they wait for a human, not for more evidence, so the cap trims
    lessons only and an approval is never silently thrown away.
    """
    cutoff = int(time.time()) - _positive_int(retention_days, 30) * 86400
    try:
        expired = con.execute("DELETE FROM pending WHERE ts < ?", (cutoff,)).rowcount
    except Exception:
        expired = 0
    trimmed = 0
    cap = _positive_int(cap, PENDING_CAP)
    if cap > 0:
        try:
            trimmed = con.execute(
                "DELETE FROM pending WHERE kind='lesson' AND id NOT IN "
                "(SELECT id FROM pending WHERE kind='lesson' ORDER BY id DESC LIMIT ?)",
                (cap,)).rowcount
        except Exception:
            trimmed = 0
    con.commit()
    left = con.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
    return {"expired": int(expired or 0), "trimmed": int(trimmed or 0), "left": int(left)}


def list_pending(con) -> list[dict]:
    return [{"id": r[0], "kind": r[1], "name": r[2], "gist": r[3]}
            for r in con.execute("SELECT id,kind,name,gist FROM pending ORDER BY id").fetchall()]


def evidence(con, name: str) -> list[str]:
    """The distinct excerpts staged for a lesson (the `/refine` evidence set)."""
    rows = con.execute("SELECT diff FROM pending WHERE kind='lesson' AND name=? ORDER BY id",
                       (name[:80],)).fetchall()
    return list(dict.fromkeys(normalize(d)[:600] for (d,) in rows if normalize(d)))


def _atomic_write(path: Path, text: str) -> None:
    """Write through a unique temp file in the same dir, then os.replace.

    A fixed `<name>.tmp` let two writers (CLI approve + auto_refine) clobber
    each other's bytes; a unique temp means each writer's file is its own and
    the rename is atomic. mkstemp also creates the temp owner-only.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                    dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_entries(path: Path) -> tuple[list[str], list[str]]:
    """(lines, entries) — every file line verbatim plus its `- [...]` entries.

    Non-entry lines (the header, `## Notes`, hand-written prose) are data, not
    padding: the old reader dropped everything after the first entry, so one
    add_lesson permanently lost a notes block. Order is kept so a rewrite puts
    each line back where it was.
    """
    try:
        lines = path.read_text().splitlines()
    except Exception:
        return [], []
    return lines, [ln for ln in lines if ln.startswith("- ")]


def _write_entries(path: Path, lines: list[str], entries: list[str],
                   cap_lines: int) -> None:
    """Rewrite the file keeping every non-entry line; trim only old entries."""
    cap = _positive_int(cap_lines, 200)
    kept = entries[-cap:] if len(entries) > cap else list(entries)
    raw_entries = [ln for ln in lines if ln.startswith("- ")]
    drop = len(entries) - len(kept)  # oldest entries over the cap
    drop_raw = min(drop, len(raw_entries))
    kept_raw = raw_entries[drop_raw:]
    new_entries = kept[len(kept_raw):]
    out: list[str] = []
    if not any(ln.strip() and not ln.startswith("- ") for ln in lines):
        out.append(MEMORY_HEADER.format(cap=cap))
    seen = 0
    for ln in lines:
        if ln.startswith("- "):
            seen += 1
            if seen <= drop_raw:
                continue
        out.append(ln)
    out.extend(new_entries)
    _atomic_write(path, "\n".join(out) + "\n" if out else "")


def add_lesson(memory_path: str | Path, name: str, text: str, cap_lines: int = 200) -> bool:
    """Append one lesson entry, enforcing the line cap. False for secrets/dupes."""
    p = Path(memory_path)
    body = normalize(text)
    if not body or is_secretish(body):
        return False
    entry = f"- [{name[:60]}] {_clip(body, 500)}"
    lines, entries = _read_entries(p)
    if entry in entries:
        return False
    entries.append(entry)
    _write_entries(p, lines, entries, cap_lines)
    return True


def approve(con, pid: int, memory_file_path, cap_lines: int = 200) -> bool:
    """Manually approve one staged item (the CLI path).

    Returns False when the item is missing or `add_lesson` refused it (a
    secret-shaped lesson); a refused row stays staged so the owner can see why
    instead of the CLI reporting an approval that wrote nothing.
    """
    row = con.execute("SELECT kind,name,diff FROM pending WHERE id=?", (pid,)).fetchone()
    if not row:
        return False
    kind, name, diff = row
    if kind == "lesson" and not add_lesson(memory_file_path, name, diff, cap_lines):
        return False
    con.execute("DELETE FROM pending WHERE id=?", (pid,))
    con.commit()
    return True


def auto_refine(con, memory_path, min_evidence: int = 2, cap_lines: int = 200) -> list[str]:
    """Promote lessons that `min_evidence` distinct excerpts already support.

    This is `/refine` with the approval step automated *by the evidence rule*
    instead of by a human: a lesson with two independent excerpts is written to
    MEMORY.md, everything else stays staged for review. Returns promoted names.
    """
    rows = con.execute(
        "SELECT name, COUNT(DISTINCT diff), COUNT(*) FROM pending "
        "WHERE kind='lesson' GROUP BY name").fetchall()
    promoted: list[str] = []
    for name, distinct, _total in rows:
        ev = evidence(con, name)
        if len(ev) < max(2, int(min_evidence)) or len(set(ev)) < max(2, int(min_evidence)):
            continue
        gist = con.execute(
            "SELECT gist FROM pending WHERE kind='lesson' AND name=? ORDER BY id DESC LIMIT 1",
            (name,)).fetchone()
        # The entry is the lesson, not the log: one gist line, no spliced-in
        # excerpts (they stay in the DB for evidence()/list_pending()). An
        # earlier version pasted two excerpts after a " :: " and cut them
        # mid-word, which made every durable line unreadable.
        text = headline(gist[0] if gist else name, limit=200) or name
        if add_lesson(memory_path, name, text, cap_lines):
            promoted.append(name)
        con.execute("DELETE FROM pending WHERE kind='lesson' AND name=?", (name,))
        con.commit()
    return promoted


def prune(con, retention_days: int = 30) -> int:
    """Drop facts older than `retention_days`, keeping decisions and progress.

    Notes decay; why-decisions and where-the-work-got-to do not. A zero or
    negative window is clamped to the default: `retention_days=-1` used to put
    the cutoff in the future and delete every decayable fact at once.
    """
    keep = ("lesson", "decision", "done", "blocked", "progress", "turn", "agent")
    cutoff = int(time.time()) - _positive_int(retention_days, 30) * 86400
    try:
        cur = con.execute(
            "DELETE FROM facts WHERE ts < ? AND source NOT IN ("
            + ",".join("?" * len(keep)) + ")", (cutoff, *keep))
        con.commit()
        return int(cur.rowcount or 0)
    except Exception:
        return 0


def capture_turn(con, session: str, text: str, verified: bool = False,
                 error: str = "", cfg: dict | None = None,
                 root: str | Path | None = None) -> dict:
    """Remember what a turn should carry forward. Called once per turn.

    Facts come from the output's own durable lines; progress is recorded either
    as `done` (when the turn proved itself: tests/lint actually ran clean) or as
    a plain progress note. Honors `memory.enabled` / `cap_lines` / `max_facts`,
    and auto-promotes any lesson that now has enough evidence.
    """
    cfg = cfg or {}
    mend = (cfg.get("memory", {}) or {})
    if not mend.get("enabled", True):
        return {"facts": [], "progress": 0, "verified": verified, "promoted": [],
                "skipped": "memory disabled"}
    cap = _positive_int(mend.get("cap_lines", 200), 200)
    max_facts = _positive_int(mend.get("max_facts", 2000), 2000)
    ids = remember(con, text, source="done" if verified else "turn",
                   max_facts=max_facts)
    if error:
        fid = save_fact(con, f"error: {normalize(error)[:300]}", "error", max_facts=max_facts)
        if fid:
            ids.append(fid)
    headline_text = headline(text, error)
    # A mock echo alongside real facts still goes through remember() above
    # — a durable line is a durable line — but gets no progress note; with
    # nothing captured the note stays the turn's only trace.
    pid = (0 if _is_junk_turn(headline_text, bool(ids))
           else progress(con, session, headline_text, status="done" if verified else "note"))
    promoted: list[str] = []
    if root is not None:
        promoted = auto_refine(con, memory_file(root), min_evidence=2, cap_lines=cap)
    prune(con, _positive_int(mend.get("retention_days", 30), 30))
    return {"facts": ids, "progress": pid, "verified": verified, "promoted": promoted}


def _source_priority(source: str) -> int:
    """Ordered evidence value for recall ranking."""
    return {
        "done": 0,
        "decision": 1,
        "lesson": 2,
        "blocked": 3,
        "error": 4,
        # a turn's durable lines ARE the facts; progress is a where-did-work-
        # get-to note, so it never outranks them
        "turn": 5,
        "progress": 6,
        "agent": 7,
    }.get(str(source or ""), 99)
