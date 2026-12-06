"""Conflict markers must not be committable.

A conflicted `vcs merge` sets its rows aside in vcs_working_state with
state='conflict' and the marker rendering as their content. Nothing
stopped that text from reaching a commit:

  - `stage_files` filtered on `state != 'unmodified'`, which 'conflict'
    passes, so `vcs add --all` staged the markers;
  - `vcs commit` filtered on session, not state, so it committed them;
  - the workspace-diff `templedb commit <dir>` never reads `state` at
    all, so it wrote a commit that silently excluded the conflicted file
    while recording everything else as settled;
  - `publish run` continues past a failed commit on purpose (a failed
    commit still leaves correct content to materialize) — so for this
    one failure it would have pushed '<<<<<<< ours' to a public mirror.

Unexercised in production: 0 merges and 0 conflict rows have ever
existed in the live database, which is exactly why it went unnoticed.
Every statement above was deployed code.

And `vcs merge-abandon` has said since 2026-10-16 that "`templedb vcs
reset` is the tool for that". It was not: unstage_files matches on
staged_by_session_id and a conflicted merge writes that column NULL, so
reset matched nothing and printed a success line. Nothing else cleared
the rows either. That is covered here too, because a gate with no
in-band way out is a brick rather than a guard.
"""
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / 'src'))


# ---------------------------------------------------------------------------
# Row-level: the predicate, the staging exclusion, and the way out
# ---------------------------------------------------------------------------

SLUG = 'conflict-gate-proj'


def _seed(slug=SLUG):
    """A project with one branch and two files, one of them conflicted.

    Returns (service, project_id, branch_id, paths dict).
    """
    from db_utils import execute, query_one
    from services.context import ServiceContext

    execute("INSERT INTO projects (slug, name) VALUES (?, ?)",
            (slug, 'Conflict Gate'))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']

    # is_default, not is_active: vcs_branches has no is_active column, and
    # get_current_branch falls back to the default when nothing is active.
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']

    ftid = query_one("SELECT id FROM file_types LIMIT 1")['id']
    paths = {}
    for name, state in (('clean.py', 'modified'), ('conflicted.py', 'conflict')):
        execute("INSERT INTO project_files (project_id, file_type_id, "
                "file_path, file_name, status) VALUES (?, ?, ?, ?, 'active')",
                (pid, ftid, name, name))
        fid = query_one("SELECT id FROM project_files WHERE project_id = ? "
                        "AND file_path = ?", (pid, name))['id']
        paths[name] = fid

        # The content the DB holds — "ours", untouched by a conflicted
        # merge, which is what clear_conflicts points the row back at.
        ours = f"# {name} as the database holds it\n"
        ours_hash = __import__('hashlib').sha256(ours.encode()).hexdigest()
        # content_type as well as the hash: it is NOT NULL, and with
        # `INSERT OR IGNORE` a missing NOT NULL column is silently
        # skipped rather than raised — so the blob never landed and the
        # failure surfaced one statement later as a FOREIGN KEY error on
        # file_contents.content_hash.
        execute("INSERT OR IGNORE INTO content_blobs (hash_sha256, "
                "content_text, content_type, file_size_bytes) "
                "VALUES (?, ?, 'text', ?)",
                (ours_hash, ours, len(ours.encode())))
        execute("INSERT INTO file_contents (file_id, content_hash, "
                "file_size_bytes, line_count, is_current, version) "
                "VALUES (?, ?, ?, 1, 1, 1)",
                (fid, ours_hash, len(ours.encode())))

        content = ("<<<<<<< ours\na\n=======\nb\n>>>>>>> theirs\n"
                   if state == 'conflict' else ours)
        execute("INSERT INTO vcs_working_state (project_id, branch_id, "
                "file_id, content_text, content_hash, state) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (pid, bid, fid, content,
                 None if state == 'conflict' else ours_hash, state))

    return ServiceContext().get_vcs_service(), pid, bid, paths


@pytest.fixture
def seeded(_schema_db, tmp_path):
    """A private copy of the migrated schema, seeded, per test.

    A copy rather than `bootstrap_schema` directly. That fixture hands
    out the session-scoped schema file, which these tests cannot share:
    rows outlive the test that wrote them, so UNIQUE(slug) bites, and
    staging opens a session and writes a deploy_stage_run — enough
    concurrent handles on one file that the second test in the class hit
    "database is locked" and the retry backoff turned a 2-second run
    into 212 seconds. Copying is ~1ms and makes the isolation
    structural.
    """
    import shutil
    import db_utils

    dst = str(tmp_path / 'conflict-gate.sqlite')
    shutil.copy(_schema_db, dst)

    prev_env = os.environ.get('TEMPLEDB_PATH')
    prev_path = getattr(db_utils, 'DB_PATH', None)
    os.environ['TEMPLEDB_PATH'] = dst
    db_utils.close_connection()
    db_utils.DB_PATH = dst
    try:
        # Not wrapped in a skip-on-OperationalError: an unexpected
        # schema error here is this file's own bug, and a skip turns
        # eight silent failures into eight silent passes. That is
        # exactly what hid `is_active` not existing on vcs_branches.
        yield _seed()
    finally:
        db_utils.close_connection()
        # Restore rather than pop: with TEMPLEDB_PATH absent,
        # config._get_db_path() resolves to the user's real database.
        if prev_path is not None:
            db_utils.DB_PATH = prev_path
        if prev_env is not None:
            os.environ['TEMPLEDB_PATH'] = prev_env
        else:
            os.environ.pop('TEMPLEDB_PATH', None)


class TestRowLevel:

    @pytest.fixture(autouse=True)
    def _bind(self, seeded):
        self.svc, self.pid, self.bid, self.paths = seeded
        self.slug = SLUG

    def _stage(self, **kw):
        # _refresh_ws_row_from_disk re-hashes from the operational
        # checkout, which this project does not have. Stubbed so the
        # test is about the staging predicate and nothing else; the
        # UPDATE that stages is independent of what refresh returns.
        with mock.patch.object(type(self.svc), '_refresh_ws_row_from_disk',
                               return_value=None):
            return self.svc.stage_files(self.slug, **kw)

    def test_unresolved_conflicts_names_only_the_conflicted_path(self):
        assert self.svc.unresolved_conflicts(self.pid, self.bid) == \
            ['conflicted.py']

    def test_stage_all_leaves_the_conflict_unstaged(self):
        """`vcs add --all` must not sweep marker text into the stage."""
        self._stage(stage_all=True)

        from db_utils import query_all
        staged = {r['file_path'] for r in query_all("""
            SELECT pf.file_path FROM vcs_working_state ws
              JOIN project_files pf ON pf.id = ws.file_id
             WHERE ws.project_id = ? AND ws.staged_by_session_id IS NOT NULL
        """, (self.pid,))}
        assert staged == {'clean.py'}

    def test_naming_the_conflicted_path_explicitly_is_still_refused(self):
        """Naming it does not make marker text committable.

        Honouring the explicit request would only move the refusal to the
        commit, which is a worse interface than refusing where the user
        asked.
        """
        assert self._stage(file_patterns=['conflicted.py']) == 0

        from db_utils import query_one
        row = query_one("""
            SELECT ws.staged_by_session_id AS sid FROM vcs_working_state ws
             WHERE ws.file_id = ?
        """, (self.paths['conflicted.py'],))
        assert row['sid'] is None

    def test_clear_conflicts_keeps_what_the_database_holds(self):
        """Degenerate `--take ours`: drop the markers, keep ours.

        The marker text is nobody's content. file_contents still holds
        ours, because a conflicted merge writes no merged content
        anywhere — so pointing the row back at the current hash is the
        one resolution expressible before `vcs resolve` exists.
        """
        assert self.svc.clear_conflicts(self.slug, clear_all=True) == \
            ['conflicted.py']

        from db_utils import query_one
        row = query_one("""
            SELECT ws.state, ws.content_text, ws.content_hash,
                   fc.content_hash AS current_hash
              FROM vcs_working_state ws
              JOIN file_contents fc ON fc.file_id = ws.file_id
                                   AND fc.is_current = 1
             WHERE ws.file_id = ?
        """, (self.paths['conflicted.py'],))
        assert row['state'] != 'conflict'
        assert row['content_text'] is None, \
            "marker text must not survive the clear"
        assert row['content_hash'] == row['current_hash']

        assert self.svc.unresolved_conflicts(self.pid, self.bid) == []

    def test_clear_conflicts_is_idempotent(self):
        self.svc.clear_conflicts(self.slug, clear_all=True)
        assert self.svc.clear_conflicts(self.slug, clear_all=True) == []

    def test_clear_conflicts_without_all_and_without_paths_clears_nothing(self):
        """The empty-pattern case must not degenerate into --all."""
        assert self.svc.clear_conflicts(self.slug) == []
        assert self.svc.unresolved_conflicts(self.pid, self.bid) == \
            ['conflicted.py']

    def test_clear_conflicts_honours_a_path_filter(self):
        assert self.svc.clear_conflicts(
            self.slug, file_patterns=['clean.py']) == [], \
            "a non-conflicted path has nothing to clear"
        assert self.svc.unresolved_conflicts(self.pid, self.bid) == \
            ['conflicted.py']

    def test_status_names_the_conflict(self):
        """A refusal naming a file that status does not mention is
        undiagnosable.

        `modified` tests state == 'modified' and `untracked` tests
        'added', so a conflict row fell through all three buckets and
        `vcs status` simply did not mention it.
        """
        status = self.svc.get_status(self.slug)
        assert status['conflicts'] == ['conflicted.py']
        assert 'conflicted.py' not in status['modified']
        assert 'conflicted.py' not in status['untracked']

    def test_status_stops_calling_a_conflicted_project_clean(self):
        """The only pending state being a conflict must not read clean.

        The human renderer returns early on `clean`, so the conflict
        block would be unreachable in exactly the case it exists for.
        """
        self.svc.clear_conflicts(self.slug, clear_all=True)
        from db_utils import execute
        execute("UPDATE vcs_working_state SET state = 'unmodified'")
        execute("UPDATE vcs_working_state SET state = 'conflict' "
                "WHERE file_id = ?", (self.paths['conflicted.py'],))

        status = self.svc.get_status(self.slug)
        assert status['modified'] == []
        assert status['untracked'] == []
        assert status['staged'] == []
        assert status['conflicts'] == ['conflicted.py'], \
            "the one thing left is the one thing status must show"

    def test_staging_after_clearing_picks_the_file_up(self):
        """The way out has to actually lead somewhere."""
        self.svc.clear_conflicts(self.slug, clear_all=True)
        self._stage(stage_all=True)

        from db_utils import query_all
        staged = {r['file_path'] for r in query_all("""
            SELECT pf.file_path FROM vcs_working_state ws
              JOIN project_files pf ON pf.id = ws.file_id
             WHERE ws.project_id = ? AND ws.staged_by_session_id IS NOT NULL
        """, (self.pid,))}
        assert 'conflicted.py' in staged
        assert self.svc.unresolved_conflicts(self.pid, self.bid) == []


# ---------------------------------------------------------------------------
# The message
# ---------------------------------------------------------------------------

class TestRefusalMessage(unittest.TestCase):
    """One spelling for three paths.

    Each commit path has its own renderer for everything else, and three
    near-identical conflict messages is how two of them drift.
    """

    def test_names_the_files_the_count_and_both_ways_out(self):
        from services.vcs_service import format_conflict_refusal
        text = "\n".join(format_conflict_refusal('myproj', ['a.py', 'b.py']))
        self.assertIn('2 file(s)', text)
        self.assertIn('a.py', text)
        self.assertIn('b.py', text)
        self.assertIn('templedb vcs reset myproj --all', text)
        self.assertIn('--allow-conflicts', text)

    def test_long_lists_are_elided_rather_than_dumped(self):
        from services.vcs_service import format_conflict_refusal
        text = "\n".join(
            format_conflict_refusal('p', [f'f{i}.py' for i in range(25)]))
        self.assertIn('... and 15 more', text)


# ---------------------------------------------------------------------------
# The gate, in each of the three commit paths
# ---------------------------------------------------------------------------

class _FakeService:
    """Answers the gate's one question and records that it was asked."""

    def __init__(self, conflicts):
        self.conflicts = conflicts
        self.asked = []

    def get_current_branch(self, project_id):
        return {'id': 7, 'branch_name': 'main'}

    def unresolved_conflicts(self, project_id, branch_id):
        self.asked.append((project_id, branch_id))
        return list(self.conflicts)


class _Args:
    def __init__(self, **kw):
        self.allow_conflicts = False
        for k, v in kw.items():
            setattr(self, k, v)


class TestVcsCommitGate(unittest.TestCase):
    """`templedb vcs commit -p <slug>`."""

    def _cmd(self, conflicts):
        from cli.commands.vcs import VCSCommands
        cmd = object.__new__(VCSCommands)
        cmd.service = _FakeService(conflicts)
        cmd.vcs_repo = mock.Mock()
        cmd.vcs_repo.get_active_branch.return_value = {'id': 7}
        cmd.last_outcome = None
        cmd._apply_session_override = lambda args: None
        cmd._resolve_message = lambda args: 'msg'
        return cmd

    def _run(self, cmd, **argkw):
        args = _Args(project='p', branch=None, amend=False, **argkw)
        with mock.patch('cli.commands.vcs.fuzzy_match_project',
                        return_value={'id': 1, 'slug': 'p'}), \
             mock.patch('cli.commands.vcs._has_write_tree',
                        return_value=True):
            return cmd.commit(args)

    def test_refuses_while_a_conflict_row_exists(self):
        cmd = self._cmd(['src/foo.py'])
        self.assertEqual(self._run(cmd), 1)
        self.assertEqual(cmd.last_outcome, 'conflicts',
                         "publish reads last_outcome; 'error' would not "
                         "distinguish this from a broken commit")

    def test_refuses_before_opening_a_stage_run(self):
        """Nothing was attempted, so nothing should need explaining.

        A deploy_stage_runs row for a commit that never started is a
        record of an event that did not happen.
        """
        cmd = self._cmd(['src/foo.py'])
        with mock.patch('services.deploy_stage.record_start') as start:
            self._run(cmd)
        start.assert_not_called()

    def test_allow_conflicts_gets_past_the_gate(self):
        """The escape hatch has to work, or the gate is a brick.

        Exit code is not asserted: past the gate this hits the real
        staging query, which these seams do not stand up. What matters
        is that the refusal is not what stopped it.
        """
        cmd = self._cmd(['src/foo.py'])
        try:
            self._run(cmd, allow_conflicts=True)
        except Exception:
            pass
        self.assertNotEqual(cmd.last_outcome, 'conflicts')

    def test_a_clean_working_set_is_not_refused(self):
        cmd = self._cmd([])
        try:
            self._run(cmd)
        except Exception:
            pass
        self.assertNotEqual(cmd.last_outcome, 'conflicts')

    def test_the_gate_is_branch_wide_not_session_scoped(self):
        """A conflict is a property of the branch's working set.

        The session that merged is routinely not the session that
        commits next, so scoping this to the caller's session would let
        the next agent commit the previous one's markers.
        """
        cmd = self._cmd(['src/foo.py'])
        self._run(cmd)
        self.assertEqual(cmd.service.asked, [(1, 7)])


class TestWorkspaceCommitGate(unittest.TestCase):
    """`templedb commit <slug> <dir>` — the workspace diff.

    This path never reads vcs_working_state.state, so a conflicted merge
    is invisible to it. Without the gate it writes a commit that excludes
    the conflicted file and records everything else as settled.
    """

    def _run(self, conflicts, tmpdir, **argkw):
        from cli.commands.commit import CommitCommand
        cmd = object.__new__(CommitCommand)
        cmd.project_repo = mock.Mock()
        cmd.project_repo.get_by_slug.return_value = {'id': 1, 'slug': 'p'}
        svc = _FakeService(conflicts)
        ctx = mock.Mock()
        ctx.get_vcs_service.return_value = svc
        cmd._get_service_context = lambda: ctx
        # Returning an empty change set rather than raising: commit()
        # wraps its body in try/except and logs, so an exception raised
        # here would be swallowed and the test could not tell "refused"
        # from "scanned and then failed". The call record is the signal.
        cmd._scan_changes = mock.Mock(
            return_value={'added': [], 'modified': [], 'deleted': []})

        args = _Args(project_slug='p', workspace_dir=str(tmpdir),
                     message='m', message_file=None, **argkw)
        with mock.patch('cli.commit_message.resolve_message',
                        return_value='m'):
            return cmd.commit(args), svc, cmd._scan_changes

    def test_refuses_before_scanning_the_workspace(self):
        """Before the scan, not after: the scan is the expensive part and
        its result cannot change the answer."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            rc, svc, scan = self._run(['src/foo.py'], tmp)
        self.assertEqual(rc, 1)
        self.assertEqual(svc.asked, [(1, 7)])
        scan.assert_not_called()

    def test_allow_conflicts_reaches_the_scan(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            rc, svc, scan = self._run(['src/foo.py'], tmp,
                                      allow_conflicts=True)
        scan.assert_called_once()
        self.assertEqual(svc.asked, [],
                         "with the flag set, the gate should not even ask")

    def test_a_clean_working_set_reaches_the_scan(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            rc, svc, scan = self._run([], tmp)
        scan.assert_called_once()


class TestPublishGate(unittest.TestCase):
    """`publish run` — the only place the refusal must be fatal up front.

    Every other failure in publish is survivable because materialize
    reads the DB and the DB holds the right content. Here the DB holds
    the marker text, so continuing past a refused commit writes
    '<<<<<<< ours' into the checkout and pushes it to a public mirror.
    """

    def _run(self, conflicts, **argkw):
        from cli.commands.publish import PublishCommands
        cmd = object.__new__(PublishCommands)

        conn = mock.Mock()
        conn.execute.return_value.fetchone.return_value = {
            'id': 1, 'slug': 'p'}
        svc = _FakeService(conflicts)
        ctx = mock.Mock()
        ctx.get_vcs_service.return_value = svc

        argkw.setdefault('pin_input', None)
        args = _Args(project='p', message='m', message_file=None, **argkw)
        with mock.patch('db_utils.get_connection', return_value=conn), \
             mock.patch('services.context.ServiceContext', return_value=ctx), \
             mock.patch.object(PublishCommands, '_pin_flake_inputs',
                               create=True) as pin:
            return cmd.publish(args), svc, pin

    def test_refuses_without_committing_materializing_or_pushing(self):
        rc, svc, pin = self._run(['src/foo.py'])
        self.assertEqual(rc, 1)
        self.assertEqual(svc.asked, [(1, 7)])

    def test_refuses_ahead_of_the_pin_step(self):
        """--pin-input runs before the commit; it must not run either.

        A pin that landed and then went unpublished leaves flake.nix in
        the DB pointing at a rev the mirror does not have.
        """
        rc, svc, pin = self._run(['src/foo.py'], pin_input=['templedb'])
        self.assertEqual(rc, 1)
        pin.assert_not_called()


if __name__ == '__main__':
    unittest.main()
