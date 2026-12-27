#!/usr/bin/env python3
"""
TempleDB Database Utilities
Provides connection pooling and query optimization
"""

import os
import sqlite3
import threading
import logging
from contextlib import contextmanager
from typing import Optional, List, Dict, Any

logger = logging.getLogger(__name__)

# Get database path, handling sudo properly
def _get_db_path():
    """Get database path, using real user's home when run with sudo"""
    if 'TEMPLEDB_PATH' in os.environ:
        return os.environ['TEMPLEDB_PATH']

    # When run with sudo, use SUDO_USER's home
    sudo_user = os.environ.get('SUDO_USER')
    if sudo_user:
        return f'/home/{sudo_user}/.local/share/templedb/templedb.sqlite'
    else:
        return os.path.expanduser("~/.local/share/templedb/templedb.sqlite")

DB_PATH = _get_db_path()

# Set by apply_standard_pragmas() when the cr-sqlite extension fails to
# load: None means loaded (or never attempted), a string is the reason.
# `templedb doctor` / `summary` read this to report extension health
# instead of waiting for a trigger to fail mid-write.
CRSQLITE_LOAD_ERROR: Optional[str] = None
_CRSQLITE_WARNED = False

_CRSQLITE_SYMBOLS = ("crsql_internal_sync_bit", "crsql_")


def explain_crsqlite_error(exc: BaseException) -> Optional[str]:
    """Translate a cr-sqlite trigger failure into an actionable message.

    SQLite reports a missing extension as `no such function:
    crsql_internal_sync_bit` from inside a trigger, naming an internal
    symbol rather than the actual problem. Callers that touch sync_*
    tables should run their OperationalError through this and surface the
    result. Returns None if the error is unrelated to cr-sqlite.
    """
    msg = str(exc)
    if not any(sym in msg for sym in _CRSQLITE_SYMBOLS):
        return None
    detail = CRSQLITE_LOAD_ERROR or "extension was not loaded on this connection"
    return (
        "cr-sqlite extension is not loaded, so writes to sync-tracked "
        f"tables cannot succeed ({detail}). Install the crsqlite library "
        "or point TEMPLEDB_CRSQLITE_PATH at it (path without the .so "
        f"suffix). Original error: {msg}"
    )


def wal_checkpoint(db_path=None):
    """Flush WAL to main DB file. MUST be called before copying the DB file.
    
    Without this, shutil.copy2 may copy a stale DB missing recent writes
    that are still in the WAL file. This is a silent data loss bug.
    """
    path = db_path or DB_PATH
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    logger.debug(f"WAL checkpoint: {path}")


def safe_copy_db(src=None, dst=None):
    """Copy the DB file safely — uses the SQLite backup API.

    Use this instead of shutil.copy2() for any DB file copy.

    This used to be `wal_checkpoint(src)` then `shutil.copy2`, which is
    only sound if the checkpoint drained the WAL. A checkpoint cannot do
    that while any reader holds an older snapshot: observed moving 18 of
    130,102 frames with two long-lived readers attached. copy2 then
    produced a .sqlite whose committed data was still in the sidecar
    .sqlite-wal — a file that opens and then reports "database disk image
    is malformed". 42% of one month's backups were unrestorable this way.

    Connection.backup() copies committed pages irrespective of reader
    snapshots, so it does not depend on a checkpoint succeeding.
    """
    import sqlite3 as _sq
    src = src or DB_PATH
    source = _sq.connect(f"file:{src}?mode=ro", uri=True)
    try:
        dest = _sq.connect(str(dst))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()


def pid_cmdline(pid) -> str:
    """The templedb subcommand a pid is running, or '?' if unreadable.

    Everything before the arguments is noise here: every one of these
    processes is the same interpreter running the same launcher out of
    the same store path, so a prefix-truncated cmdline printed six
    identical-looking lines. The role (`ai agent serve --stdio`, `gui`,
    `ai mcp daemon`) is the whole point, so drop the interpreter and
    script and keep the rest.
    """
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            parts = [p for p in fh.read().split(b"\0") if p]
    except Exception:
        return "?"
    argv = [p.decode(errors="replace") for p in parts]
    for i, a in enumerate(argv):
        if a.endswith(".py") or a.endswith("templedb"):
            argv = argv[i + 1:]
            break
    else:
        argv = argv[1:]
    return " ".join(argv)[:60] or "?"


def wal_pin_holders(db_path) -> list:
    """Name the processes actually holding a WAL read mark.

    This is a measurement, not a guess. The guess it replaces -- "the
    oldest process with the database open is probably the pin" -- was
    wrong in the way that matters: it blamed an `ai mcp daemon` holding
    only the lock byte that *every* connection holds, while the real pin
    belonged to two `ai agent serve --stdio` processes further down the
    list. An operator sent at the wrong pid restarts the wrong thing,
    sees the WAL keep growing, and concludes the tool is broken. That
    cost eight sightings of one pin before anyone identified the holder.

    Two sources, joined:

    * The -shm file's WalCkptInfo. Two 48-byte WalIndexHdr copies come
      first, so nBackfill sits at offset 96 and aReadMark[0..4] at
      100..119. A mark of 0xFFFFFFFF is an unused slot; anything below
      mxFrame is a snapshot holding the checkpoint there.
    * /proc/locks. SQLite takes a POSIX read lock on one byte per read
      mark -- aLock[3+i], i.e. byte 123+i -- and the kernel records the
      owning pid. Fields are 1-indexed as
      `id: POSIX ADVISORY READ <pid> <maj>:<min>:<inode> <start> <end>`,
      so the pid is field 5 and dev:inode is field 6. Getting those two
      transposed is why this looked impossible at first.

    Returns [(frame, pid, cmdline)] for marks below mxFrame, lowest
    frame first -- the lowest is the one holding the line, and releasing
    a higher one only moves the limit up to the next. Empty on any
    failure, including a non-Linux host with no /proc: a health check
    reports less rather than breaking.
    """
    import struct

    marks = []
    try:
        with open(f"{db_path}-shm", "rb") as fh:
            b = fh.read(160)
        if len(b) < 132:
            return []
        mx, = struct.unpack_from("<I", b, 16)
        read_marks = struct.unpack_from("<5I", b, 100)
    except Exception:
        return []

    try:
        shm_ino = str(os.stat(f"{db_path}-shm").st_ino)
    except Exception:
        return []

    by_byte = {}
    try:
        with open("/proc/locks") as fh:
            for line in fh:
                f = line.split()
                if len(f) < 8:
                    continue
                if f[5].rsplit(":", 1)[-1] != shm_ino:
                    continue
                try:
                    start = int(f[6])
                except ValueError:
                    continue
                by_byte.setdefault(start, []).append(f[4])
    except Exception:
        return []

    for i, frame in enumerate(read_marks):
        if frame == 0xFFFFFFFF or frame == 0 or frame >= mx:
            continue
        for pid in by_byte.get(123 + i, []):
            marks.append((frame, pid, pid_cmdline(pid)))
    marks.sort(key=lambda t: t[0])
    return marks


# Thread-local storage for connections
_thread_local = threading.local()


def apply_standard_pragmas(
    conn: sqlite3.Connection,
    *,
    foreign_keys: bool = True,
    mmap: bool = True,
    load_crsqlite: bool = True,
) -> None:
    """Apply TempleDB's standard SQLite pragmas to a fresh connection.

    Route every long-lived connection through this helper so tuning
    changes (busy_timeout, journal_mode, synchronous) land in one
    place. Callers with special needs pass flags: sync_engine turns
    foreign_keys off during crsqlite init; migrator skips crsqlite
    loading on fresh DBs.
    """
    conn.execute("PRAGMA journal_mode=WAL")
    # Cap the -wal file so a checkpoint TRUNCATES back to this instead of
    # leaving it at high-water mark forever. Without it (the default is -1,
    # unlimited, and the pragma was set nowhere in the tree) a WAL that
    # spikes once stays spiked for the life of the database file: on
    # 2026-10-04 this one sat at 4.0 GB against a 776 MB database and a
    # 105 MB doctor budget, and would not have shrunk on its own even
    # after the reader pinning it went away. This does not slow growth --
    # that is wal_autocheckpoint's job and a reader holding an old
    # snapshot defeats both -- it bounds what is left behind afterwards.
    conn.execute("PRAGMA journal_size_limit=67108864")   # 64 MiB
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-64000")
    conn.execute("PRAGMA temp_store=MEMORY")
    if mmap:
        conn.execute("PRAGMA mmap_size=268435456")
    conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
    if load_crsqlite:
        # Best-effort: sync-tracked table INSERTs need this loaded so
        # crsql_internal_sync_bit resolves inside triggers. Fresh
        # installs without the extension still work for non-sync writes.
        #
        # The failure stays non-fatal (fresh installs must keep working),
        # but it is NOT swallowed: it is recorded in CRSQLITE_LOAD_ERROR
        # and warned about once per process. Silently passing here cost
        # ten days of hourly `ingest git` failures in 2026-09, because the
        # only symptom was a trigger blowing up much later with
        # "no such function: crsql_internal_sync_bit" — an internal symbol
        # that names neither the real problem nor its fix.
        global CRSQLITE_LOAD_ERROR, _CRSQLITE_WARNED
        _tried = "<unresolved>"
        try:
            from sync_engine import CRSQLITE_PATH as _CRSQLITE_PATH
            _tried = _CRSQLITE_PATH
            conn.enable_load_extension(True)
            conn.load_extension(_CRSQLITE_PATH)
            conn.enable_load_extension(False)
            CRSQLITE_LOAD_ERROR = None
        except Exception as exc:
            CRSQLITE_LOAD_ERROR = f"{exc} (tried: {_tried})"
            if not _CRSQLITE_WARNED:
                _CRSQLITE_WARNED = True
                logger.warning(
                    "cr-sqlite extension not loaded (%s). Reads and "
                    "non-sync writes work; any write to a sync_* table "
                    "will fail with 'no such function: "
                    "crsql_internal_sync_bit'. Set TEMPLEDB_CRSQLITE_PATH "
                    "to the crsqlite library (without the .so suffix) to "
                    "fix.", CRSQLITE_LOAD_ERROR)


def get_connection() -> sqlite3.Connection:
    """Get thread-local database connection (connection pooling)"""
    if not hasattr(_thread_local, 'connection'):
        _thread_local.connection = sqlite3.connect(DB_PATH, timeout=30.0)
        _thread_local.connection.row_factory = sqlite3.Row
        apply_standard_pragmas(_thread_local.connection)
        import time as _time
        _thread_local.connection_opened_at = _time.monotonic()
    return _thread_local.connection


# A pooled connection older than this is closed at a request boundary,
# so the next request reopens. Same value and same reasoning as
# MCPServer.DB_CONN_MAX_AGE_SECONDS: long enough that a burst of calls
# shares one connection, short enough to bound a snapshot.
POOLED_CONN_MAX_AGE_SECONDS = 60


def release_pooled_connection() -> bool:
    """Close this thread's pooled connection if it has outlived its bound.

    Call at a REQUEST BOUNDARY, never mid-operation. Returns True if a
    connection was actually closed.

    Why a boundary and not inside get_connection(): the pooled
    connection is handed out by reference and several callers hold it
    across statements (`conn = get_connection()` in file_deps, nixos,
    nix_store, new_machine and entity). Retiring inside the accessor
    would let a nested query_all() close a connection its caller was
    still holding, turning this into a ProgrammingError generator. At a
    boundary nothing holds it, which is the same reason
    mcp_server._release_db_connection() is called from a finally around
    each request rather than from its accessor.

    Why it is needed at all: in WAL mode a reader holding a snapshot
    stops a checkpoint advancing past it, and nothing outside a process
    can end that process's transaction -- SQLite has no server, so the
    only lever is the holder closing its own connection. `ai mcp daemon`
    got that bound on 2026-10-04; this connection, which is how every
    `ai agent serve --stdio` reaches the database, never did. Measured
    2026-10-17, an hour after the daemon side was fixed: the -wal was
    110 MB with the checkpoint pinned at frame 21 and 27,039 frames
    behind it, and the daemon's own maintainer reported busy=1 every
    five minutes. Finalising cursors (2026-10-02, _pooled_cursor) removed
    the known leak here; bounding the connection removes the class.

    Declines while a transaction is open, in either sense -- an explicit
    transaction() block or an implicit write transaction from
    execute(commit=False). Both mean someone is mid-work, and neither
    committing nor rolling back their data is this function's business.
    """
    conn = getattr(_thread_local, 'connection', None)
    if conn is None:
        return False
    if _in_explicit_transaction():
        return False
    try:
        if conn.in_transaction:
            return False
    except Exception:
        return False
    opened_at = getattr(_thread_local, 'connection_opened_at', None)
    if opened_at is None:
        return False
    import time as _time
    if _time.monotonic() - opened_at < POOLED_CONN_MAX_AGE_SECONDS:
        return False
    close_connection()
    return True


def get_simple_connection(db_path: str = None, row_factory: bool = False) -> sqlite3.Connection:
    """
    Get a simple non-pooled database connection with optimal concurrency settings.
    Use this for short-lived operations or when you need a fresh connection.

    Args:
        db_path: Database path (defaults to DB_PATH)
        row_factory: Enable Row factory for dict-like access (default: False)

    Returns:
        Configured SQLite connection with WAL mode and optimal settings
    """
    path = db_path or DB_PATH
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)

    if row_factory:
        conn.row_factory = sqlite3.Row

    apply_standard_pragmas(conn, mmap=False, load_crsqlite=False)

    return conn


def close_sqlite(conn: sqlite3.Connection) -> None:
    """Close CONN for real, including the statements cr-sqlite holds on it.

    cr-sqlite caches prepared statements on every connection it is loaded
    into. sqlite3_close_v2 -- what Connection.close() calls -- does not
    release a connection with unfinalized statements; it leaves a zombie
    that keeps its database and -wal descriptors for the life of the
    process, with no error. `crsql_finalize()` drops the cache first.

    Retiring pooled connections every 60s therefore leaked two fds a
    minute, and an `ai agent serve` hit the 1024 soft limit after about
    8.5 hours. From then on every query failed with "unable to open
    database file": three agents were found that way on 2026-12-26, each
    at exactly 1024 fds, 508 of them the database.
    """
    try:
        conn.execute("SELECT crsql_finalize()").close()
    except sqlite3.Error:
        pass  # extension not loaded, or already closed
    conn.close()


def close_connection():
    """Close thread-local connection"""
    if hasattr(_thread_local, 'connection'):
        try:
            close_sqlite(_thread_local.connection)
        finally:
            delattr(_thread_local, 'connection')
            # Must go with it, or a later get_connection() opens a fresh
            # connection that inherits the old timestamp and is retired
            # on its first boundary, every time.
            if hasattr(_thread_local, 'connection_opened_at'):
                delattr(_thread_local, 'connection_opened_at')


@contextmanager
def _pooled_cursor(conn: sqlite3.Connection):
    """Yield a cursor on the pooled connection and always finalize it.

    Cursors on the long-lived thread-local connection have to be closed
    deterministically rather than left to refcounting. A cursor whose
    statement is still un-finalized holds a read transaction open, and in
    WAL mode that pins the checkpoint: wal_checkpoint(TRUNCATE) returns
    busy and the -wal file grows without bound for the life of the
    process. `query_one` is the usual source — it fetches one row of a
    result that often has more, so the statement never runs to
    completion.

    CPython's refcounting normally frees the local cursor at function
    exit and finalizes the statement, which is why this is invisible in
    short-lived CLI runs. Anything that retains the frame makes the leak
    permanent, and the `except` clauses below do exactly that: they log
    and re-raise, so a caller holding the exception also holds its
    traceback, the frame, and the cursor.

    Observed 2026-10-02 on this database: a 2.1 GB -wal pinned at frame
    445 by `ai agent serve`, un-truncatable for the life of the session.
    Reproduced and fixed by closing the cursor in a finally.
    """
    cursor = conn.cursor()
    try:
        yield cursor
    finally:
        cursor.close()


def _in_explicit_transaction() -> bool:
    """True while a transaction() block is open on this thread."""
    return getattr(_thread_local, 'tx_depth', 0) > 0


@contextmanager
def transaction():
    """Context manager for database transactions.

    While this is open, `execute(commit=True)` does NOT commit. That
    default exists for the many callers that write a single row and
    expect it durable, but when one of them is reached from inside a
    transaction its commit ends the *caller's* transaction too, and
    everything written up to that point silently becomes permanent.

    That is not hypothetical. `project commit` wrapped its whole write
    sequence in this context manager, inserted the vcs_commits row, then
    resolved the VCS session — and session creation inserts into
    vcs_sessions with the commit=True default. The commit row was
    committed by that call, so when a later per-file write raised, the
    rollback below discarded the file states but could not undo the
    commit row: a commit with zero vcs_file_states, listed in the log
    and breaking the parent chain. Reproduced on demand 2026-10-03;
    commit 3ae8d2dc in this repo's own history is one of these.

    Suppressing the inner commit makes the block actually atomic no
    matter what it calls, rather than requiring every transitive callee
    to remember to pass commit=False.
    """
    conn = get_connection()
    depth = getattr(_thread_local, 'tx_depth', 0)
    _thread_local.tx_depth = depth + 1
    try:
        yield conn
        if depth == 0:
            conn.commit()
    except Exception:
        if depth == 0:
            conn.rollback()
        raise
    finally:
        _thread_local.tx_depth = depth


def query_one(sql: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
    """Execute query and return single row as dict"""
    try:
        conn = get_connection()
        with _pooled_cursor(conn) as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()
            return dict(row) if row else None
    except sqlite3.ProgrammingError as e:
        logger.error(f"SQL syntax error: {e}")
        logger.debug(f"Query: {sql[:500]}")
        logger.debug(f"Params: {params}")
        raise
    except sqlite3.OperationalError as e:
        logger.error(f"Database operational error: {e}")
        logger.debug(f"Query: {sql[:500]}")
        raise
    except sqlite3.DatabaseError as e:
        logger.error(f"Database error: {e}")
        logger.debug(f"Query: {sql[:500]}")
        raise


def query_all(sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """Execute query and return all rows as list of dicts"""
    try:
        conn = get_connection()
        with _pooled_cursor(conn) as cursor:
            cursor.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.ProgrammingError as e:
        logger.error(f"SQL syntax error: {e}")
        logger.debug(f"Query: {sql[:500]}")
        logger.debug(f"Params: {params}")
        raise
    except sqlite3.OperationalError as e:
        logger.error(f"Database operational error: {e}")
        logger.debug(f"Query: {sql[:500]}")
        raise
    except sqlite3.DatabaseError as e:
        logger.error(f"Database error: {e}")
        logger.debug(f"Query: {sql[:500]}")
        raise


LIKE_ESCAPE_CHAR = '\\'


def like_escape(text: str) -> str:
    """Escape a user string for use as a LITERAL inside a LIKE pattern.

    Pair with `ESCAPE '\\'` in the SQL, e.g.

        WHERE LOWER(external_ref) LIKE ? ESCAPE '\\'

    LIKE gives `%` and `_` wildcard meaning, and `_` in particular is
    not an exotic character here: it is in 9,846 of the 55,196
    `entities` rows and in roughly a third of this database's slugs and
    paths. Interpolating a query straight into a pattern therefore
    turns an underscore into "any character" and silently widens the
    result set -- `entity search deploy_` returned 858 rows against a
    ground truth of 256, the extras being things like
    `SafeDeploymentQueries` where `deploym` matched `deploy_`. Nothing
    in the output distinguished a wildcard hit from a real one.

    Lives here, next to query_all, so that escaping is written once
    rather than re-derived by each caller that builds a pattern. The
    backslash itself is escaped first, otherwise it would escape the
    escape the SQL engine then inserts.
    """
    return (text.replace(LIKE_ESCAPE_CHAR, LIKE_ESCAPE_CHAR * 2)
                .replace('%', LIKE_ESCAPE_CHAR + '%')
                .replace('_', LIKE_ESCAPE_CHAR + '_'))


def execute(sql: str, params: tuple = (), commit: bool = True) -> int:
    """Execute statement and return lastrowid.

    FOR INSERTs. The return value is `cursor.lastrowid`, which SQLite
    defines only after an INSERT — after an UPDATE or a DELETE it is
    whatever the last INSERT on this connection left behind, a stale
    constant unrelated to the statement you just ran. 27 call sites want
    exactly this and pass the result on as a new row's id.

    **If you want to know how many rows changed, use
    `execute_rowcount`.** `if execute("DELETE FROM ...")` is always-ish
    true and says nothing; that was live in the orphan reap in
    `vcs.py::commit` until 2026-10-23, where it logged "reaped orphaned
    rows" on runs that reaped none.

    Args:
        sql: SQL statement to execute
        params: Parameters for the statement
        commit: Whether to auto-commit (default True for backward compatibility)
                Set to False when using transaction() context manager

    Returns:
        Last inserted row ID. Meaningless for UPDATE and DELETE.
    """
    try:
        conn = get_connection()
        with _pooled_cursor(conn) as cursor:
            cursor.execute(sql, params)
            # Inside transaction(), the caller owns the commit; see there
            # for what committing here used to cost.
            if commit and not _in_explicit_transaction():
                conn.commit()
            return cursor.lastrowid
    except sqlite3.IntegrityError as e:
        logger.error(f"Database constraint violation: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        logger.debug(f"Params: {params}")
        raise
    except sqlite3.ProgrammingError as e:
        logger.error(f"SQL syntax error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        logger.debug(f"Params: {params}")
        raise
    except sqlite3.OperationalError as e:
        logger.error(f"Database operational error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        raise
    except sqlite3.DatabaseError as e:
        logger.error(f"Database error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        raise


def execute_rowcount(sql: str, params: tuple = (), commit: bool = True) -> int:
    """Execute statement and return the number of rows it changed.

    Use this for UPDATE/DELETE. execute() returns cursor.lastrowid, which is
    only meaningful after an INSERT — for an UPDATE or DELETE it reports a
    leftover rowid from the connection, so `n = execute("DELETE ...")` yields
    a number unrelated to how many rows went away.

    Args:
        sql: SQL statement to execute
        params: Parameters for the statement
        commit: Whether to auto-commit (default True)
                Set to False when using transaction() context manager

    Returns:
        Rows modified by the statement (cursor.rowcount)
    """
    try:
        conn = get_connection()
        with _pooled_cursor(conn) as cursor:
            cursor.execute(sql, params)
            # Read rowcount before any commit — see execute() for why the
            # commit is conditional on not being inside transaction().
            affected = cursor.rowcount
            if commit and not _in_explicit_transaction():
                conn.commit()
            return affected
    except sqlite3.IntegrityError as e:
        logger.error(f"Database constraint violation: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        logger.debug(f"Params: {params}")
        raise
    except sqlite3.ProgrammingError as e:
        logger.error(f"SQL syntax error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        logger.debug(f"Params: {params}")
        raise
    except sqlite3.OperationalError as e:
        logger.error(f"Database operational error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        raise
    except sqlite3.DatabaseError as e:
        logger.error(f"Database error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        raise


def executemany(sql: str, params_list: List[tuple], commit: bool = True) -> None:
    """Execute statement with multiple parameter sets

    Args:
        sql: SQL statement to execute
        params_list: List of parameter tuples
        commit: Whether to auto-commit (default True for backward compatibility)
                Set to False when using transaction() context manager
    """
    try:
        conn = get_connection()
        with _pooled_cursor(conn) as cursor:
            cursor.executemany(sql, params_list)
            if commit and not _in_explicit_transaction():
                conn.commit()
    except sqlite3.IntegrityError as e:
        logger.error(f"Database constraint violation in batch operation: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        logger.debug(f"Batch size: {len(params_list)}")
        raise
    except sqlite3.ProgrammingError as e:
        logger.error(f"SQL syntax error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        raise
    except sqlite3.OperationalError as e:
        logger.error(f"Database operational error: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        raise
    except sqlite3.DatabaseError as e:
        logger.error(f"Database error in batch operation: {e}")
        logger.debug(f"SQL: {sql[:500]}")
        raise


# Prepared statement cache
_prepared_statements = {}


def query_prepared(name: str, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """Execute prepared query (cached)"""
    # Note: SQLite doesn't have true prepared statements like PostgreSQL,
    # but we cache the SQL string for consistency
    if name not in _prepared_statements:
        _prepared_statements[name] = sql
    return query_all(_prepared_statements[name], params)


# Common queries (optimized and cached)

def get_project_by_slug(slug: str) -> Optional[Dict[str, Any]]:
    """Get project by slug (cached query)"""
    return query_one(
        "SELECT * FROM projects WHERE slug = ? LIMIT 1",
        (slug,)
    )


def get_environment(project_slug: str, env_name: str) -> Optional[Dict[str, Any]]:
    """Get environment configuration (optimized)"""
    env = query_one("""
        SELECT
            ne.id,
            ne.project_id,
            p.slug AS project_slug,
            p.name AS project_name,
            p.repo_url,
            ne.env_name,
            ne.description,
            ne.base_packages,
            ne.target_packages,
            ne.multi_packages,
            ne.profile,
            ne.runScript
        FROM nix_environments ne
        JOIN projects p ON ne.project_id = p.id
        WHERE p.slug = ? AND ne.env_name = ? AND ne.is_active = 1
        LIMIT 1
    """, (project_slug, env_name))

    if not env:
        return None

    # Get environment variables in single query
    env['variables'] = query_all("""
        SELECT var_name, var_value, description
        FROM nix_env_variables
        WHERE environment_id = ?
        ORDER BY var_name
    """, (env['id'],))

    return env


def list_projects() -> List[Dict[str, Any]]:
    """List all projects with file counts (optimized)"""
    return query_all("""
        SELECT
            p.slug,
            p.name,
            p.repo_url,
            COUNT(pf.id) as file_count,
            SUM(pf.lines_of_code) as total_lines
        FROM projects p
        LEFT JOIN project_files pf ON pf.project_id = p.id
        GROUP BY p.id, p.slug, p.name, p.repo_url
        ORDER BY p.slug
    """)


def list_environments(project_slug: Optional[str] = None) -> List[Dict[str, Any]]:
    """List environments (optimized)"""
    if project_slug:
        return query_all("""
            SELECT
                env_name,
                description,
                json_array_length(base_packages) as package_count,
                (SELECT COUNT(*) FROM nix_env_sessions WHERE environment_id = ne.id) as session_count
            FROM nix_environments ne
            JOIN projects p ON ne.project_id = p.id
            WHERE p.slug = ? AND ne.is_active = 1
            ORDER BY env_name
        """, (project_slug,))
    else:
        return query_all("""
            SELECT
                p.slug as project_slug,
                ne.env_name,
                ne.description,
                json_array_length(ne.base_packages) as package_count,
                (SELECT COUNT(*) FROM nix_env_sessions WHERE environment_id = ne.id) as session_count
            FROM nix_environments ne
            JOIN projects p ON ne.project_id = p.id
            WHERE ne.is_active = 1
            ORDER BY p.slug, ne.env_name
        """)


# Batch operations for performance

def batch_insert_files(files: List[Dict[str, Any]]):
    """Batch insert files (much faster than individual inserts)"""
    if not files:
        return

    conn = get_connection()

    # Prepare data
    values = [
        (
            f.get('project_id'),
            f.get('file_path'),
            f.get('component_name'),
            f.get('file_type_id'),
            f.get('description'),
            f.get('lines_of_code', 0),
            f.get('status', 'active')
        )
        for f in files
    ]

    with _pooled_cursor(conn) as cursor:
        cursor.executemany("""
            INSERT INTO project_files
            (project_id, file_path, component_name, file_type_id, description, lines_of_code, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, values)

    conn.commit()


# Performance monitoring

def get_db_stats() -> Dict[str, Any]:
    """Get database performance statistics"""
    conn = get_connection()
    stats = {}

    # Database size
    result = query_one("SELECT page_count * page_size as size FROM pragma_page_count(), pragma_page_size()")
    stats['size_bytes'] = result['size'] if result else 0
    stats['size_mb'] = stats['size_bytes'] / (1024 * 1024)

    # Table counts
    stats['tables'] = {}
    tables = ['projects', 'project_files', 'nix_environments', 'vcs_commits', 'vcs_branches']
    for table in tables:
        result = query_one(f"SELECT COUNT(*) as count FROM {table}")
        stats['tables'][table] = result['count'] if result else 0

    return stats


def vacuum_db():
    """Vacuum database to reclaim space and optimize"""
    conn = get_connection()
    conn.execute("VACUUM")
    conn.execute("ANALYZE")


def check_integrity() -> bool:
    """Check database integrity"""
    result = query_one("PRAGMA integrity_check")
    return result and result.get('integrity_check') == 'ok'
