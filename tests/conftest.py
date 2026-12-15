#!/usr/bin/env python3
"""
Pytest configuration and shared fixtures for TempleDB tests

Provides common test utilities, fixtures, and helper functions.
"""

import atexit
import os
import sys
import shutil
import tempfile
import sqlite3
import subprocess
from pathlib import Path
from typing import Generator, Dict, Any

import pytest

# ---------------------------------------------------------------------------
# CRITICAL: point db_utils at a per-session temp DB BEFORE importing it.
#
# `src/config.py` computes `DB_PATH = _get_db_path()` at module load, and
# `db_utils` uses that DB_PATH for all connections. If we import db_utils
# without TEMPLEDB_PATH set, DB_PATH resolves to the user's real
# production database (~/.local/share/templedb/templedb.sqlite), which
# is populated with real project slugs — every test that INSERTs into
# `projects` then collides with UNIQUE(slug).
#
# Setting the env var here — before any `from db_utils import ...` —
# is the safe pattern. Each subsequent test file's conftest can wipe
# the temp DB's rowsets to give itself a clean slate.
# ---------------------------------------------------------------------------
if not os.environ.get("TEMPLEDB_PATH"):
    _fd, _test_db_bootstrap = tempfile.mkstemp(suffix=".sqlite",
                                               prefix="templedb-pytest-")
    os.close(_fd)
    os.environ["TEMPLEDB_PATH"] = _test_db_bootstrap

    def _cleanup_test_db_bootstrap():
        try:
            os.unlink(_test_db_bootstrap)
        except OSError:
            pass
    atexit.register(_cleanup_test_db_bootstrap)

# The database this session is allowed to touch, and the one it is not.
#
# TEST_DB is whatever TEMPLEDB_PATH held once the block above finished —
# either the bootstrap temp DB, or a path the caller exported deliberately.
TEST_DB = os.environ["TEMPLEDB_PATH"]
PRODUCTION_DB = str(Path.home() / ".local" / "share" / "templedb" / "templedb.sqlite")


def restore_test_db_path():
    """Re-point TEMPLEDB_PATH and db_utils back at this session's test DB.

    Call this from any fixture teardown that temporarily redirected
    TEMPLEDB_PATH. Do NOT `del os.environ["TEMPLEDB_PATH"]` instead:
    `config._get_db_path()` falls through to
    ~/.local/share/templedb/templedb.sqlite when the variable is absent,
    so deleting it silently re-points the whole suite at the user's real
    database for every test that follows.
    """
    os.environ["TEMPLEDB_PATH"] = TEST_DB
    try:
        import db_utils
    except ImportError:
        return
    db_utils.DB_PATH = TEST_DB
    db_utils.close_connection()


def _paths_in_play():
    """Every DB path something could currently resolve a connection through."""
    paths = [os.environ.get("TEMPLEDB_PATH")]
    try:
        import db_utils
        paths.append(getattr(db_utils, "DB_PATH", None))
    except ImportError:
        pass
    return [p for p in paths if p]


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Refuse to run a test while anything points at the real database.

    Checked before every test rather than once at startup, because the
    failure this guards against is introduced *mid-session*: a fixture
    teardown unsets TEMPLEDB_PATH, and tests that run later — including
    several `_reset()` helpers that loop unqualified `DELETE FROM` over
    project_files, file_contents and content_blobs — resolve straight to
    production. A collection-time check cannot see that.

    The missing-variable case is repaired rather than fatal: it is
    recoverable and the restore is unambiguous. Actively pointing at
    production is fatal.
    """
    if not os.environ.get("TEMPLEDB_PATH"):
        restore_test_db_path()

    real = os.path.realpath(PRODUCTION_DB)
    for path in _paths_in_play():
        if os.path.realpath(path) == real:
            pytest.exit(
                "ABORTED: the test suite resolved to the production database\n"
                f"  {PRODUCTION_DB}\n"
                f"before {item.nodeid}.\n"
                "Refusing to run — this suite deletes rows unconditionally.\n"
                "A fixture teardown most likely unset TEMPLEDB_PATH instead "
                "of calling conftest.restore_test_db_path().",
                returncode=3,
            )


# Add src to path
sys.path.insert(0, str(Path(__file__).parent.parent / 'src'))

# Resolved through sys.modules on every call rather than bound once.
#
# Several test modules do `del sys.modules['db_utils']` to force a
# re-import after re-pointing TEMPLEDB_PATH (tests/vcs/test_sessions.py,
# tests/vcs/test_session_stage_orphans.py, and formerly
# test_gui_reports_scoping.py). The next import builds a SECOND db_utils
# module object with its own DB_PATH and its own connection pool. With
# `from db_utils import execute` these helpers stayed bound to the first
# object forever, so a fixture that re-pointed "db_utils" updated one
# instance while conftest wrote through the other — producing
# "no such table: projects" from a fixture that had just migrated a full
# schema. Looking the module up per call means these always use whichever
# instance is currently live, whatever a test module did to sys.modules.
def _du():
    import db_utils
    return db_utils


def query_one(*a, **kw):
    return _du().query_one(*a, **kw)


def query_all(*a, **kw):
    return _du().query_all(*a, **kw)


def execute(*a, **kw):
    return _du().execute(*a, **kw)


def get_connection(*a, **kw):
    return _du().get_connection(*a, **kw)


def close_connection(*a, **kw):
    return _du().close_connection(*a, **kw)


# ============================================================================
# Test Configuration
# ============================================================================

@pytest.fixture(scope="session")
def db_path(tmp_path_factory) -> str:
    """A migrated throwaway database for schema and constraint tests.

    This used to return ~/.local/share/templedb/templedb.sqlite, so every
    test taking it — and every test taking `db_connection`, which is built
    on it — opened the user's real database. The constraint tests only
    appeared to pass because production happens to have the schema they
    assert on.

    It gets its own file rather than the shared bootstrap DB: the bootstrap
    is deliberately schema-less and individual test groups build just the
    tables they need into it, so migrating it here would change the state
    those groups start from.
    """
    path = str(tmp_path_factory.mktemp("schema") / "templedb.sqlite")
    from migrator import Migrator
    Migrator(path).migrate()
    return path


@pytest.fixture(scope="session")
def templedb_cli() -> str:
    """Get path to templedb CLI"""
    return str(Path(__file__).parent.parent / "templedb")


# ============================================================================
# Database Fixtures
# ============================================================================

@pytest.fixture
def db_connection(db_path: str) -> Generator[sqlite3.Connection, None, None]:
    """Provide a database connection that auto-rolls back"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.rollback()  # Always rollback to not affect database
    conn.close()


@pytest.fixture
def clean_db_session():
    """Ensure database session is clean"""
    close_connection()
    yield
    close_connection()


# ============================================================================
# Test Project Fixtures
# ============================================================================

@pytest.fixture
def temp_project_dir() -> Generator[Path, None, None]:
    """Create a temporary project directory with sample files"""
    test_dir = tempfile.mkdtemp(prefix='templedb_test_')
    test_path = Path(test_dir)

    # Create sample files
    (test_path / 'README.md').write_text('# Test Project\n\nThis is a test.\n')
    (test_path / 'test.py').write_text('print("hello")\n')
    (test_path / 'test.txt').write_text('test content\n')
    (test_path / 'subdir').mkdir()
    (test_path / 'subdir' / 'nested.py').write_text('def foo():\n    pass\n')

    yield test_path

    # Cleanup
    shutil.rmtree(test_path, ignore_errors=True)


@pytest.fixture
def temp_workspace() -> Generator[Path, None, None]:
    """Create a temporary workspace directory.

    Restores write permission before deleting. `project checkout` ends by
    locking the tree to 0444 (lock_checkout, so people edit through
    `templedb edit` rather than the generated output), and
    shutil.rmtree(ignore_errors=True) then silently fails on every file —
    leaving the directory behind and saying nothing, because the errors
    are ignored. Any test that checks out into here leaked its workspace.
    """
    workspace = tempfile.mkdtemp(prefix='templedb_workspace_')
    yield Path(workspace)
    for root, dirs, files in os.walk(workspace):
        for name in dirs + files:
            try:
                p = os.path.join(root, name)
                os.chmod(p, os.stat(p).st_mode | 0o200)
            except OSError:
                pass
    shutil.rmtree(workspace, ignore_errors=True)


@pytest.fixture(scope="module")
def module_db(request) -> Generator[str, None, None]:
    """Give the requesting MODULE a database of its own.

    For modules that hand-build a partial schema. Several of them create
    `CREATE TABLE IF NOT EXISTS projects (id, name, slug)` through
    db_utils.execute(), i.e. into the one shared bootstrap DB. Whichever
    module ran first then decided whether `projects` was complete, and a
    partial winner silently broke `bootstrap_schema` for everyone else:
    schema.sql's own CREATE TABLE IF NOT EXISTS is a no-op against an
    existing table, so columns added by later migrations (nix_build_status,
    git_branch) never appeared and a view referencing them aborted the
    script. Six files' worth of tests — 105 of them — were erroring at
    setup despite passing 100% when run alone.

    Isolating the builder is the fix rather than making schema.sql
    defensive: the partial tables are legitimate (these tests only need
    three columns), what is illegitimate is writing them somewhere shared.

    Depend on this from a module-scoped autouse fixture, so it is in place
    before any per-test fixture calls execute():

        @pytest.fixture(scope="module", autouse=True)
        def _isolated_db(module_db):
            pass
    """
    name = request.module.__name__.rsplit(".", 1)[-1]
    fd, path = tempfile.mkstemp(suffix=".sqlite", prefix=f"templedb-{name}-")
    os.close(fd)

    prev_env = os.environ.get("TEMPLEDB_PATH")
    os.environ["TEMPLEDB_PATH"] = path
    try:
        import db_utils
    except ImportError:
        db_utils = None
        prev_db_path = None
    else:
        prev_db_path = getattr(db_utils, "DB_PATH", None)
        db_utils.close_connection()
        db_utils.DB_PATH = path

    try:
        yield path
    finally:
        # Restore before unlinking: pytest_runtest_setup's production
        # guard runs before the next test, and a dangling DB_PATH that
        # points at a deleted file produces a far less obvious failure
        # than a restored one.
        if db_utils is not None:
            db_utils.close_connection()
            if prev_db_path is not None:
                db_utils.DB_PATH = prev_db_path
        if prev_env is not None:
            os.environ["TEMPLEDB_PATH"] = prev_env
        else:
            os.environ.pop("TEMPLEDB_PATH", None)
        try:
            os.unlink(path)
        except OSError:
            pass


@pytest.fixture(scope="session")
def _schema_db() -> Generator[str, None, None]:
    """A dedicated database with the FULL schema, built once per session.

    Deliberately its own file rather than the shared bootstrap DB.
    schema.sql is `CREATE TABLE IF NOT EXISTS` throughout, which makes it
    additive in the happy case but powerless against a table that already
    exists in a narrower form: several modules hand-build three-column
    `projects` / partial `content_blobs` for their own use, and against
    those the matching CREATE is a silent no-op, so columns introduced by
    later migrations (nix_build_status, git_branch, external_path) never
    appear. The first view or index referring to one then aborts the whole
    script, and because this was session-scoped the failure was cached and
    re-raised for every later consumer — which is how 32 tests in three
    files ended up erroring at setup while passing 100% in isolation.

    Applying to a pristine file makes that unreachable by construction:
    no module has had a chance to touch it, so schema.sql always lands on
    an empty database, which is the one case it is guaranteed to handle.
    """
    fd, path = tempfile.mkstemp(suffix=".sqlite", prefix="templedb-schema-")
    os.close(fd)
    root = Path(__file__).parent.parent
    conn = sqlite3.connect(path)
    try:
        conn.executescript((root / "migrations" / "schema.sql").read_text())
        # file_types must be non-empty: project_files carries an FK to it.
        if not conn.execute("SELECT 1 FROM file_types LIMIT 1").fetchone():
            try:
                conn.executescript(
                    (root / "migrations" / "file_tracking_schema.sql").read_text())
            except sqlite3.OperationalError:
                conn.execute("INSERT OR IGNORE INTO file_types "
                             "(type_name, category) VALUES ('python', 'backend')")
        # ...but non-empty is not sufficient. file_tracking_schema.sql seeds
        # 32 web/SQL types and none of the scanner's own vocabulary
        # ('python', 'markdown', 'text_file', ...), which arrives in the
        # numbered seed migrations. Applying schema.sql alone therefore
        # produces a database where ProjectImporter silently matches zero
        # files -- the scan finds them, the lookup misses, and the import
        # reports success. Seed the scanner vocabulary too so this DB has
        # production's type set rather than a subset of it.
        for seed in ("109_binary_asset_file_types.sql",
                     "138_seed_scanner_file_types.sql"):
            seed_path = root / "migrations" / seed
            if seed_path.exists():
                try:
                    conn.executescript(seed_path.read_text())
                except sqlite3.OperationalError:
                    pass
        conn.commit()
    finally:
        conn.close()
    try:
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


@pytest.fixture
def bootstrap_schema(_schema_db: str) -> Generator[str, None, None]:
    """Point db_utils at the fully-migrated schema DB for this test.

    `test_project` and friends reach the database through db_utils, so the
    pointing has to happen per test rather than once: module_db and
    tests/agent's _agent_db swap TEMPLEDB_PATH while they are active, and
    a single session-scoped swap would either fight them or be undone by
    them depending on collection order.
    """
    prev_env = os.environ.get("TEMPLEDB_PATH")
    os.environ["TEMPLEDB_PATH"] = _schema_db
    try:
        import db_utils
    except ImportError:
        db_utils = None
        prev_db_path = None
    else:
        prev_db_path = getattr(db_utils, "DB_PATH", None)
        db_utils.close_connection()
        db_utils.DB_PATH = _schema_db

    try:
        yield _schema_db
    finally:
        if db_utils is not None:
            db_utils.close_connection()
            if prev_db_path is not None:
                db_utils.DB_PATH = prev_db_path
        if prev_env is not None:
            os.environ["TEMPLEDB_PATH"] = prev_env
        else:
            os.environ.pop("TEMPLEDB_PATH", None)


@pytest.fixture
def seeded_project(bootstrap_schema: str) -> Generator[str, None, None]:
    """A project that really exists in the test DB, with files to check out.

    For the tests that drive `templedb project checkout` as a subprocess.
    They used to hardcode `project_slug = "templedb"  # Use existing
    project` — the developer's production database, 827 files and all. Run
    against the suite's own DB the subprocess failed with "no such table:
    projects", and run against the real one it wrote a few hundred
    read-only files into /tmp and registered a checkout row. Neither is a
    test.

    The subprocess inherits TEMPLEDB_PATH from os.environ (run_templedb_cmd
    passes no env=), and bootstrap_schema points that at the migrated
    schema DB — so the child process sees these rows.

    Twelve files, and the count is load-bearing rather than arbitrary.
    test_commit_empty_workspace_fails expects a commit from an empty
    workspace to fail, and what actually makes it fail is commit's
    mass-deletion guard: MASS_DELETE_FLOOR = 10 files AND
    MASS_DELETE_FRACTION = 0.5 missing. Below ten files an empty workspace
    is just a legitimate commit that deletes everything, and the test
    failed with "assert 0 != 0" against a two-file project. It had been
    passing only because it ran against the 827-file production project.

    test-workflow-deleteme.md is here for the same class of reason:
    test_checkout_edit_commit_workflow deletes it and expects the commit to
    carry an add or a modify too. If the file is absent the test creates
    and commits it first, and that intermediate commit consumes the add and
    the modify, leaving the final commit holding only a deletion. Against
    the real database the file already existed as litter from earlier runs,
    so the branch was skipped and the test passed. Providing it keeps the
    sequence honest instead of depending on debris.

    Rows are removed afterwards because the schema DB is shared across the
    session. Note this is also why the fixture does not reuse a fixed slug:
    five projects named proj_a/proj_b/proj_ctx/proj_sess/proj_missing are
    sitting in the production database from a test run on 2026-08-29 that
    wrote to it, which is what the pytest_runtest_setup guard now prevents.
    """
    slug = f"ckout-probe-{os.getpid()}"

    execute("INSERT OR IGNORE INTO file_types (type_name, category) "
            "VALUES ('python', 'backend')")
    ft = query_one("SELECT id FROM file_types WHERE type_name = 'python'")

    execute("INSERT INTO projects (slug, name, repo_url, git_branch) "
            "VALUES (?, ?, '', 'main')", (slug, slug))
    project = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))
    pid = project['id']

    # A branch, because the checkout→edit→commit tests commit afterwards.
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))

    import hashlib
    files = [
        ("README.md", "# probe\n"),
        ("src/main.py", "def main():\n    return 1\n"),
        # Deleted by test_checkout_edit_commit_workflow; see the docstring.
        ("test-workflow-deleteme.md", "# file to delete\n"),
    ]
    # Filler up to twelve, to clear MASS_DELETE_FLOOR.
    files += [(f"src/mod_{i:02d}.py", f"VALUE = {i}\n") for i in range(1, 10)]

    for path, text in files:
        h = hashlib.sha256(text.encode()).hexdigest()
        # reference_count is left to the increment_blob_reference trigger;
        # presetting it is what made blob_refcount_is_accurate report
        # phantom drift in another fixture.
        execute("INSERT OR IGNORE INTO content_blobs "
                "(hash_sha256, content_text, content_type, encoding, "
                " file_size_bytes) VALUES (?, ?, 'text', 'utf-8', ?)",
                (h, text, len(text)))
        execute("INSERT INTO project_files "
                "(project_id, file_type_id, file_path, file_name, status) "
                "VALUES (?, ?, ?, ?, 'active')",
                (pid, ft['id'] if ft else None, path, path.rsplit('/', 1)[-1]))
        fid = query_one("SELECT id FROM project_files WHERE project_id = ? "
                        "AND file_path = ?", (pid, path))['id']
        execute("INSERT INTO file_contents "
                "(file_id, content_hash, file_size_bytes, is_current) "
                "VALUES (?, ?, ?, 1)", (fid, h, len(text)))

    try:
        yield slug
    finally:
        # vcs_session_heads must go first and by hand. Its session_id and
        # branch_id cascade, but head_commit_id references vcs_commits with
        # no ON DELETE CASCADE and is NOT NULL — so when deleting the
        # project cascades branches and commits in an unspecified order,
        # that column can be left pointing at a row already gone and the
        # whole teardown fails with "FOREIGN KEY constraint failed". These
        # tests commit, and their commits are session-scoped, so the row
        # exists whenever a test got as far as committing.
        execute("DELETE FROM vcs_session_heads WHERE branch_id IN "
                "(SELECT id FROM vcs_branches WHERE project_id = ?)", (pid,))
        # Everything else hangs off the project by cascade: branches ->
        # commits -> file states, files -> contents and snapshots,
        # checkouts. content_blobs are left alone (file_contents references
        # them ON DELETE RESTRICT, and they are shared by hash anyway).
        execute("DELETE FROM projects WHERE id = ?", (pid,))


@pytest.fixture
def test_project(bootstrap_schema: str,
                 temp_project_dir: Path) -> Generator[Dict[str, Any], None, None]:
    """Create and cleanup a test project in database"""
    project_slug = f"test_{os.getpid()}"

    # Create project record
    execute("""
        INSERT INTO projects (slug, name, repo_url, git_branch)
        VALUES (?, ?, ?, 'main')
    """, (project_slug, f"Test Project {project_slug}", str(temp_project_dir)))

    project = query_one("SELECT * FROM projects WHERE slug = ?", (project_slug,))

    yield {
        'slug': project_slug,
        'id': project['id'],
        'path': temp_project_dir,
        'name': project['name']
    }

    # Cleanup
    if project:
        execute("DELETE FROM file_contents WHERE file_id IN (SELECT id FROM project_files WHERE project_id = ?)", (project['id'],))
        execute("DELETE FROM project_files WHERE project_id = ?", (project['id'],))
        execute("DELETE FROM vcs_commits WHERE project_id = ?", (project['id'],))
        execute("DELETE FROM vcs_branches WHERE project_id = ?", (project['id'],))
        execute("DELETE FROM projects WHERE id = ?", (project['id'],))


# ============================================================================
# CLI Helper Functions
# ============================================================================

def _templedb_entrypoint() -> str:
    """Resolve how to invoke the CLI.

    This used to be a hardcoded `Path(__file__).parent.parent / "templedb"`
    — a repo-root entry point that does not exist. CLAUDE.md records the
    same trap for /home/zach/templeDB/templedb: that directory holds
    sources only, and pointing anything at it fails (templedb-mcp.service
    crash-looped on exactly this with status=203/EXEC). Here it surfaced as
    FileNotFoundError across test_concurrent, test_snapshot, test_workflow
    and test_transactions, and stayed hidden because those modules were
    also failing at collection.

    Order: TEMPLEDB_CLI override, then a repo entry point if one really
    exists, then the installed CLI on PATH — which is how every other
    caller invokes it, tests/test_write_path_regressions.py included.
    """
    override = os.environ.get("TEMPLEDB_CLI")
    if override:
        return override
    local = Path(__file__).parent.parent / "templedb"
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return "templedb"


def run_templedb_cmd(args: list, check: bool = True) -> subprocess.CompletedProcess:
    """
    Run templedb CLI command

    Args:
        args: Command arguments (e.g., ['project', 'list'])
        check: Raise exception on non-zero exit code

    Returns:
        CompletedProcess with stdout, stderr, returncode
    """
    cmd = [_templedb_entrypoint()] + args

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False
    )

    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, cmd, result.stdout, result.stderr
        )

    return result


def checkout_project(project_slug: str, workspace: Path, force: bool = True) -> None:
    """Checkout a project to workspace"""
    args = ['project', 'checkout', project_slug, str(workspace)]
    if force:
        args.append('--force')
    run_templedb_cmd(args)


def commit_project(
    project_slug: str,
    workspace: Path,
    message: str,
    force: bool = False,
    strategy: str = None
) -> subprocess.CompletedProcess:
    """
    Commit changes from workspace

    Returns:
        CompletedProcess (check returncode for success/failure)
    """
    args = ['project', 'commit', project_slug, str(workspace), '-m', message]
    if force:
        args.append('--force')
    if strategy:
        args.extend(['--strategy', strategy])

    return run_templedb_cmd(args, check=False)


# ============================================================================
# Database Query Helpers
# ============================================================================

def get_project_stats(project_slug: str) -> Dict[str, int]:
    """Get file and commit counts for a project"""
    project = query_one("SELECT id FROM projects WHERE slug = ?", (project_slug,))
    if not project:
        return {'files': 0, 'commits': 0, 'contents': 0}

    files = query_one(
        "SELECT COUNT(*) as count FROM project_files WHERE project_id = ?",
        (project['id'],)
    )['count']

    commits = query_one(
        "SELECT COUNT(*) as count FROM vcs_commits WHERE project_id = ?",
        (project['id'],)
    )['count']

    contents = query_one(
        """
        SELECT COUNT(*) as count FROM file_contents
        WHERE file_id IN (SELECT id FROM project_files WHERE project_id = ?)
        """,
        (project['id'],)
    )['count']

    return {'files': files, 'commits': commits, 'contents': contents}


def get_latest_commit(project_slug: str) -> Dict[str, Any]:
    """Get latest commit for a project"""
    return query_one("""
        SELECT c.*
        FROM vcs_commits c
        JOIN projects p ON c.project_id = p.id
        WHERE p.slug = ?
        ORDER BY c.commit_timestamp DESC
        LIMIT 1
    """, (project_slug,))


def count_table_rows(table_name: str) -> int:
    """Count rows in a table"""
    result = query_one(f"SELECT COUNT(*) as count FROM {table_name}")
    return result['count'] if result else 0


# ============================================================================
# File System Helpers
# ============================================================================

def create_file(path: Path, content: str) -> None:
    """Create a file with content"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def modify_file(path: Path, append: str = None, content: str = None) -> None:
    """Modify a file by appending or replacing content"""
    import os
    # Ensure file is writable (checkouts may be read-only)
    if path.exists() and not os.access(path, os.W_OK):
        path.chmod(0o644)
    if append:
        with open(path, 'a') as f:
            f.write(append)
    elif content:
        path.write_text(content)


def delete_file(path: Path) -> None:
    """Delete a file if it exists"""
    if path.exists():
        path.unlink()


# ============================================================================
# Assertion Helpers
# ============================================================================

def assert_file_exists(path: Path, message: str = None) -> None:
    """Assert that a file exists"""
    if not path.exists():
        msg = message or f"File should exist: {path}"
        pytest.fail(msg)


def assert_file_not_exists(path: Path, message: str = None) -> None:
    """Assert that a file does not exist"""
    if path.exists():
        msg = message or f"File should not exist: {path}"
        pytest.fail(msg)


def assert_file_contains(path: Path, text: str, message: str = None) -> None:
    """Assert that a file contains specific text"""
    if not path.exists():
        pytest.fail(f"File does not exist: {path}")

    content = path.read_text()
    if text not in content:
        msg = message or f"File should contain '{text}': {path}"
        pytest.fail(msg)
