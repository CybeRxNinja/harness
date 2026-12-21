"""The memory system has to work without being asked.

Two failures motivated this file. Recall matched the turn as one phrase
(`LIKE '%<first 40 chars>%'`), so it almost never returned anything; and
nothing wrote facts in the first place, so `MEMORY.md` was an empty file and
the facts table filled only when the model happened to call `memory save`.
"""
import time

import pytest


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_MOCK", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture()
def cfg(root):
    from harness.config import load_config
    return load_config(root)[0]


@pytest.fixture()
def con(root):
    from harness.store import connect
    c = connect(root)
    yield c
    c.close()


def _recent(con, limit=5):
    """Newest facts, oldest-last — the retired memory.recent() as raw SQL."""
    return [{"text": t, "source": s} for t, s in
            con.execute("SELECT text,source FROM facts ORDER BY id DESC LIMIT ?",
                        (limit,)).fetchall()]


# --- recall -----------------------------------------------------------------

def test_staging_queue_is_capped(con):
    """Un-promotable buckets are never consumed, so the queue must be bounded."""
    from harness import memory as M
    for i in range(M.PENDING_CAP + 5):
        M.stage_lesson(con, "outcome", f"evidence {i}", "gist")
    assert con.execute("SELECT COUNT(*) FROM pending").fetchone()[0] == M.PENDING_CAP
    newest = con.execute("SELECT name, gist FROM pending ORDER BY id DESC LIMIT 1").fetchone()
    assert newest[1] == "gist"


def test_pending_prune_drops_expired_and_trims_lessons(con):
    """The staging queue is bounded: old rows go, lessons trim, drafts stay."""
    from harness import memory as M
    old = int(time.time()) - 60 * 86400
    con.execute("INSERT INTO pending(kind,name,diff,gist,ts) VALUES('lesson','stale','x','g',?)", (old,))
    con.execute("INSERT INTO pending(kind,name,diff,gist,ts) VALUES('skill-create','draft','body','g',?)", (old,))
    for i in range(5):
        M.stage_lesson(con, "fresh", f"excerpt {i}", "gist")

    out = M.prune_pending(con, retention_days=30, cap=3)
    assert out["expired"] == 2, out
    assert out["trimmed"] == 2, out
    assert out["left"] == 3, out


def test_a_staged_skill_draft_survives_the_lesson_cap(con):
    """A draft waits for a human, not for more evidence: never auto-trimmed."""
    from harness import memory as M
    con.execute("INSERT INTO pending(kind,name,diff,gist,ts) VALUES('skill-create','draft','body','g',?)",
                (int(time.time()),))
    for i in range(M.PENDING_CAP + 2):
        M.stage_lesson(con, "fresh", f"excerpt {i}", "gist")
    assert con.execute("SELECT COUNT(*) FROM pending WHERE kind='skill-create'").fetchone()[0] == 1


def test_recall_matches_any_term_of_a_real_question(con):
    from harness import memory as M
    M.save_fact(con, "the mailbox gets a delivered flag so inbox() does not repeat", "turn")
    # a whole-sentence phrase match never hit this; term matching does
    hits = M.recall(con, "why does the mailbox repeat the same message?")
    assert hits and "delivered flag" in hits[0]["text"]


def test_recall_returns_nothing_for_a_query_with_no_searchable_term(con):
    from harness import memory as M
    M.save_fact(con, "an unrelated durable fact about the kernel", "turn")
    # answering with the newest fact regardless of the question reads as recall
    # but is only noise the caller would cite
    assert M.recall(con, "?") == []
    assert M.recall(con, "") == []


def test_recall_ranks_facts_matching_more_terms_first(con):
    from harness import memory as M
    M.save_fact(con, "rlm spawns workers through a pool", "turn")
    M.save_fact(con, "rlm workers report status and cost back through the mailbox", "turn")
    top = M.recall(con, "rlm workers mailbox status", 2)
    assert "mailbox" in top[0]["text"]


def test_recall_promotes_done_over_generic_turns(con):
    from harness import memory as M
    M.save_fact(con, "pytest tests/test_risk.py verifies the generic risk flow", "turn")
    M.save_fact(con, "pytest tests/test_risk.py verifies the verified risk flow", "done")
    hits = M.recall(con, "pytest tests/test_risk.py risk", 3)
    assert hits[0]["source"] == "done"


def test_recall_ranks_a_durable_turn_fact_above_progress_noise(con):
    from harness import memory as M
    # capture_turn() stores a turn's durable lines as `turn` facts, so a live
    # recall for the same words used to answer with the routine
    # "worker ... finished" progress note and bury the lesson.
    M.save_fact(con, "worker pool mailbox ranks the durable line", "turn")
    M.save_fact(con, "worker pool mailbox note", "progress")
    M.save_fact(con, "worker pool mailbox verified", "lesson")
    M.save_fact(con, "worker pool mailbox proved", "done")
    order = [h["source"] for h in M.recall(con, "worker pool mailbox", 8)]
    assert order.index("turn") < order.index("progress"), order
    assert order.index("done") < order.index("turn"), order
    assert order.index("lesson") < order.index("turn"), order


def test_recall_uses_session_history_too(con):
    import time as _t
    from harness import memory as M
    # the headless turn writer is retired; seed the FTS index directly to prove
    # recall still reads session history when it is there
    con.execute("INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
                ("s1", "assistant", "the checkpoint restore defect was a forward patch",
                 int(_t.time())))
    con.execute("INSERT INTO messages_fts(content,session) VALUES(?,?)",
                ("the checkpoint restore defect was a forward patch", "s1"))
    con.commit()
    hits = M.recall(con, "checkpoint restore defect")
    assert any("checkpoint" in h["text"] for h in hits), hits


def test_recall_survives_fts_syntax_in_the_query(con):
    from harness import memory as M
    M.save_fact(con, "quoting matters for the fts query", "turn")
    # unbalanced quotes used to be a raw MATCH syntax error (silently swallowed)
    assert isinstance(M.recall(con, '"unbalanced OR (weird'), list)


def test_recall_serves_a_stem_through_the_facts_fts_index(con):
    from harness import memory as M
    M.save_fact(con, "the build kept a single compile step", "turn")
    # porter stems both words to "compil", so only the index can answer this;
    # the substring scan found nothing, because "compiling" is not in the text
    hits = M.recall(con, "compiling", 3)
    assert hits == [{"text": "the build kept a single compile step",
                     "source": "turn", "score": 0}], hits
    # the 0 score IS that check: it counts the query term in the RAW text,
    # so a stemmed hit is never credited with a word the fact does not spell


def test_recall_falls_back_to_the_substring_scan_when_the_index_is_gone(con):
    from harness import memory as M
    M.save_fact(con, "rlm spawns workers through the pool", "turn")
    M.save_fact(con, "rlm workers report status through the mailbox", "turn")
    with_index = M.recall(con, "rlm workers mailbox", 5)
    assert [h["text"] for h in with_index] == [
        "rlm workers report status through the mailbox",
        "rlm spawns workers through the pool"]
    con.execute("DROP TABLE facts_fts")
    con.commit()
    # a database that predates the index must answer exactly as well as one
    # that has it: the LIKE scan is the floor, not a different path
    assert M.recall(con, "rlm workers mailbox", 5) == with_index


def test_recall_keeps_ranking_source_priority_then_overlap_then_newest(con):
    from harness import memory as M
    M.save_fact(con, "alpha beta gamma older", "turn")
    M.save_fact(con, "alpha beta gamma newer", "turn")
    M.save_fact(con, "alpha beta gamma proved", "done")
    M.save_fact(con, "alpha beta fewer", "turn")
    M.save_fact(con, "alpha single", "turn")
    texts = [h["text"] for h in M.recall(con, "alpha beta gamma", 8)]
    assert texts[0] == "alpha beta gamma proved", texts  # done outranks turn
    assert texts.index("alpha beta gamma newer") < texts.index("alpha beta gamma older")
    assert texts.index("alpha beta gamma older") < texts.index("alpha beta fewer")
    assert texts.index("alpha beta fewer") < texts.index("alpha single")


# --- capture ----------------------------------------------------------------

def test_save_fact_dedupes_and_refuses_secrets(con):
    from harness import memory as M
    assert M.save_fact(con, "the pool is the only concurrency limit", "turn") > 0
    assert M.save_fact(con, "the pool is the only concurrency limit", "turn") == 0
    assert M.save_fact(con, "  the   pool is the ONLY concurrency limit ", "turn") == 0
    for secret in ("api_key = sk-abcdefghijklmnop1234",
                   "password: hunter2hunter2",
                   "-----BEGIN RSA PRIVATE KEY-----"):
        assert M.save_fact(con, secret, "turn") == 0


def test_a_reference_to_a_secret_is_not_itself_a_secret():
    """Docs and security skills are full of `secret: process.env.X`; refusing
    those made the most relevant pack skill unimportable."""
    from harness import memory as M
    for safe in ("secret: process.env.SESSION_SECRET",
                 "const API_KEY = process.env.STRIPE_API_KEY;",
                 "password: os.getenv('DB_PASSWORD')",
                 "token: ${GITHUB_TOKEN}",
                 "password: <your-password>",
                 "api_key = changeme"):
        assert not M.is_secretish(safe), safe
    for leak in ("secret: hunter2hunter2",
                 "api_key = abcdefgh12345678",
                 "password: correcthorsebattery"):
        assert M.is_secretish(leak), leak


def test_facts_are_capped(con):
    from harness import memory as M
    for i in range(12):
        M.save_fact(con, f"durable fact number {i} about the system", "turn", max_facts=10)
    assert M.fact_count(con) == 10
    assert "number 0" not in " ".join(f["text"] for f in _recent(con, 20))


def test_important_lines_keeps_decisions_and_skips_noise():
    from harness import memory as M
    text = """I refactored the store today.
Decision: the mailbox gets a delivered flag so inbox() does not repeat.
```
Decision: this one is inside a code fence and is not real
```
| Decision: a table row |
Tests passed: 116 passed in 15s.
some perfectly ordinary sentence with no marker at all in it
Blocker: the release workflow still needs a tag.
"""
    lines = M.important_lines(text)
    assert lines[0].startswith("Decision: the mailbox")
    assert "Tests passed" in lines[1]
    assert all("code fence" not in l and "table row" not in l for l in lines)
    assert len(lines) == 3  # capped per turn
    assert M.important_lines(text, limit=3)[-1].startswith("Blocker:")


def test_important_lines_skips_narration_and_truncated_fragments():
    """A turn is mostly the model narrating its next move; that is not memory.

    `I'll check the log` says where the work WAS, and a line cut off with an
    ellipsis is a fragment — both used to be stored as durable facts, which is
    how the sidebar filled with `Posted both. Updating the…` rows.
    """
    from harness import memory as M
    text = "\n".join([
        "I'll check the log for the crash.",
        "Let me run the suite again.",
        "Now the diff is posted.",
        "Fixed: the count now reaches the view state…",
        "Decision: keep the facts index as a fast path",
        "Tests passed: 246 passed in 51s.",
        "Blocker: bun is not installed",
    ])
    assert M.important_lines(text, limit=6) == [
        "Decision: keep the facts index as a fast path",
        "Tests passed: 246 passed in 51s.",
        "Blocker: bun is not installed",
    ]


def test_headline_prefers_a_line_that_says_something():
    """The first line is usually deliberation; the note must still be useful."""
    from harness import memory as M
    text = "I'll load the ponytail skill.\nLet me check the log.\nTests passed: 246 passed in 51s.\nmore"
    assert M.headline(text) == "Tests passed: 246 passed in 51s."
    # only narration to choose from: keep the first line, never lose the note
    assert M.headline("I'll load the skill.\nLet me check.") == "I'll load the skill."
    # a truncated first line is a fragment, not the summary
    assert M.headline("Posted both. Updating the…\nReal line of summary here.") == "Real line of summary here."


def test_capture_turn_does_not_store_deliberation(con, root, cfg):
    """Durable line kept, narration dropped — the hand-off stays readable."""
    from harness import memory as M
    text = "I'll check the log.\nLet me rerun the suite.\nFixed: the count now reaches the view state."
    out = M.capture_turn(con, "s1", text, cfg=cfg, root=root)
    assert out["facts"]
    texts = [f["text"] for f in _recent(con, 10)]
    assert "Fixed: the count now reaches the view state." in texts
    assert not any(t.startswith("I'll") or t.startswith("Let me") for t in texts)
    # the progress note is the line that says something, not the opener
    assert any(t.startswith("progress [s1]: Fixed:") for t in texts), texts


def test_important_lines_ignores_short_and_overlong_lines():
    from harness import memory as M
    assert M.important_lines("Fixed: ok") == []            # too short to mean anything
    assert M.important_lines("Fixed: " + "x " * 400) == []


def test_headline_is_one_usable_line():
    from harness import memory as M
    assert M.headline("first line of the summary\nsecond") == "first line of the summary"
    assert M.headline("", error="opencode run timed out") == "error: opencode run timed out"
    assert M.headline("", "") == ""


def test_headline_clips_on_a_word_boundary():
    """A durable line is never cut mid-word.

    A live 204-byte MEMORY.md ended in ``... GitHub runners (Azure)`` because a
    200-char hard slice of the gist was written verbatim.
    """
    from harness import memory as M
    text = "Decision: " + " ".join(["marker"] * 60)
    out = M.headline(text, limit=60)
    assert out.endswith("\u2026")
    assert len(out) <= 61
    assert not out[:-1].endswith(" "), "no dangling space before the marker"
    assert "marke\u2026" not in out, "cut landed inside a word"


def test_staged_gist_is_clipped_on_a_word_boundary(con):
    from harness import memory as M
    pid = M.stage_lesson(con, "clip", "e1", " ".join(["evidence"] * 40))
    gist = con.execute("SELECT gist FROM pending WHERE id=?", (pid,)).fetchone()[0]
    assert gist.endswith("\u2026")
    assert not gist[:-1].endswith(" ")
    assert "evidenc\u2026" not in gist, "cut landed inside a word"


def test_capture_turn_remembers_facts_and_progress(con, root, cfg):
    from harness import memory as M
    text = "Decision: keep the generated permission map.\nTests passed: 116 passed."
    out = M.capture_turn(con, "s1", text, verified=True, cfg=cfg, root=root)
    assert out["facts"] and out["verified"] is True
    sources = {f["source"] for f in _recent(con, 5)}
    assert "done" in sources and "done" in {r[0] for r in con.execute("SELECT DISTINCT source FROM facts").fetchall()}


def test_capture_turn_notes_progress_without_evidence(con, root, cfg):
    from harness import memory as M
    M.capture_turn(con, "s1", "Decision: something changed.", verified=False, cfg=cfg, root=root)
    assert not any(f["source"] == "done" for f in _recent(con, 5))
    assert any(f["source"] == "progress" for f in _recent(con, 5))


def test_capture_turn_honors_memory_disabled(con, root, cfg):
    from harness import memory as M
    off = dict(cfg, memory={**cfg["memory"], "enabled": False})
    out = M.capture_turn(con, "s1", "Decision: should not be stored.", cfg=off, root=root)
    assert out["skipped"] == "memory disabled" and M.fact_count(con) == 0


def test_capture_turn_skips_progress_for_a_mock_echo_with_facts(con, root, cfg):
    """A mock-model echo alongside real facts gets no progress note.

    `[mock:..] echo: ..` is the harness talking to itself for tests; the
    captured facts already say where the work got to, and the echo headline
    would only add another `progress [s_x]: [mock:..` sidebar row.
    """
    from harness import memory as M
    text = ("[mock:test-model] echo: Decision: keep the delivered flag "
            "so inbox() does not repeat.")
    out = M.capture_turn(con, "s1", text, verified=False, cfg=cfg, root=root)
    assert out["facts"], "the durable line inside the echo is still remembered"
    assert out["progress"] == 0
    sources = {f["source"] for f in _recent(con, 10)}
    assert "turn" in sources
    assert not ({"progress", "done"} & sources), "no echo headline as a progress note"


def test_capture_turn_keeps_a_breadcrumb_for_a_pure_mock_echo(con, root, cfg):
    """A mock echo with nothing durable stays the turn's only trace."""
    from harness import memory as M
    out = M.capture_turn(con, "s1", "[mock:test-model] echo: hello", cfg=cfg, root=root)
    assert out["facts"] == []
    assert out["progress"] > 0, "the loop-wiring breadcrumb must still be recorded"
    assert any(f["source"] == "progress" for f in _recent(con, 5))


def test_capture_turn_still_notes_progress_for_an_ordinary_turn(con, root, cfg):
    """A non-mock turn records progress exactly as before."""
    from harness import memory as M
    out = M.capture_turn(con, "s1",
                         "Decision: keep the delivered flag so inbox() does not repeat.",
                         verified=False, cfg=cfg, root=root)
    assert out["facts"] and out["progress"] > 0
    assert any(f["source"] == "progress" for f in _recent(con, 5))


def test_prune_drops_notes_but_keeps_progress_and_lessons(con):
    from harness import memory as M
    old = int(time.time()) - 90 * 86400
    con.execute("INSERT INTO facts(text,source,ts) VALUES(?,?,?)", ("an old note", "chat", old))
    con.execute("INSERT INTO facts(text,source,ts) VALUES(?,?,?)", ("an old turn", "turn", old))
    con.execute("INSERT INTO facts(text,source,ts) VALUES(?,?,?)", ("an old done", "done", old))
    con.execute("INSERT INTO facts(text,source,ts) VALUES(?,?,?)", ("an old lesson", "lesson", old))
    assert M.prune(con, 30) == 1
    left = {f["text"] for f in _recent(con, 10)}
    assert "an old note" not in left and {"an old turn", "an old done", "an old lesson"} <= left


# --- lessons: evidence-gated promotion --------------------------------------

def test_one_excerpt_stays_staged_and_two_promote(con, root):
    from harness import memory as M
    path = M.memory_file(root)
    M.stage_lesson(con, "mailbox-dedupe", "excerpt one about the delivered flag", "delivered flag")
    assert M.auto_refine(con, path) == []
    assert not path.exists() or "mailbox-dedupe" not in path.read_text()
    M.stage_lesson(con, "mailbox-dedupe", "excerpt two about the same defect", "second excerpt")
    assert M.auto_refine(con, path) == ["mailbox-dedupe"]
    body = path.read_text()
    # the entry is the newest gist alone — excerpts stay in the DB, not the file
    assert "- [mailbox-dedupe] second excerpt" in body
    assert "excerpt one about the delivered flag" not in body
    # promoted rows are consumed; the lone one is still awaiting review
    assert M.list_pending(con) == []


def test_identical_excerpts_do_not_count_as_two_pieces_of_evidence(con, root):
    from harness import memory as M
    M.stage_lesson(con, "dupe-evidence", "the very same excerpt", "g")
    M.stage_lesson(con, "dupe-evidence", "the very same excerpt", "g")
    assert M.auto_refine(con, M.memory_file(root)) == []


def test_evidence_only_counts_a_lesson_once(con, root):
    from harness import memory as M
    M.stage_lesson(con, "a-lesson", "e1", "g")
    M.stage_lesson(con, "a-lesson", "e2", "g")
    promoted = M.auto_refine(con, M.memory_file(root))
    assert promoted == ["a-lesson"]
    # a second pass must not duplicate the entry
    assert M.auto_refine(con, M.memory_file(root)) == []
    assert M.memory_file(root).read_text().count("[a-lesson]") == 1


def test_promoted_lesson_is_the_gist_alone_not_the_evidence(con, root):
    """MEMORY.md holds lessons, not logs.

    `auto_refine()` used to write `gist :: excerpt | excerpt`, cutting each
    excerpt at 200 chars mid-word. Every durable line came out unreadable, so a
    promoted lesson is now one gist line and nothing else.
    """
    from harness import memory as M
    path = M.memory_file(root)
    gist = "Worker timeout lagged behind the queue: raise the ceiling, not the retries."
    M.stage_lesson(con, "worker-timeout", "alpha " + "a" * 240 + " ALPHATAIL", "a stale gist")
    M.stage_lesson(con, "worker-timeout", "beta " + "b" * 240 + " BETATAIL", gist)
    assert M.auto_refine(con, path) == ["worker-timeout"]
    line = next(l for l in path.read_text().splitlines() if l.startswith("- [worker-timeout]"))
    assert gist in line and "a stale gist" not in line
    assert " :: " not in line and " | " not in line
    # no evidence spliced in, and no mid-word tail from a cut excerpt
    assert "alpha" not in line and "ALPHATAIL" not in line
    assert "BETATAIL" not in line
    assert line == f"- [worker-timeout] {gist}"


def test_memory_file_lives_in_the_harness_state_dir_not_the_repo_root(root):
    """Per-project state is never published: the exact path is pinned.

    A `MEMORY.md` at the project root would be a committed per-project file, so
    the durable lessons live in `.opencode/harness/` beside sessions.db.
    """
    from harness import memory as M
    assert M.memory_file(root) == root / ".opencode" / "harness" / "MEMORY.md"
    assert M.memory_file(root).parent != root


def test_manual_approval_writes_the_same_file_and_caps_it(con, root):
    from harness import memory as M
    path = M.memory_file(root)
    for i in range(6):
        pid = M.stage_lesson(con, f"lesson-{i}", f"evidence {i}", f"gist {i}")
        assert M.approve(con, pid, path, cap_lines=4) is True
    body = path.read_text()
    assert body.startswith("# MEMORY.md")
    assert len([l for l in body.splitlines() if l.startswith("- ")]) == 4
    assert "lesson-5" in body and "lesson-0" not in body


def test_approve_refuses_a_secret_and_returns_false_for_a_missing_id(con, root):
    from harness import memory as M
    pid = M.stage_lesson(con, "leaky", "token = ghp_abcdefghijklmnopqrstuvwxyz", "leak")
    M.approve(con, pid, M.memory_file(root))
    body = M.memory_file(root).read_text() if M.memory_file(root).exists() else ""
    assert "ghp_" not in body and "leaky" not in body
    assert M.approve(con, 999999, M.memory_file(root)) is False


# --- wiring -----------------------------------------------------------------

def test_cli_memory_show_and_refine_use_the_project_memory_file(root, monkeypatch):
    from harness.cli import main
    from harness.store import connect
    con = connect(root)
    con.execute("INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
                ("default", "assistant", "Root cause: " + "x" * 120, int(time.time())))
    con.commit()
    con.close()
    assert main(["--root", str(root), "memory", "refine", "--name", "cli-lesson", "--session", "default"]) == 0
    assert main(["--root", str(root), "memory", "show"]) == 0
    import harness.memory as M
    # one excerpt stays staged, so nothing is written to the state dir yet
    assert not M.memory_file(root).exists()
    con = connect(root)
    assert M.evidence(con, "cli-lesson")
    con.close()


def test_memory_md_round_trip_preserves_notes_and_header(root):
    from harness import memory as M
    path = M.memory_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# MEMORY.md — my notes\n"
                    "- [a] first lesson\n"
                    "## Notes\n"
                    "hand written text that must survive\n"
                    "- [b] second lesson\n"
                    "trailing prose after entries\n")
    assert M.add_lesson(path, "c", "third lesson body", cap_lines=100) is True
    body = path.read_text()
    for kept in ("# MEMORY.md — my notes", "- [a] first lesson", "## Notes",
                 "hand written text that must survive", "- [b] second lesson",
                 "trailing prose after entries", "- [c] third lesson body"):
        assert kept in body, kept
    order = [body.index(s) for s in ("- [a]", "## Notes", "- [b]",
                                     "trailing prose", "- [c]")]
    assert order == sorted(order), "non-entry lines keep their original positions"
    # a refused duplicate does not rewrite the file
    assert M.add_lesson(path, "c", "third lesson body", cap_lines=100) is False
    assert path.read_text() == body
    # the cap trims only the oldest entry lines; notes are never dropped
    assert M.add_lesson(path, "d", "fourth lesson body", cap_lines=2) is True
    capped = path.read_text()
    assert "## Notes" in capped and "hand written text" in capped
    assert "trailing prose after entries" in capped
    assert "- [c] third lesson body" in capped and "- [d] fourth lesson body" in capped
    assert "- [a] first lesson" not in capped and "- [b] second lesson" not in capped


def test_memory_writes_use_unique_temp_files_in_same_dir(root, monkeypatch):
    from harness import memory as M
    path = M.memory_file(root)
    seen = []
    real = M.tempfile.mkstemp

    def spy(*a, **k):
        fd, name = real(*a, **k)
        seen.append((k.get("dir"), name))
        return fd, name

    monkeypatch.setattr(M.tempfile, "mkstemp", spy)
    assert M.add_lesson(path, "one", "first lesson body") is True
    assert M.add_lesson(path, "two", "second lesson body") is True
    assert len(seen) == 2 and len({n for _, n in seen}) == 2, seen
    assert all(str(d) == str(path.parent) for d, _ in seen), seen
    assert sorted(p.name for p in path.parent.iterdir()) == ["MEMORY.md"]
    assert "- [one] first lesson body" in path.read_text()
    assert "- [two] second lesson body" in path.read_text()


def test_concurrent_memory_writes_do_not_share_a_temp_or_tear(tmp_path):
    import threading
    from harness import memory as M
    path = tmp_path / "MEMORY.md"
    texts = ["# MEMORY.md\n- [a] " + ("x" * 2000) + "\n",
             "# MEMORY.md\n- [b] " + ("y" * 2000) + "\n"]
    barrier = threading.Barrier(2)
    errs = []

    def writer(text):
        try:
            barrier.wait(timeout=10)
            M._atomic_write(path, text)
        except Exception as e:  # pragma: no cover - shown on failure
            errs.append(e)

    threads = [threading.Thread(target=writer, args=(t,)) for t in texts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errs, errs
    assert path.read_text() in texts, "one writer's complete text wins atomically"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["MEMORY.md"]


def test_runtime_memory_settings_clamp_zero_and_negative(con, root):
    from harness import memory as M
    M.save_fact(con, "a durable fact that must not be wiped by a bad knob", "chat")
    assert M.prune(con, 0) == 0
    assert M.prune(con, -7) == 0
    assert M.fact_count(con) == 1
    M.stage_lesson(con, "keep-me", "evidence excerpt", "gist")
    out = M.prune_pending(con, retention_days=0, cap=-3)
    assert out["expired"] == 0 and out["left"] == 1, out
    cfg = {"memory": {"enabled": True, "cap_lines": 0, "max_facts": 0,
                      "retention_days": -5}}
    out = M.capture_turn(con, "s1", "Decision: keep the clamped runtime value",
                         cfg=cfg, root=root)
    assert out["facts"]
    assert M.fact_count(con) >= 2, "zero/negative knobs must not trim to nothing"
    bad = {"memory": {"enabled": True, "cap_lines": "abc", "max_facts": "zzz",
                      "retention_days": "nope"}}
    out = M.capture_turn(con, "s1", "Decision: bad values fall back to defaults",
                         cfg=bad, root=root)
    assert out["facts"]


def test_approve_returns_false_and_keeps_pending_when_lesson_refused(con, root):
    from harness import memory as M
    path = M.memory_file(root)
    secret = "token = ghp_" + "A1b2C3d4E5f6G7h8I9j0"
    pid = M.stage_lesson(con, "leaky-lesson", secret, "gist")
    assert M.approve(con, pid, path) is False
    assert pid in {p["id"] for p in M.list_pending(con)}, "refused row stays staged"
    assert not path.exists() or "leaky-lesson" not in path.read_text()


def test_like_fallback_escapes_wildcards(con):
    from harness import memory as M
    M.save_fact(con, "worker_timeout_s default is 600 seconds", "turn")
    M.save_fact(con, "workerXtimeoutXs default is 600 seconds", "turn")
    M.save_fact(con, "the discount is 50% for this plan", "turn")
    M.save_fact(con, "the discount is 500 for this plan", "turn")
    M.save_fact(con, "path C:\\tmp\\x marker", "turn")
    con.execute("DROP TABLE facts_fts")
    con.commit()
    hits = M.recall(con, "worker_timeout_s", 5)
    assert [h["text"] for h in hits] == ["worker_timeout_s default is 600 seconds"]
    hits = M.recall(con, "50%", 5)
    assert [h["text"] for h in hits] == ["the discount is 50% for this plan"]
    hits = M.recall(con, "C:\\tmp", 5)
    assert [h["text"] for h in hits] == ["path C:\\tmp\\x marker"]
