#!/usr/bin/env python3
"""A file deleted before it was ever committed still leaves debris.

`_split_deletion_debris` read the pre-deletion bytes from the newest
`change_type <> 'deleted'` row, which assumes the file was committed at
least once while it still existed. Everything written with `file set`
breaks that assumption: `file set` lands content WITHOUT a commit, so a
path created and then deleted has exactly one `vcs_file_states` row, and
it is the deletion. Filtering deletions out left `last_hash` NULL and
called the path genuine work.

That is not hypothetical — it is why the first version of the
`templedb commit` guard still re-added all six files of the 2026-12-11
probe, which were `file set` into existence. The deletion row carries
`old_hash`, so the bytes ARE on record; the query just was not looking
at the row that held them.

These tests go through real SQL rather than a fake repository, because
the defect was in the query and a stubbed `query_all` would have
reported success for it.
"""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest

from db_utils import execute, query_one


@pytest.fixture(scope="module", autouse=True)
def _isolated_db(module_db):
    """Hand-built partial schema; keep it out of the shared bootstrap DB.

    See module_db in tests/conftest.py.
    """


def _schema():
    for stmt in (
        """CREATE TABLE IF NOT EXISTS projects (
               id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, slug TEXT UNIQUE)""",
        """CREATE TABLE IF NOT EXISTS project_files (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               project_id INTEGER NOT NULL, file_path TEXT NOT NULL,
               file_name TEXT, status TEXT DEFAULT 'active',
               UNIQUE(project_id, file_path))""",
        """CREATE TABLE IF NOT EXISTS vcs_commits (
               id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER,
               commit_hash TEXT, commit_timestamp TEXT)""",
        """CREATE TABLE IF NOT EXISTS vcs_file_states (
               id INTEGER PRIMARY KEY AUTOINCREMENT, commit_id INTEGER,
               file_id INTEGER, file_path TEXT, content_hash TEXT,
               change_type TEXT)""",
        # Needed and deliberately left EMPTY. Anything the DB pass calls
        # work falls through to _split_git_deletion_debris, which looks up
        # the project's canonical checkout to find a git repo to ask. With
        # no row it declines and returns the candidates unchanged, which is
        # the behaviour these tests want to observe — they are about the
        # DB pass. The git pass has its own coverage in
        # test_checkout_git_debris.py. Omitting the table entirely does not
        # isolate the git pass, it just makes it raise.
        """CREATE TABLE IF NOT EXISTS checkouts (
               id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER,
               checkout_path TEXT, kind TEXT, is_active INTEGER DEFAULT 1)""",
    ):
        execute(stmt)


def _reset():
    for t in ('vcs_file_states', 'vcs_commits', 'project_files', 'projects',
              'checkouts'):
        execute(f"DELETE FROM {t}")


@pytest.fixture
def case(tmp_path):
    """Seed a tombstoned path plus its commit history, and run the split.

    `history` is a list of (change_type, content) in commit order. The
    hash stored for each row is the sha256 of its content, which is what
    both a real add row and a real deletion row (`old_hash`) hold.
    """
    _schema()

    def _run(history, disk_content, path='thing.py', status='deleted'):
        _reset()
        execute("INSERT INTO projects (name, slug) VALUES ('dc', 'dc')")
        pid = query_one("SELECT id FROM projects WHERE slug = 'dc'")['id']
        execute("""INSERT INTO project_files (project_id, file_path,
                                             file_name, status)
                   VALUES (?, ?, ?, ?)""",
                (pid, path, Path(path).name, status))
        fid = query_one("""SELECT id FROM project_files
                            WHERE project_id = ? AND file_path = ?""",
                        (pid, path))['id']

        for i, (change_type, content) in enumerate(history):
            execute("""INSERT INTO vcs_commits (project_id, commit_hash,
                                                commit_timestamp)
                       VALUES (?, ?, ?)""",
                    (pid, f'h{i}', f'2026-12-11 10:0{i}:00'))
            cid = query_one(
                "SELECT id FROM vcs_commits ORDER BY id DESC LIMIT 1")['id']
            stored = ('DELETED' if content is None
                      else hashlib.sha256(content.encode()).hexdigest())
            execute("""INSERT INTO vcs_file_states (commit_id, file_id,
                                                    file_path, content_hash,
                                                    change_type)
                       VALUES (?, ?, ?, ?, ?)""",
                    (cid, fid, path, stored, change_type))

        if disk_content is not None:
            (tmp_path / path).write_text(disk_content)

        from repositories.checkout_repository import CheckoutRepository
        repo = CheckoutRepository.__new__(CheckoutRepository)
        return repo._split_deletion_debris(pid, tmp_path, [path])

    return _run


def test_deleted_before_it_was_ever_committed(case):
    """The six probe files, in one test.

    One row in the whole history and it is the deletion. Its old_hash is
    the only record of the bytes, and it matches what is on disk — so
    nothing was written after the deletion and there is no work here.
    """
    work, debris = case([('deleted', 'c-1\n')], disk_content='c-1\n')
    assert debris == ['thing.py']
    assert work == []


def test_uncommitted_path_with_different_bytes_is_still_work(case):
    """The discriminator has to keep discriminating in the new case too —
    otherwise widening the query just suppresses everything."""
    work, debris = case([('deleted', 'c-1\n')],
                        disk_content='i edited this after\n')
    assert work == ['thing.py']
    assert debris == []


def test_the_committed_then_deleted_case_is_unchanged(case):
    """The shape that already worked, pinned so the widened predicate
    does not change its answer: the add row and the deletion row carry
    the same hash, so either source agrees."""
    work, debris = case([('added', 'v1\n'), ('deleted', 'v1\n')],
                        disk_content='v1\n')
    assert debris == ['thing.py']


def test_the_newest_real_hash_wins_over_an_older_one(case):
    """added v1 -> modified v2 -> deleted. A tree holding v2 is debris;
    a tree holding v1 predates the last edit and is not what the
    deletion removed."""
    hist = [('added', 'v1\n'), ('modified', 'v2\n'), ('deleted', 'v2\n')]
    assert case(hist, disk_content='v2\n')[1] == ['thing.py']
    assert case(hist, disk_content='v1\n')[0] == ['thing.py']


def test_a_sentinel_hash_is_not_treated_as_content(case):
    """`_commit_deleted_file` writes the literal 'DELETED' when it has no
    old_hash. Comparing a disk hash against that string can never match,
    and letting it win over a real hash earlier in the history would
    reintroduce the NULL case by another route."""
    work, debris = case([('added', 'v1\n'), ('deleted', None)],
                        disk_content='v1\n')
    assert debris == ['thing.py'], "falls back to the real hash from the add"


def test_an_active_row_is_never_debris(case):
    """Only non-active rows are candidates — an active path is tracked,
    and its disk copy is a normal file, not a leftover."""
    work, debris = case([('added', 'v1\n')], disk_content='v1\n',
                        status='active')
    assert debris == []


def test_a_path_missing_from_disk_is_not_debris(case):
    """Nothing to classify, and read_bytes would raise."""
    work, debris = case([('deleted', 'c-1\n')], disk_content=None)
    assert debris == []
    assert work == ['thing.py']
