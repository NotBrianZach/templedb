"""Shared test setup for agent tests.

Design: the agent suite owns its OWN database file, and `db_utils` is
re-pointed at it only for the duration of `tests/agent/` by the autouse
`_agent_db` fixture below.

It used to migrate into whatever DB the root tests/conftest.py had set
up, which made it the suite's primary source of cross-contamination: at
IMPORT time (i.e. during collection, before any test runs) it created a
5-column `projects` table — no nix_build_status, no git_branch — into
the shared bootstrap DB. tests/conftest.py's `bootstrap_schema` then ran
schema.sql, whose `CREATE TABLE IF NOT EXISTS projects` silently no-ops
against that partial table, so the column stayed missing and a later
view referencing projects.nix_build_status aborted the whole script.
That single interaction produced 32 "no such column: nix_build_status"
setup errors and 3 "projects has no column named git_branch" failures in
files that pass 100% on their own. Verified: test_safe_queries.py is
18/18 alone and 18 passed + 14 errors when run alongside tests/agent.

Re-pointing rather than env-at-import-time is what keeps that from
recurring: an import-time `os.environ['TEMPLEDB_PATH'] = ...` is global
and leaks to every module collected afterwards, whereas the fixture's
swap is scoped and restored.

The old flow deleted `agent.*` and `db_utils.*` from sys.modules to
force re-imports with the new env var — which worked from a plain
`python -c ...` but broke under pytest, because pytest caches loader
state per module and doesn't invalidate on sys.modules deletion. That
surgery is unnecessary: db_utils reads its module-level DB_PATH when it
opens a connection, not at import, so assigning DB_PATH and dropping the
cached handle is enough (the root conftest's restore_test_db_path() has
always relied on exactly that).

Callers still call `setup_test_db()` / `teardown_test_db()` — they
now just ensure the DB is initialised (first call migrates) and
unlink on shutdown (last call)."""
import atexit
import os
import shutil
import socket
import sys
import sqlite3
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))


def _init_test_db():
    """Create and migrate a DB owned solely by the agent suite.

    Deliberately does NOT read or write TEMPLEDB_PATH: this runs at
    import/collection time, so touching the env or the root session DB
    here is what leaked into unrelated modules. `_agent_db` does the
    pointing, per-test-run and reversibly.
    """
    fd, path = tempfile.mkstemp(suffix='.sqlite', prefix='templedb-agent-tests-')
    os.close(fd)

    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys=ON")

    # FK target for agent_sessions.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT,
            repo_url TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)

    # Agent migrations, in order. An explicit list rather than a glob,
    # so an unrelated migration cannot drag its own dependencies into
    # this DB -- but it does mean a new agent migration has to be added
    # here or the tables it creates simply will not exist, which reads
    # as "no such table" rather than as a missing migration.
    mig_dir = os.path.join(os.path.dirname(__file__), '..', '..', 'migrations')
    for fname in ('073_add_temple_agent.sql',
                  '076_agent_work_log.sql',
                  '080_agent_pending_asks.sql',
                  '084_agent_sections.sql',
                  '085_agent_user_edits.sql',
                  '094_tool_calls.sql',
                  '106_agent_notifications.sql',
                  '144_agent_tasks.sql',
                  '145_openrouter_provider.sql',
                  '146_agent_tasks_provider.sql',
                  '164_agent_run_ownership.sql'):
        p = os.path.join(mig_dir, fname)
        if os.path.exists(p):
            with open(p) as f:
                conn.executescript(f.read())
    conn.close()
    return path


_test_db_path = _init_test_db()


def _cleanup():
    global _test_db_path
    if _test_db_path and os.path.exists(_test_db_path):
        try:
            os.unlink(_test_db_path)
        except OSError:
            pass
        _test_db_path = None


atexit.register(_cleanup)


@pytest.fixture(scope='package', autouse=True)
def _agent_db():
    """Point TEMPLEDB_PATH and db_utils at the agent DB for these tests only.

    Both are set because the two are read by different consumers: env for
    anything that re-resolves the path (including subprocesses), and
    db_utils.DB_PATH for the in-process connection pool, which captured
    its value at import. close_connection() drops the cached thread-local
    handle so the next get_connection() actually opens the new file.

    The previous values are restored on the way out. Note the old
    _cleanup() instead did `os.environ.pop('TEMPLEDB_PATH')`, which the
    root conftest warns about explicitly: with the variable absent,
    config._get_db_path() falls through to the user's real database, so
    unsetting it points everything that follows at production.
    """
    prev_env = os.environ.get('TEMPLEDB_PATH')
    os.environ['TEMPLEDB_PATH'] = _test_db_path

    try:
        import db_utils
    except ImportError:
        db_utils = None
        prev_db_path = None
    else:
        prev_db_path = getattr(db_utils, 'DB_PATH', None)
        db_utils.close_connection()
        db_utils.DB_PATH = _test_db_path

    # Agent alerts are a side effect OUTSIDE the DB: AgentService
    # installs a callback that drops a file for every terminal event, so
    # without this any test that completes a run litters the developer's
    # real ~/.local/share/templedb/alerts -- and, once Emacs is watching
    # that directory, fires a desktop notification per test.
    alert_dir = tempfile.mkdtemp(prefix='templedb-agent-tests-alerts-')
    try:
        import config as _cfg
    except ImportError:
        _cfg = None
        prev_alert_dir = None
    else:
        prev_alert_dir = getattr(_cfg, 'AGENT_ALERT_DIR', None)
        _cfg.AGENT_ALERT_DIR = alert_dir

    try:
        yield _test_db_path
    finally:
        if _cfg is not None and prev_alert_dir is not None:
            _cfg.AGENT_ALERT_DIR = prev_alert_dir
        shutil.rmtree(alert_dir, ignore_errors=True)
        if db_utils is not None:
            db_utils.close_connection()
            if prev_db_path is not None:
                db_utils.DB_PATH = prev_db_path
        if prev_env is not None:
            os.environ['TEMPLEDB_PATH'] = prev_env
        else:
            os.environ.pop('TEMPLEDB_PATH', None)


def setup_test_db():
    """Reset shared test DB rowsets so each test class starts fresh.
    The FILE is shared across the session (pytest needs stable imports),
    but rowsets are wiped between test classes — mirrors what the old
    conftest achieved via `sys.modules` deletion, without the fragility.
    Order matters (children before parents due to FK constraints).

    We also close db_utils's thread-local connection if it exists, so
    the next `get_connection()` call opens a fresh handle that sees
    the newly-empty rowsets under WAL (avoids transaction-snapshot
    staleness where the cached connection was mid-txn when we wiped)."""
    conn = sqlite3.connect(_test_db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    for table in ("agent_user_edits",
                  "agent_session_sections",
                  "agent_pending_events",
                  "agent_pending_asks",
                  "agent_session_notes",
                  "agent_work_log",
                  "tool_calls",
                  "agent_events",
                  "agent_messages",
                  "agent_runs",
                  "agent_sessions",
                  "projects"):
        try:
            conn.execute(f"DELETE FROM {table}")
        except sqlite3.OperationalError:
            pass  # table doesn't exist in this build; harmless
    conn.commit()
    conn.close()
    # Invalidate the cached thread-local connection so tests see a
    # fresh snapshot of the just-cleared tables.
    try:
        import db_utils as _du  # already-imported by prior test class
        if hasattr(_du, "_thread_local") and hasattr(_du._thread_local, "connection"):
            try:
                _du._thread_local.connection.close()
            except Exception:
                pass
            del _du._thread_local.connection
    except ImportError:
        pass
    return _test_db_path


def teardown_test_db():
    """Kept for API compatibility. Actual cleanup happens at exit."""
    pass


def dead_pid():
    """A pid with no process behind it.

    Searched rather than hardcoded: any constant is either inside the
    live range on one machine or above `pid_max` on another, and both
    make the "owner is gone" tests lie about what they proved.
    """
    for candidate in range(4_000_000, 4_000_200):
        if not os.path.exists(f"/proc/{candidate}"):
            return candidate
    raise RuntimeError("no free pid found to stand in for a dead owner")


def orphan_run(run_id):
    """Rewrite RUN_ID's owner to a process that is definitively gone.

    Recovery asks whether a run's owner is alive (migration 164), so a
    test that means "the process died" has to say which process and make
    it dead. `store.create_run` stamps the live test process, which is
    correctly NOT recoverable — without this helper a recovery test
    would assert the old, buggy reading in which every running run looks
    orphaned.

    Writes through a direct connection rather than `store`, because
    there is deliberately no public API for disowning a run: nothing in
    production should ever hand a live run to a dead owner.
    """
    conn = sqlite3.connect(_test_db_path)
    try:
        conn.execute(
            "UPDATE agent_runs SET owner_host = ?, owner_pid = ?, "
            "owner_pid_start = ? WHERE id = ?",
            (socket.gethostname(), dead_pid(), "1", run_id),
        )
        conn.commit()
    finally:
        conn.close()
    try:
        import db_utils as _du
        _du.close_connection()
    except ImportError:
        pass
