"""SQLite stores: facts, todos, workers (live contract), plus legacy tables.

The live sidebar reads the todos/workers tables and the plugin reads facts
straight from disk, so those tables are the contract. Session/message
writers and the history reader were retired with the headless turn loop; the
tables stay in SCHEMA so existing databases keep opening. `search` stays: kept
memory.recall() reads the FTS index through it (degrading to empty when the
retired writer never populated it). `facts_fts` is the live FTS index: the
recall path searches `facts` with `text LIKE '%term%'`, and a leading-wildcard
LIKE cannot ride a btree — so facts are tokenized into an FTS5 table kept in
sync by triggers (no UPDATE ever hits facts, so insert+delete is the whole
contract).
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import quote

# Database initialization (PRAGMA journal_mode=WAL + SCHEMA + _migrate) is not
# safe to run concurrently on one fresh file: SQLite returns SQLITE_BUSY to the
# losing connection right away for journal-mode changes instead of waiting on
# the busy timeout. Serialize inside this process and retry transient busy
# errors (e.g. another process initializing the same DB) up to the same window
# as sqlite3's own timeout.
_INIT_LOCK = threading.Lock()
_INIT_DEADLINE_S = 30.0


def db_path(project_root: Path) -> Path:
    from .paths import migrate_legacy, state_dir
    migrate_legacy(project_root)
    p = state_dir(project_root) / "sessions.db"
    return p


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, title TEXT, mode TEXT, created INTEGER, updated INTEGER);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, role TEXT, content TEXT, ts INTEGER);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(content, session UNINDEXED, tokenize='porter');
CREATE TABLE IF NOT EXISTS todos(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, text TEXT, status TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS works(id TEXT PRIMARY KEY, plan TEXT, status TEXT, data TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS workers(id TEXT PRIMARY KEY, session TEXT, name TEXT, category TEXT, model TEXT, status TEXT, cost REAL, updated INTEGER, child TEXT);
CREATE TABLE IF NOT EXISTS mailbox(id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT, receiver TEXT, receiver_role TEXT, content TEXT, ts INTEGER, delivered INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, source TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS pending(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, name TEXT, diff TEXT, gist TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS skill_uses(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, name TEXT, ts INTEGER);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text, tokenize='porter');
CREATE TRIGGER IF NOT EXISTS facts_fts_ai AFTER INSERT ON facts BEGIN INSERT INTO facts_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER IF NOT EXISTS facts_fts_ad AFTER DELETE ON facts BEGIN DELETE FROM facts_fts WHERE rowid = old.id; END;
CREATE INDEX IF NOT EXISTS idx_pending_kind_name ON pending(kind, name);
CREATE INDEX IF NOT EXISTS idx_skill_uses_session ON skill_uses(session, ts);
"""


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _private_db_files(path: Path) -> None:
    """Tighten the database and any WAL/SHM sidecars to owner-only."""
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            _chmod_private(p)


def _is_busy_error(exc: BaseException) -> bool:
    """True for a transient SQLITE_BUSY/LOCKED OperationalError."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _initialize(con: sqlite3.Connection) -> None:
    """Run WAL + SCHEMA + migrations, retrying only transient busy/locked.

    Persistent errors (corrupt DB, missing table, ...) are re-raised as-is;
    only SQLITE_BUSY/LOCKED is retried, and only within `_INIT_DEADLINE_S`.
    """
    delay = 0.01
    deadline = time.monotonic() + _INIT_DEADLINE_S
    while True:
        try:
            con.execute("PRAGMA journal_mode=WAL")
            # WAL + NORMAL keeps rollback safety and drops the per-commit fsync
            # that made 500 staged lessons take ~17s on a slow disk. The last
            # transaction can be lost on OS crash/power loss, never corrupted.
            con.execute("PRAGMA synchronous=NORMAL")
            con.executescript(SCHEMA)
            _migrate(con)
            return
        except sqlite3.Error as exc:
            if not _is_busy_error(exc) or time.monotonic() >= deadline:
                raise
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            time.sleep(delay)
            delay = min(delay * 2, 0.25)


def connect(project_root: Path) -> sqlite3.Connection:
    path = db_path(project_root)
    # SQLite creates the file with the process umask (0644 under a 022 umask).
    # Pre-create it 0600 and chmod explicitly so the database is never briefly
    # group/world-readable and the result does not depend on the umask.
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
    except OSError:
        pass
    _chmod_private(path)
    with _INIT_LOCK:
        con = sqlite3.connect(path, timeout=30)
        try:
            _initialize(con)
        except BaseException:
            con.close()
            raise
    _private_db_files(path)
    return con


def _is_wal_db(path: Path) -> bool:
    """True when the SQLite header says journal_mode=WAL (format version 2)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(20)
    except OSError:
        return False
    return len(head) >= 20 and head[18] == 2 and head[19] == 2


def connect_readonly(project_root: Path) -> sqlite3.Connection | None:
    """Open an existing project DB read-only, or None when there is none.

    Read-only reporting (`memory show`, `skills list`, ...) must not create
    `.opencode/harness/`, the database, or run SCHEMA/migrations. The URI's
    `mode=ro` also makes an accidental write fail instead of mutating state.
    A cleanly closed WAL database has no `-wal` sidecar, and a plain `mode=ro`
    open would recreate `-shm`/`-wal` files in the state dir; `immutable=1`
    only in that case keeps the read side-effect free. When a live `-wal`
    exists it is read normally (its sidecars are already there).
    """
    from .paths import state_file
    path = state_file(project_root, "sessions.db")
    if not path.is_file():
        return None
    uri = f"file:{quote(str(path))}?mode=ro"
    if _is_wal_db(path) and not Path(str(path) + "-wal").exists():
        uri += "&immutable=1"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=30)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return con
    except sqlite3.Error:
        return None


def ensure_column(con: sqlite3.Connection, table: str, column: str, decl: str) -> bool:
    """Add a column to a pre-existing table. True when it had to be added.

    `CREATE TABLE IF NOT EXISTS` never touches an existing table, so a new
    column in SCHEMA is invisible to every database created before it.
    """
    try:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return False
    if not cols or column in cols:
        return False
    try:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        return True
    except sqlite3.Error as exc:
        if _is_busy_error(exc):
            raise
        return False
    except Exception:
        return False


def _migrate(con: sqlite3.Connection) -> None:
    """Forward-compatible additions to tables that already exist on disk."""
    ensure_column(con, "mailbox", "delivered", "INTEGER DEFAULT 0")
    # Background subagent session a worker row is watching (v2.3).
    ensure_column(con, "workers", "child", "TEXT")
    # Facts are unique by normalized (case-insensitive) text. A pre-existing
    # database can hold duplicates from the old check-then-insert race, and the
    # unique expression index cannot be created until they are gone: keep the
    # oldest row (MIN(id)) per lower(text) first.
    try:
        # Only take a write lock when duplicates exist. Running this DELETE on
        # every open turned a read into a write transaction for every caller.
        dup = con.execute(
            "SELECT 1 FROM facts GROUP BY lower(text) HAVING COUNT(*) > 1 LIMIT 1").fetchone()
        if dup:
            con.execute(
                "DELETE FROM facts WHERE id NOT IN "
                "(SELECT MIN(id) FROM facts GROUP BY lower(text))")
            con.commit()
    except sqlite3.Error as exc:
        if _is_busy_error(exc):
            raise
    # A duplicate removed from a DB that predates the delete trigger can leave
    # its facts_fts row behind; drop index rows with no surviving fact.
    try:
        if (con.execute("SELECT COUNT(*) FROM facts_fts").fetchone()[0]
                > con.execute("SELECT COUNT(*) FROM facts").fetchone()[0]):
            con.execute(
                "DELETE FROM facts_fts WHERE rowid NOT IN (SELECT id FROM facts)")
            con.commit()
    except sqlite3.Error as exc:
        if _is_busy_error(exc):
            raise
    try:
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_norm ON facts(lower(text))")
        con.commit()
    except sqlite3.Error as exc:
        if _is_busy_error(exc):
            raise
    # Backfill facts_fts for databases written before the triggers above:
    # their facts rows were never seen by facts_fts_ai. The count guard keeps
    # a synced database from taking a write lock just to open, NOT EXISTS
    # keeps the backfill itself idempotent, and the triggers keep the index
    # current from here on.
    try:
        if (con.execute("SELECT COUNT(*) FROM facts_fts").fetchone()[0]
                < con.execute("SELECT COUNT(*) FROM facts").fetchone()[0]):
            con.execute(
                "INSERT INTO facts_fts(rowid, text) SELECT id, text FROM facts f "
                "WHERE NOT EXISTS (SELECT 1 FROM facts_fts WHERE rowid = f.id)")
            con.commit()
    except sqlite3.Error as exc:
        if _is_busy_error(exc):
            raise


def search(con: sqlite3.Connection, q: str, limit: int = 8) -> list[dict]:
    try:
        rows = con.execute("SELECT session,content FROM messages_fts WHERE messages_fts MATCH ? LIMIT ?",
                           (q, limit)).fetchall()
        return [{"session": s, "snippet": c[:400]} for s, c in rows]
    except Exception:
        return []
