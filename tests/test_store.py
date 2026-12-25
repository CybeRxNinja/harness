"""The two hot memory queries must not full-scan.

The audit found both: `facts` searched with `text LIKE '%…%'` on the recall
path (a leading-wildcard LIKE cannot ride a btree, so the indexed answer is
the FTS5 index), and `pending` grouped by `kind,name` on the auto-refine path
with no index at all. EXPLAIN QUERY PLAN on this schema must say SEARCH /
USING INDEX for both — on the old schema both say SCAN, which is what makes
this the failing-first proof.
"""
import os
import sqlite3
import stat

import pytest

from harness.store import connect


def _plan(con, sql, args=()) -> str:
    return " | ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, args))


def test_connect_uses_wal_and_synchronous_normal(tmp_path):
    """WAL + NORMAL keeps rollback safety and avoids an fsync per commit."""
    con = connect(tmp_path)
    try:
        assert str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    finally:
        con.close()


def test_hot_memory_queries_use_indexes(tmp_path):
    con = connect(tmp_path)

    # the new objects are in the schema
    objects = {r[0] for r in con.execute("SELECT name FROM sqlite_master").fetchall()}
    assert "idx_pending_kind_name" in objects
    assert "facts_fts" in objects  # FTS5 over facts
    assert "facts_fts_ai" in objects and "facts_fts_ad" in objects

    # auto-refine: memory.auto_refine() groups pending by kind,name
    p = _plan(con, "SELECT name, COUNT(DISTINCT diff), COUNT(*) FROM pending "
                   "WHERE kind='lesson' GROUP BY name")
    assert "SCAN" not in p, p  # was: SCAN pending
    assert "SEARCH pending USING INDEX idx_pending_kind_name" in p, p

    # recall: facts reached through the FTS index (the LIKE stays, unindexable)
    p = _plan(con, "SELECT f.text FROM facts_fts "
                   "JOIN facts f ON f.id = facts_fts.rowid WHERE facts_fts MATCH ?",
              ("alpha",))
    assert "SCAN f " not in p, p  # facts via rowid, was: SCAN facts
    assert "SEARCH f USING INTEGER PRIMARY KEY" in p, p
    assert "VIRTUAL TABLE INDEX" in p, p  # the FTS index itself

    # an index is only honest while the triggers keep it in sync
    con.execute("INSERT INTO facts(text,source,ts) VALUES(?,?,?)",
                ("alpha recall probe", "turn", 1))
    con.commit()
    assert con.execute("SELECT text FROM facts_fts WHERE facts_fts MATCH 'alpha'").fetchall()
    con.execute("DELETE FROM facts WHERE text LIKE 'alpha recall%'")
    con.commit()
    assert not con.execute("SELECT text FROM facts_fts WHERE facts_fts MATCH 'alpha'").fetchall()

    # migration is additive: a database whose facts predate the triggers
    # (simulated: sync trigger dropped, then a row written) is backfilled on
    # reopen, exactly once — no duplicates, no re-scan.
    con.execute("DROP TRIGGER facts_fts_ai")
    con.execute("INSERT INTO facts(text,source,ts) VALUES(?,?,?)",
                ("delta legacy row", "turn", 2))
    con.commit()
    con.close()
    con = connect(tmp_path)
    assert con.execute("SELECT text FROM facts_fts WHERE facts_fts MATCH 'delta'").fetchall()
    assert (con.execute("SELECT COUNT(*) FROM facts_fts").fetchone()[0]
            == con.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
    con.close()


def test_migration_dedupes_facts_before_creating_unique_index(tmp_path):
    """An existing DB with case-variant duplicates must open: the migration
    keeps the oldest row (min id) per lower(text), then adds the unique index
    and leaves facts_fts in sync."""
    con = connect(tmp_path)
    con.execute("DROP INDEX idx_facts_norm")
    con.executemany(
        "INSERT INTO facts(text,source,ts) VALUES(?,?,?)",
        [("Duplicate Fact", "turn", 1), ("duplicate fact", "turn", 2),
         ("unique fact body", "turn", 3), ("DUPLICATE FACT", "turn", 4)])
    con.commit()
    con.close()
    con = connect(tmp_path)
    try:
        objects = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master").fetchall()}
        assert "idx_facts_norm" in objects
        assert con.execute(
            "SELECT id,text FROM facts ORDER BY id").fetchall() == [
                (1, "Duplicate Fact"), (3, "unique fact body")]
        assert con.execute("SELECT COUNT(*) FROM facts_fts").fetchone()[0] == 2
        assert len(con.execute(
            "SELECT text FROM facts_fts WHERE facts_fts MATCH 'duplicate'").fetchall()) == 1
        # the triggers still maintain the index after migration
        con.execute("DELETE FROM facts WHERE id=1")
        con.commit()
        assert not con.execute(
            "SELECT text FROM facts_fts WHERE facts_fts MATCH 'duplicate'").fetchall()
    finally:
        con.close()


def test_save_fact_duplicate_is_conflict_safe(tmp_path, monkeypatch):
    from harness import memory as M
    con = connect(tmp_path)
    try:
        assert M.save_fact(con, "Alpha durable fact", "turn") > 0
        assert M.save_fact(con, "alpha DURABLE fact", "turn") == 0
        # even if the pre-check is bypassed (the TOCTOU window), the unique
        # index makes the insert a no-op returning 0, not a second row
        monkeypatch.setattr(M, "_dupe", lambda *a, **k: False)
        assert M.save_fact(con, "alpha DURABLE fact", "turn") == 0
        assert con.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 1
        assert len(con.execute(
            "SELECT text FROM facts_fts WHERE facts_fts MATCH 'alpha'").fetchall()) == 1
    finally:
        con.close()


@pytest.mark.parametrize("round_no", range(5))
def test_concurrent_duplicate_saves_leave_one_row(tmp_path, round_no):
    """Concurrent first-time connects + save_fact calls: both connects must
    succeed (no WAL/SCHEMA lock race), then exactly one save wins and one is
    the duplicate (0), leaving one row."""
    import threading
    from harness import memory as M
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker():
        con = None
        try:
            con = connect(tmp_path / f"round-{round_no}")
            barrier.wait(timeout=30)
            results.append(M.save_fact(con, "same concurrent durable fact", "turn"))
        except BaseException as exc:  # surfaced on the main thread below
            errors.append(exc)
            try:
                barrier.abort()
            except Exception:
                pass
        finally:
            if con is not None:
                con.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    assert not any(t.is_alive() for t in threads)
    assert len(results) == 2, results
    assert sorted(results)[0] == 0 and sorted(results)[1] > 0, results
    con = connect(tmp_path / f"round-{round_no}")
    try:
        assert con.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 1
    finally:
        con.close()


def test_connect_readonly_missing_creates_nothing(tmp_path):
    from harness import store
    root = tmp_path / "fresh"
    root.mkdir()
    assert store.connect_readonly(root) is None
    assert not (root / ".opencode").exists(), "no state dir for a missing DB"


def test_connect_readonly_reads_existing_without_writing(tmp_path):
    from harness import store
    root = tmp_path / "proj"
    con = connect(root)
    con.execute("INSERT INTO facts(text,source,ts) VALUES('read only fact','turn',1)")
    con.commit()
    con.close()
    db = root / ".opencode" / "harness" / "sessions.db"
    before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns)
              for p in db.parent.iterdir()}
    ro = store.connect_readonly(root)
    assert ro is not None
    try:
        assert ro.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO facts(text,source,ts) VALUES('x','turn',2)")
    finally:
        ro.close()
    after = {p.name: (p.stat().st_size, p.stat().st_mtime_ns)
             for p in db.parent.iterdir()}
    assert after == before


def test_db_file_is_created_0600_regardless_of_umask(tmp_path):
    root = tmp_path / "p"
    old = os.umask(0)
    try:
        con = connect(root)
    finally:
        os.umask(old)
    db = root / ".opencode" / "harness" / "sessions.db"
    try:
        assert stat.S_IMODE(db.stat().st_mode) == 0o600
    finally:
        con.close()


def test_db_and_wal_sidecars_are_tightened_to_0600(tmp_path):
    root = tmp_path / "p"
    con = connect(root)
    db = root / ".opencode" / "harness" / "sessions.db"
    try:
        con.execute("INSERT INTO facts(text,source,ts) VALUES('perm probe','turn',1)")
        con.commit()
        sidecars = [db.with_name(db.name + "-wal"),
                    db.with_name(db.name + "-shm")]
        for p in [db, *sidecars]:
            if p.exists():
                os.chmod(p, 0o644)
        con2 = connect(root)
        try:
            assert stat.S_IMODE(db.stat().st_mode) == 0o600
            for p in sidecars:
                if p.exists():
                    assert stat.S_IMODE(p.stat().st_mode) == 0o600, p
        finally:
            con2.close()
    finally:
        con.close()
