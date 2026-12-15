#!/usr/bin/env python3
"""`admin db status` and `admin db migrate` must answer from the same set.

Regression: `migrate` grew `--from-db` (migration SQL read out of the
templedb project in the database, so a schema change does not have to wait
on a nix rebuild) but `status` kept reading only the installed package.
The two then answered the same question from different file sets, and
status reported "118 applied, 0 pending" on a database with 158, 159 and
160 genuinely unapplied -- a clean bill of health produced by looking in
the stale place.
"""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / 'src'))

from migrator import db_migration_filenames  # noqa: E402


def _make_db(tmp_path, migrations):
    """A database carrying the templedb project with `migrations` tracked."""
    path = tmp_path / "t.sqlite"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE projects (id INTEGER PRIMARY KEY, slug TEXT);
        CREATE TABLE project_files (
            id INTEGER PRIMARY KEY, project_id INTEGER,
            file_path TEXT, status TEXT);
        INSERT INTO projects (id, slug) VALUES (1, 'templedb');
    """)
    con.executemany(
        "INSERT INTO project_files (project_id, file_path, status) "
        "VALUES (1, ?, 'active')", [(m,) for m in migrations])
    con.commit()
    con.close()
    return str(path)


def test_lists_top_level_migrations(tmp_path):
    db = _make_db(tmp_path, [
        "migrations/158_test_run_identity.sql",
        "migrations/159_claim_calculus.sql",
    ])
    assert db_migration_filenames(db) == {
        "158_test_run_identity.sql", "159_claim_calculus.sql"}


def test_excludes_archived_subdirectory(tmp_path):
    """Nested migrations stay out: _discover_migrations globs non-recursively,
    so pulling archived/ in flat would resurrect retired version numbers."""
    db = _make_db(tmp_path, [
        "migrations/158_test_run_identity.sql",
        "migrations/archived/017_add_dotfiles.sql",
    ])
    assert db_migration_filenames(db) == {"158_test_run_identity.sql"}


def test_excludes_non_sql_and_deleted(tmp_path):
    db = _make_db(tmp_path, ["migrations/README.md"])
    assert db_migration_filenames(db) == set()


def test_drift_is_detectable(tmp_path):
    """The comparison status performs: DB set minus installed set."""
    db = _make_db(tmp_path, [
        "migrations/158_test_run_identity.sql",
        "migrations/159_claim_calculus.sql",
        "migrations/160_verification_inputs.sql",
    ])
    installed = {"158_test_run_identity.sql"}      # package lags by two
    assert sorted(db_migration_filenames(db) - installed) == [
        "159_claim_calculus.sql", "160_verification_inputs.sql"]


@pytest.mark.parametrize("path", ["/nonexistent/nope.sqlite"])
def test_missing_database_is_not_an_error(path):
    """Cross-checking must never be the thing that breaks status."""
    assert db_migration_filenames(path) == set()


def test_database_without_project_tables_is_empty(tmp_path):
    path = tmp_path / "bare.sqlite"
    sqlite3.connect(path).close()
    assert db_migration_filenames(str(path)) == set()
