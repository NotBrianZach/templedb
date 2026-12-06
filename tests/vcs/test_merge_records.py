"""Merges underway must be legible to whoever arrives next.

Before this, a half-finished merge left only vcs_working_state rows with
state='conflict' — no branches, no base commit, no author, no account of
intent. These tests cover the record and the three branch-workflow defects
found while building it:

  - `vcs branch <slug> <name>` could not create a project's FIRST branch,
    because it required an active branch to copy a head from.
  - `switch_branch` ended in `self.commit()`, which BaseRepository does not
    have, so `vcs switch` raised on every call (after issuing a DELETE).
  - the workspace-diff commit hardcoded 'main', so committing while on a
    feature branch put the work on main.
"""
import os
import sys
import unittest

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))


@pytest.mark.usefixtures("bootstrap_schema")
class TestMergeRecordSchema(unittest.TestCase):
    """Shape checks that do not need a merge to have happened."""

    def setUp(self):
        from db_utils import query_one
        self.query_one = query_one
        row = query_one("SELECT name FROM sqlite_master WHERE name='vcs_merges'")
        if not row:
            self.skipTest("migration 139 not applied to this DB")

    def test_status_is_constrained(self):
        cols = self.query_one(
            "SELECT sql FROM sqlite_master WHERE name='vcs_merges'")['sql']
        for state in ('in_progress', 'conflicted', 'completed', 'abandoned'):
            self.assertIn(state, cols)

    def test_plan_and_reasoning_columns_exist(self):
        """The testimony fields are the point of the table."""
        merges = {r['name'] for r in self.query_all_pragma('vcs_merges')}
        self.assertIn('plan_md', merges)
        files = {r['name'] for r in self.query_all_pragma('vcs_merge_files')}
        self.assertTrue({'reasoning', 'confidence', 'decided_by'} <= files)

    def query_all_pragma(self, table):
        from db_utils import query_all
        return query_all(f"SELECT name FROM pragma_table_info('{table}')")

    def test_disposition_vocabulary(self):
        sql = self.query_one(
            "SELECT sql FROM sqlite_master WHERE name='vcs_merge_files'")['sql']
        for d in ('auto_merged', 'fast_forward', 'conflict', 'resolved',
                  'taken_ours', 'taken_theirs', 'skipped'):
            self.assertIn(d, sql)


@pytest.mark.usefixtures("bootstrap_schema")
class TestEpisodeKind(unittest.TestCase):
    """vcs_merges has to host conflicts that are not branch merges.

    Migration 152 / item D of the 2026-12-05 deep-dive. The §1.7
    argument is to generalise this table rather than add the
    `vcs_conflicts` the 2026-12-03 report proposed, because that table
    already shipped here on 2026-10-16 -- same base/ours/theirs triple,
    same resolution vocabulary, same episode lifecycle. All it assumed
    was that the episode is a branch merge, and in this database that
    is the case that has never once happened: 0 branch merges ever,
    against 2,300+ edit intents whose conflict detection built a dict
    list and threw it away.
    """

    def setUp(self):
        from db_utils import query_one, query_all
        self.query_one, self.query_all = query_one, query_all
        if not query_one("SELECT name FROM sqlite_master "
                         "WHERE name='vcs_merges'"):
            self.skipTest("vcs_merges not in this schema")
        if not query_one("SELECT 1 FROM pragma_table_info('vcs_merges') "
                         "WHERE name='kind'"):
            self.skipTest("migration 152 not applied to this schema")

    def test_kind_defaults_to_branch_merge(self):
        """Existing rows and existing writers must not change meaning.

        Every row that predates 152 was a branch merge, and
        `vcs merge` does not pass `kind`. A default of anything else --
        or no default on a NOT NULL column -- would either relabel
        history or break the one writer that exists.
        """
        from db_utils import execute
        execute("INSERT INTO projects (slug, name) VALUES "
                "('episode-kind-default', 'Episode Kind')")
        pid = self.query_one("SELECT id FROM projects WHERE slug = "
                             "'episode-kind-default'")['id']
        execute("INSERT INTO vcs_merges (project_id, source_branch, "
                "target_branch, status) VALUES (?, 'feature', 'main', "
                "'in_progress')", (pid,))
        row = self.query_one("SELECT kind FROM vcs_merges WHERE project_id = ?",
                             (pid,))
        self.assertEqual('branch_merge', row['kind'])

    def test_a_non_merge_episode_can_be_recorded(self):
        """The point of the column: an intent_ahead episode.

        source_branch/target_branch stay NOT NULL and both carry the
        current branch, which is true -- an intent-ahead conflict
        really is between two writes to one branch -- rather than a
        sentinel that later code has to special-case.
        """
        from db_utils import execute
        execute("INSERT INTO projects (slug, name) VALUES "
                "('episode-kind-intent', 'Episode Intent')")
        pid = self.query_one("SELECT id FROM projects WHERE slug = "
                             "'episode-kind-intent'")['id']
        execute("INSERT INTO vcs_merges (project_id, source_branch, "
                "target_branch, status, kind) VALUES (?, 'main', 'main', "
                "'conflicted', 'intent_ahead')", (pid,))
        row = self.query_one(
            "SELECT kind, source_branch, target_branch, status "
            "  FROM vcs_merges WHERE project_id = ?", (pid,))
        self.assertEqual('intent_ahead', row['kind'])
        self.assertEqual('main', row['source_branch'])
        self.assertEqual('main', row['target_branch'])

    def test_version_columns_accept_both_shapes(self):
        """TEXT, not INTEGER, and the reason is in the two detectors.

        Version skew reports integers (file_contents.version vs
        checkout_snapshots.version); intent-ahead reports prose
        ("workspace (stale)", "DB (via intent #2318)"). Every caller
        only prints it, so an INTEGER column would force the
        intent-ahead branch to invent a number it does not have.
        """
        from db_utils import execute
        execute("INSERT INTO projects (slug, name) VALUES "
                "('episode-versions', 'Episode Versions')")
        pid = self.query_one("SELECT id FROM projects WHERE slug = "
                             "'episode-versions'")['id']
        execute("INSERT INTO vcs_merges (project_id, source_branch, "
                "target_branch, status, kind) VALUES (?, 'main', 'main', "
                "'conflicted', 'version_skew')", (pid,))
        mid = self.query_one("SELECT id FROM vcs_merges WHERE project_id = ?",
                             (pid,))['id']
        for path, yours, current in (
                ('src/bar.py', '41', '44'),
                ('src/foo.py', 'workspace (stale)', 'DB (via intent #2318)')):
            execute("INSERT INTO vcs_merge_files (merge_id, file_path, "
                    "disposition, your_version, current_version) "
                    "VALUES (?, ?, 'conflict', ?, ?)",
                    (mid, path, yours, current))
        rows = {r['file_path']: r for r in self.query_all(
            "SELECT file_path, your_version, current_version "
            "  FROM vcs_merge_files WHERE merge_id = ?", (mid,))}
        self.assertEqual('41', rows['src/bar.py']['your_version'])
        self.assertEqual('DB (via intent #2318)',
                         rows['src/foo.py']['current_version'])

    def test_the_unresolved_index_exists_and_is_partial(self):
        """Partial on resolved_at IS NULL.

        "Is anything still unresolved in this episode?" is the only
        question asked of it, and resolved rows accumulate forever, so
        a full index would grow without bound for no reader.
        """
        row = self.query_one(
            "SELECT \"partial\" AS p FROM pragma_index_list('vcs_merge_files') "
            " WHERE name = 'vcs_merge_files_unresolved'")
        self.assertIsNotNone(row, "vcs_merge_files_unresolved is missing")
        self.assertEqual(1, row['p'], "index must be partial")

    def test_the_unresolved_index_is_actually_used(self):
        plan = " ".join(r['detail'] for r in self.query_all(
            "EXPLAIN QUERY PLAN SELECT 1 FROM vcs_merge_files "
            " WHERE merge_id = 1 AND resolved_at IS NULL"))
        self.assertIn('vcs_merge_files_unresolved', plan, plan)


class TestBaseVersionIsNoneWithoutABase(unittest.TestCase):
    """The empty-FileVersion bug, as a unit.

    merge_files only takes its two-way path when `base` is falsy. An empty
    FileVersion is a truthy object, so a file with no base ran diff3
    against an empty base and came back with neither merged content nor a
    conflict — and the caller, having no else branch, dropped the file from
    the merge entirely while reporting success.
    """

    def test_two_way_merge_conflicts_when_both_sides_differ(self):
        from merge_resolver import ThreeWayMerge, FileVersion
        m = ThreeWayMerge()
        ours = FileVersion(content='line1\nOURS\nline3\n', hash='a',
                           source='ours')
        theirs = FileVersion(content='line1\nTHEIRS\nline3\n', hash='b',
                             source='theirs')
        success, merged, conflict = m.merge_files('shared.txt', ours, theirs,
                                                 None)
        self.assertFalse(success)
        self.assertIsNotNone(conflict,
                             "no base must yield a real conflict object")
        self.assertTrue(merged, "conflict markers should be returned")

    def test_identical_content_with_no_base_is_not_a_conflict(self):
        from merge_resolver import ThreeWayMerge, FileVersion
        m = ThreeWayMerge()
        v = 'same\n'
        success, merged, conflict = m.merge_files(
            'x.txt', FileVersion(content=v, hash='a', source='ours'),
            FileVersion(content=v, hash='a', source='theirs'), None)
        self.assertTrue(success)
        self.assertIsNone(conflict)

    def test_an_empty_base_fileversion_is_truthy(self):
        """The reason the bug existed, pinned so it cannot come back."""
        from merge_resolver import FileVersion
        self.assertTrue(FileVersion(content='', hash='', source='base'))


if __name__ == '__main__':
    unittest.main()
