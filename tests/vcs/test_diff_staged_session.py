"""`vcs diff --staged` has to be scopeable to one session.

Staging is session-scoped and only `commit` ever separates the sessions
again: `_diff_staged` selected every row with `staged_by_session_id IS
NOT NULL` and printed them as one undifferentiated change set. On a host
running an agent fleet that is routinely several sessions' work at once
(24 active sessions on 2026-12-02), so the one command you would reach
for to review what an agent staged showed you everyone's.

`vcs status` already had `--session`/`--all` for exactly this, which is
what made the gap easy to miss -- you can see *which* files a session
staged and then have no way to read *what* it changed.

Seam note: VCSCommands.__init__ builds a full ServiceContext, so these
construct the object without it and inject a recording repo. The two
things under test -- the SQL predicate and the strict (never-creating)
session resolution -- both sit above the service layer, so there is
nothing a real context would add here but setup cost.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent.parent / 'src'))

from cli.commands.vcs import VCSCommands
from error_handler import ResourceNotFoundError


class _RecordingRepo:
    """Captures the staged-files query and serves canned rows."""

    def __init__(self, rows=None, sessions=None):
        self.rows = rows if rows is not None else []
        self.sessions = sessions if sessions is not None else {}
        self.queries = []

    def get_active_branch(self, project_id):
        return {'id': 7, 'name': 'master'}

    def query_all(self, sql, params=()):
        self.queries.append((sql, params))
        return self.rows

    def query_one(self, sql, params=()):
        # Stands in for _resolve_session_strict's lookup.
        key = params[0] if params else None
        return self.sessions.get(key)


def _cmd(rows=None, sessions=None):
    cmd = object.__new__(VCSCommands)
    cmd.vcs_repo = _RecordingRepo(rows=rows, sessions=sessions)
    return cmd


class _Args:
    def __init__(self, **kw):
        self.session = None
        self.side_by_side = False
        self.no_color = True
        self.staged = True
        for k, v in kw.items():
            setattr(self, k, v)


PROJECT = {'id': 1, 'slug': 'templedb'}


def _staged_row(path, session_id, session_name, state='added'):
    return {
        'file_id': hash(path) % 1000,
        'state': state,
        'staged_hash': 'a' * 64,
        'staged_by_session_id': session_id,
        'file_path': path,
        'current_hash': 'a' * 64,
        'session_name': session_name,
    }


class TestSessionScoping(unittest.TestCase):

    def test_session_adds_a_predicate_and_binds_the_id(self):
        cmd = _cmd(sessions={'agent-x': {'id': 42}})
        args = _Args(session='agent-x')

        cmd._diff_staged(PROJECT, args)

        sql, params = cmd.vcs_repo.queries[0]
        self.assertIn('ws.staged_by_session_id = ?', sql)
        self.assertEqual(params, (1, 7, 42))

    def test_no_session_leaves_the_query_unscoped(self):
        cmd = _cmd()
        cmd._diff_staged(PROJECT, _Args())

        sql, params = cmd.vcs_repo.queries[0]
        self.assertNotIn('ws.staged_by_session_id = ?', sql)
        self.assertEqual(params, (1, 7))

    def test_unknown_session_name_raises_rather_than_opening_one(self):
        """A read must never create a session.

        Otherwise a typo reports "No staged changes" about a session that
        has existed for a millisecond -- the same reason `vcs status`
        passes allow_create=False.
        """
        cmd = _cmd(sessions={})
        with self.assertRaises(ResourceNotFoundError):
            cmd._diff_staged(PROJECT, _Args(session='agetn-x'))
        self.assertEqual(cmd.vcs_repo.queries, [],
                         "must not query staged files after failing to "
                         "resolve the session")

    def test_numeric_session_id_resolves(self):
        cmd = _cmd(sessions={42: {'id': 42}})
        cmd._diff_staged(PROJECT, _Args(session='42'))
        self.assertEqual(cmd.vcs_repo.queries[0][1], (1, 7, 42))


class TestOutput(unittest.TestCase):

    def _run(self, cmd, args):
        with mock.patch.object(VCSCommands, '_get_content_by_hash',
                               return_value=('line\n', None)), \
             mock.patch('sys.stdout') as out:
            cmd._diff_staged(PROJECT, args)
        return "".join(str(c.args[0]) for c in out.write.call_args_list
                       if c.args)

    def test_multi_session_stage_is_called_out(self):
        rows = [_staged_row('a.py', 10, 'agent-a'),
                _staged_row('b.py', 11, 'agent-b')]
        text = self._run(_cmd(rows=rows), _Args())
        self.assertIn('2 sessions', text)
        # Each hunk names its owner, so a blend cannot read as one change.
        self.assertIn('agent-a', text)
        self.assertIn('agent-b', text)

    def test_single_session_stage_has_no_warning(self):
        rows = [_staged_row('a.py', 10, 'agent-a'),
                _staged_row('b.py', 10, 'agent-a')]
        text = self._run(_cmd(rows=rows), _Args())
        self.assertNotIn('sessions.', text)
        self.assertNotIn('pass --session', text)

    def test_empty_scoped_result_points_at_the_unscoped_view(self):
        """"No staged changes" under --session would be misread as
        "nothing is staged here" when another session holds work."""
        cmd = _cmd(rows=[], sessions={'agent-x': {'id': 42}})
        text = self._run(cmd, _Args(session='agent-x'))
        self.assertIn('agent-x', text)
        self.assertIn('Other sessions', text)


class TestStagedSideIsTheStagedContent(unittest.TestCase):
    """The "(staged)" side must render vcs_working_state.content_hash.

    It read file_contents' is_current row instead, which is a different
    snapshot the moment anything rewrites the file after staging. Session
    1635 (2026-12-01) staged b3503f833cf9 at 14:11; by 18:16 current was
    7696318fe123, ~8KB larger and byte-identical to HEAD. `vcs diff
    --staged` therefore printed "No differences" about a row whose
    staged content differed from HEAD -- the worst possible answer from
    the one command you would use to review an agent's work.
    """

    def _staged_hash_passed_for(self, state):
        row = _staged_row('a.py', 10, 'agent-a', state=state)
        row['staged_hash'] = 'b350' + '0' * 60
        row['current_hash'] = '7696' + '0' * 60
        cmd = _cmd(rows=[row])
        seen = []

        def fake_get(h):
            seen.append(h)
            return ('content\n', None)

        with mock.patch.object(VCSCommands, '_get_content_by_hash',
                               side_effect=fake_get), \
             mock.patch.object(VCSCommands, '_get_last_committed_content',
                               return_value='old\n'), \
             mock.patch.object(VCSCommands, '_display_diff'), \
             mock.patch('sys.stdout'):
            cmd._diff_staged(PROJECT, _Args())
        return seen

    def test_modified_renders_the_staged_hash(self):
        seen = self._staged_hash_passed_for('modified')
        self.assertIn('b350' + '0' * 60, seen)
        self.assertNotIn('7696' + '0' * 60, seen)

    def test_added_renders_the_staged_hash(self):
        """Already correct — pinned so the two branches stay agreed."""
        seen = self._staged_hash_passed_for('added')
        self.assertIn('b350' + '0' * 60, seen)

    def test_falls_back_to_current_when_nothing_staged(self):
        row = _staged_row('a.py', 10, 'agent-a', state='modified')
        row['staged_hash'] = None
        row['current_hash'] = '7696' + '0' * 60
        cmd = _cmd(rows=[row])
        seen = []
        with mock.patch.object(VCSCommands, '_get_content_by_hash',
                               side_effect=lambda h: (seen.append(h),
                                                      ('c\n', None))[1]), \
             mock.patch.object(VCSCommands, '_get_last_committed_content',
                               return_value='old\n'), \
             mock.patch.object(VCSCommands, '_display_diff'), \
             mock.patch('sys.stdout'):
            cmd._diff_staged(PROJECT, _Args())
        self.assertEqual(seen, ['7696' + '0' * 60])


class TestFlagGuard(unittest.TestCase):

    def test_session_without_staged_is_refused(self):
        """--session reads like it would scope a commit-range diff too; a
        silent no-op there would have you believing you reviewed one
        session's work."""
        cmd = object.__new__(VCSCommands)
        args = _Args(staged=False, session='agent-x', file=None,
                     commit1=None, commit2=None, project='templedb')
        with mock.patch('cli.commands.vcs.fuzzy_match_project',
                        return_value=PROJECT):
            self.assertEqual(cmd.diff(args), 1)


if __name__ == '__main__':
    unittest.main()
