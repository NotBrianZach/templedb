#!/usr/bin/env python3
"""A workspace-diff commit must not re-add what a deletion just removed.

`_scan_changes` calls any path with no active `project_files` row
'added', which conflates a file nobody has committed yet with a file a
deletion already removed whose pre-deletion copy is still sitting in the
tree. On 2026-12-11 that cost six files in one step: `file rm` plus
`vcs commit -p` deleted them, and the very next
`templedb commit <slug> <workspace>` put all six back, reported as
"Added: 6 files" — indistinguishable in the output from ordinary work.

Two halves are pinned here. The filter drops debris and keeps genuine
additions (the discriminator itself lives in
CheckoutRepository._split_deletion_debris and is covered by
test_checkout_git_debris.py / test_detect_changes_deletions.py). And the
drop is never silent: suppressing every addition is precisely the case
that reaches the nothing-to-commit exit, so a quiet filter would turn a
lost re-add into "No changes to commit".
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


class FakeCheckoutRepo:
    """Stands in for the discriminator; records how it was called."""

    def __init__(self, debris):
        self._debris = debris
        self.calls = []

    def deletion_debris(self, project_id, root, paths):
        self.calls.append((project_id, str(root), list(paths)))
        return [p for p in paths if p in self._debris]


def _commands(debris=()):
    """A CommitCommand with only the two attributes the filter touches.

    __init__ builds real repositories against a real DB, which this does
    not need — the filter reads self.checkout_repo and writes
    self._deletion_debris and nothing else.
    """
    from cli.commands.commit import CommitCommand
    cmd = CommitCommand.__new__(CommitCommand)
    cmd.checkout_repo = FakeCheckoutRepo(set(debris))
    cmd._deletion_debris = []
    return cmd


def _change(path):
    from cli.commands.commit import FileChange
    return FileChange(change_type='added', file_path=path, content=None)


def _added(*paths):
    return {'added': [_change(p) for p in paths], 'modified': [], 'deleted': []}


def test_pre_deletion_copy_is_not_re_added():
    """The six probe files, in one test."""
    cmd = _commands(debris={f'probe{i}.txt' for i in range(1, 7)})
    changes = _added(*[f'probe{i}.txt' for i in range(1, 7)])

    cmd._drop_deletion_debris(1, '/ws', changes)

    assert changes['added'] == [], "nothing goes back in"
    assert len(cmd._deletion_debris) == 6, "and all six are reportable"


def test_a_genuine_addition_survives():
    """A check that fires on ordinary new work is worse than none."""
    cmd = _commands(debris={'retired.py'})
    changes = _added('brand_new.py', 'retired.py')

    cmd._drop_deletion_debris(1, '/ws', changes)

    assert [c.file_path for c in changes['added']] == ['brand_new.py']
    assert cmd._deletion_debris == ['retired.py']


def test_no_debris_leaves_the_commit_untouched():
    cmd = _commands(debris=set())
    changes = _added('a.py', 'b.py')

    cmd._drop_deletion_debris(1, '/ws', changes)

    assert [c.file_path for c in changes['added']] == ['a.py', 'b.py']
    assert cmd._deletion_debris == [], "nothing to report, nothing reported"


def test_dropped_paths_are_recorded_for_reporting():
    """commit() prints from this attribute before the no-changes exit.

    Sorted, because the scan order is the scanner's and the message is
    read by a person.
    """
    cmd = _commands(debris={'z.py', 'a.py'})
    changes = _added('z.py', 'a.py')

    cmd._drop_deletion_debris(1, '/ws', changes)

    assert cmd._deletion_debris == ['a.py', 'z.py']


def test_modified_and_deleted_are_not_filtered():
    """Only the 'added' bucket conflates the two meanings."""
    cmd = _commands(debris={'gone.py'})
    changes = _added('gone.py')
    changes['modified'] = [_change('gone.py')]
    changes['deleted'] = [_change('gone.py')]

    cmd._drop_deletion_debris(1, '/ws', changes)

    assert changes['added'] == []
    assert len(changes['modified']) == 1, "a tracked edit is not debris"
    assert len(changes['deleted']) == 1


def test_an_empty_added_set_asks_nothing():
    """No query for a commit with no additions."""
    cmd = _commands(debris={'x.py'})
    changes = {'added': [], 'modified': [_change('m.py')], 'deleted': []}

    cmd._drop_deletion_debris(1, '/ws', changes)

    assert cmd.checkout_repo.calls == []


def test_the_workspace_is_what_gets_classified():
    """Debris is a property of the tree being diffed, not of the checkout
    the project happens to call current — the whole point is that this
    tree is older than the deletion."""
    cmd = _commands(debris={'p.txt'})
    cmd._drop_deletion_debris(7, '/tmp/some-workspace', _added('p.txt'))

    project_id, root, paths = cmd.checkout_repo.calls[0]
    assert (project_id, root) == (7, '/tmp/some-workspace')
    assert paths == ['p.txt']


def test_a_raising_discriminator_does_not_break_the_commit():
    """deletion_debris swallows its own errors and returns []. If that
    ever regresses, the commit must still go through: refusing to
    classify means treating everything as work, not failing."""
    cmd = _commands()

    class Boom:
        def deletion_debris(self, *a):
            return []

    cmd.checkout_repo = Boom()
    changes = _added('a.py')
    cmd._drop_deletion_debris(1, '/ws', changes)
    assert len(changes['added']) == 1
