"""file_history and commit_diff: history as a relation, not a command.

Item C of the 2026-12-05 Dolt deep-dive. Five hand-written commands
answer history questions today — `vcs log`, `vcs show`, `vcs diff`,
`source snapshot`, `source revisions` — each a bespoke query plus a
renderer, and each a parity target for the Rust port. A question nobody
anticipated needs a sixth. `commit_files` already showed that a view is
the cheap way to add a read.

Three things here are not cosmetic, and each is a silent wrong answer if
got wrong. All three came out of running the views against the live
database rather than out of writing them:

  - project_slug resolves through vcs_commits, not project_files, so a
    file whose project_files row was hard-deleted keeps its history.
    That is the whole reason migration 118 denormalised file_path onto
    vcs_file_states, and a join through project_files in the view would
    undo it.
  - file_path is read straight off the denormalised column. The report
    proposed COALESCE(vfs.file_path, pf.file_path) for the rows that
    predate 118 — correct output, but it makes file_path a computed
    expression and EXPLAIN QUERY PLAN then says SCAN vfs for
    `WHERE file_path = ?`. History-for-one-path is the commonest read
    these views add and file states are never pruned, so migration 150
    finishes 118's backfill (14 rows, all recoverable) and indexes the
    column instead.
  - a 'deleted' row carries a NON-NULL content_hash (observed on
    src/merge_resolver.py, whose delete has old and new as the same
    hash). Read literally that says the delete produced content.
"""
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / 'src'))

SLUG = 'view-probe'


def _seed():
    """Two commits over three files, including a delete and a NULL path.

    Returns dict of useful ids.
    """
    from db_utils import execute, query_one

    execute("INSERT INTO projects (slug, name) VALUES (?, 'View Probe')",
            (SLUG,))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (SLUG,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']
    ftid = query_one("SELECT id FROM file_types LIMIT 1")['id']

    files = {}
    for name in ('kept.py', 'gone.py', 'ancient.py'):
        execute("INSERT INTO project_files (project_id, file_type_id, "
                "file_path, file_name, status) VALUES (?, ?, ?, ?, 'active')",
                (pid, ftid, name, name))
        files[name] = query_one(
            "SELECT id FROM project_files WHERE project_id = ? "
            "AND file_path = ?", (pid, name))['id']

    commits = {}
    for h, ts, msg in (('AAAA1111', '2026-01-01 00:00:00', 'first'),
                       ('BBBB2222', '2026-02-02 00:00:00', 'second')):
        execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
                "author, commit_message, commit_timestamp) "
                "VALUES (?, ?, ?, 'tester', ?, ?)",
                (pid, bid, h, msg, ts))
        commits[h] = query_one("SELECT id FROM vcs_commits WHERE commit_hash=?",
                               (h,))['id']

    def state(cid, fid, path, change, old_h, new_h, lines):
        execute("INSERT INTO vcs_file_states (commit_id, file_id, file_path, "
                "change_type, content_hash, old_content_hash, line_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, fid, path, change, new_h, old_h, lines))

    state(commits['AAAA1111'], files['kept.py'], 'kept.py',
          'added', None, 'h' * 64, 10)
    state(commits['AAAA1111'], files['gone.py'], 'gone.py',
          'added', None, 'g' * 64, 20)
    # The pre-migration-118 shape: file_path NULL on the state row, so
    # the view has to fall back to project_files.
    state(commits['AAAA1111'], files['ancient.py'], None,
          'added', None, 'a' * 64, 30)
    # The delete that carries a content_hash anyway.
    state(commits['BBBB2222'], files['gone.py'], 'gone.py',
          'deleted', 'g' * 64, 'g' * 64, 20)
    state(commits['BBBB2222'], files['kept.py'], 'kept.py',
          'modified', 'h' * 64, 'i' * 64, 11)

    return {'pid': pid, 'bid': bid, 'files': files, 'commits': commits}


@pytest.fixture
def views_db(_schema_db, tmp_path):
    """A private copy of the migrated schema, seeded, per test.

    Same reason as tests/vcs/test_conflict_gate.py: the session-scoped
    schema file cannot be shared by tests that write rows.
    """
    import db_utils

    dst = str(tmp_path / 'views.sqlite')
    shutil.copy(_schema_db, dst)

    prev_env = os.environ.get('TEMPLEDB_PATH')
    prev_path = getattr(db_utils, 'DB_PATH', None)
    os.environ['TEMPLEDB_PATH'] = dst
    db_utils.close_connection()
    db_utils.DB_PATH = dst
    try:
        if not db_utils.query_one(
                "SELECT name FROM sqlite_master WHERE name='file_history'"):
            pytest.skip("file_history not in this schema (migration 150)")
        seeded = _seed()
        # Replay migration 150 over the seeded rows, from the real file
        # rather than a copy of its statements. schema.sql carries the
        # views and the index but not the one-time backfill, and the
        # fixture deliberately seeds a pre-118-shaped row (file_path
        # NULL) afterwards — so without this the backfill assertion
        # would be testing nothing.
        migration = (Path(__file__).parent.parent.parent / 'migrations'
                     / '150_file_history_commit_diff.sql')
        conn = sqlite3.connect(dst)
        try:
            conn.executescript(migration.read_text())
            conn.commit()
        finally:
            conn.close()
        db_utils.close_connection()
        yield seeded
    finally:
        db_utils.close_connection()
        if prev_path is not None:
            db_utils.DB_PATH = prev_path
        if prev_env is not None:
            os.environ['TEMPLEDB_PATH'] = prev_env
        else:
            os.environ.pop('TEMPLEDB_PATH', None)


class TestFileHistory:

    def test_one_file_over_time_newest_first(self, views_db):
        from db_utils import query_all
        rows = query_all(
            "SELECT revision, change_type, line_count FROM file_history "
            " WHERE project_slug = ? AND file_path = 'kept.py' "
            " ORDER BY observed_at DESC", (SLUG,))
        assert [r['revision'] for r in rows] == ['BBBB2222', 'AAAA1111']
        assert [r['change_type'] for r in rows] == ['modified', 'added']

    def test_a_delete_does_not_report_content(self, views_db):
        """Masked the way commit_files masks it.

        vcs_file_states stores the same hash in old and new on a delete.
        Surfacing that verbatim says the delete produced content, and a
        reader who has to know the quirk to read the column is a reader
        who will eventually not know it.
        """
        from db_utils import query_one
        row = query_one(
            "SELECT content_hash, old_content_hash, line_count "
            "  FROM file_history "
            " WHERE project_slug = ? AND file_path = 'gone.py' "
            "   AND change_type = 'deleted'", (SLUG,))
        assert row['content_hash'] is None
        assert row['line_count'] is None
        assert row['old_content_hash'] == 'g' * 64, \
            "the hash it deleted is still the useful half"

    def test_pre_118_rows_are_backfilled_not_coalesced(self, views_db):
        """Migration 118 left 14 rows with file_path NULL; 150 fills them.

        The fixture seeds one such row *after* the schema is built, so
        this exercises the backfill statement rather than the state of
        the live database. Without either a backfill or a fallback the
        row reads as `file_path IS NULL`, which makes the file look like
        it has no history.
        """
        from db_utils import query_all
        rows = query_all(
            "SELECT file_path, revision FROM file_history "
            " WHERE project_slug = ? AND file_id = ?",
            (SLUG, views_db['files']['ancient.py']))
        assert len(rows) == 1
        assert rows[0]['file_path'] == 'ancient.py'

    def test_an_unrecoverable_null_path_surfaces_as_null(self, views_db):
        """Honest rather than masked.

        A state row whose project_files row is already gone has a
        genuinely unknown path. It still appears in the view — its
        revision, author and hashes are all real — with file_path NULL,
        which is visible. A COALESCE cannot rescue it either; it would
        just hide that one column's absence behind the same expression
        that costs the index.
        """
        from db_utils import execute, query_all
        execute("PRAGMA foreign_keys = OFF")
        execute("UPDATE vcs_file_states SET file_path = NULL WHERE file_id = ?",
                (views_db['files']['ancient.py'],))
        execute("DELETE FROM project_files WHERE id = ?",
                (views_db['files']['ancient.py'],))

        rows = query_all(
            "SELECT file_path, revision, change_type FROM file_history "
            " WHERE project_slug = ? AND file_id = ?",
            (SLUG, views_db['files']['ancient.py']))
        assert len(rows) == 1, "the row must not vanish"
        assert rows[0]['file_path'] is None
        assert rows[0]['revision'] == 'AAAA1111'

    def test_history_survives_a_hard_deleted_project_files_row(self, views_db):
        """The reason project_slug comes from vcs_commits.

        A join through project_files for the project would drop every
        row of a hard-deleted file's history — exactly what migration
        118's denormalised file_path exists to prevent.
        """
        from db_utils import execute, query_all
        execute("PRAGMA foreign_keys = OFF")
        execute("DELETE FROM project_files WHERE id = ?",
                (views_db['files']['gone.py'],))

        rows = query_all(
            "SELECT revision, file_path, change_type FROM file_history "
            " WHERE project_slug = ? AND file_path = 'gone.py' "
            " ORDER BY observed_at", (SLUG,))
        assert len(rows) == 2, "both states must outlive the file row"
        assert [r['change_type'] for r in rows] == ['added', 'deleted']

    def test_the_view_neither_drops_nor_duplicates_rows(self, views_db):
        """A LEFT JOIN that became an inner join is the failure to catch.

        Verified against the live database too: 9,695 vcs_file_states,
        9,695 file_history, 9,695 commit_diff.
        """
        from db_utils import query_one
        n = query_one("SELECT COUNT(*) AS n FROM vcs_file_states")['n']
        assert query_one("SELECT COUNT(*) AS n FROM file_history")['n'] == n
        assert query_one("SELECT COUNT(*) AS n FROM commit_diff")['n'] == n

    def test_the_questions_the_report_wanted_are_now_queries(self, views_db):
        """Files whose only history is an add, and last-toucher by path.

        Not testing SQL for its own sake: these are the two shapes the
        report gave as examples of questions that currently need a
        command plus reading.
        """
        from db_utils import query_all
        untouched = [r['file_path'] for r in query_all(
            "SELECT file_path FROM file_history WHERE project_slug = ? "
            " GROUP BY file_path "
            "HAVING COUNT(*) = 1 AND MIN(change_type) = 'added' "
            " ORDER BY file_path", (SLUG,))]
        assert untouched == ['ancient.py']

        last = query_all(
            "SELECT file_path, MAX(observed_at) AS t, author "
            "  FROM file_history WHERE project_slug = ? "
            " GROUP BY file_path ORDER BY file_path", (SLUG,))
        assert {r['file_path'] for r in last} == {
            'ancient.py', 'gone.py', 'kept.py'}


class TestCommitDiff:

    def test_one_commit_across_files(self, views_db):
        from db_utils import query_all
        rows = query_all(
            "SELECT file_path, change_type, new_content_hash "
            "  FROM commit_diff WHERE project_slug = ? AND revision = ? "
            " ORDER BY file_path", (SLUG, 'BBBB2222'))
        assert [(r['file_path'], r['change_type']) for r in rows] == [
            ('gone.py', 'deleted'), ('kept.py', 'modified')]
        by_path = {r['file_path']: r for r in rows}
        assert by_path['gone.py']['new_content_hash'] is None
        assert by_path['kept.py']['new_content_hash'] == 'i' * 64

    def test_churn_by_file_is_one_group_by(self, views_db):
        """One of the shapes the report gave as a long-tail question."""
        from db_utils import query_all
        churn = {r['file_path']: r['n'] for r in query_all(
            "SELECT file_path, COUNT(*) AS n FROM commit_diff "
            " WHERE project_slug = ? GROUP BY file_path", (SLUG,))}
        assert churn == {'kept.py': 2, 'gone.py': 2, 'ancient.py': 1}

    def test_commit_metadata_travels_with_every_row(self, views_db):
        """Otherwise every aggregate needs a re-join to vcs_commits."""
        from db_utils import query_one
        row = query_one(
            "SELECT author, commit_message, committed_at, branch_id "
            "  FROM commit_diff WHERE revision = ? LIMIT 1", ('AAAA1111',))
        assert row['author'] == 'tester'
        assert row['commit_message'] == 'first'
        assert row['committed_at'] == '2026-01-01 00:00:00'
        assert row['branch_id'] == views_db['bid']


class TestSchemaShape:

    def test_both_views_exist_and_the_path_index_does(self, views_db):
        from db_utils import query_all
        names = {r['name'] for r in query_all(
            "SELECT name FROM sqlite_master "
            " WHERE name IN ('file_history', 'commit_diff', "
            "                'idx_vcs_file_states_path')")}
        assert names == {'file_history', 'commit_diff',
                         'idx_vcs_file_states_path'}

    def test_the_path_index_is_actually_used(self, views_db):
        """The one read these views make common is history-for-one-path.

        Without the index that is a scan of every file state ever
        recorded, and file states are never pruned.
        """
        from db_utils import query_all
        plan = " ".join(
            r['detail'] for r in query_all(
                "EXPLAIN QUERY PLAN SELECT * FROM file_history "
                " WHERE file_path = 'kept.py'"))
        assert 'idx_vcs_file_states_path' in plan, plan


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
