#!/usr/bin/env python3
"""`deletion_debris` — the public half of the debris discriminator.

Three consumers ask the same question ("deliberately deleted, or work
nobody committed?") and two of them want only one of the two answers.
This wrapper exists so `templedb commit` does not reach into
`_split_deletion_debris`, whose two-list contract is shaped for gc.

The contract that matters is the failure mode: returning [] on error
means "classify nothing as debris", which treats everything as genuine
work. That is the conservative direction here — the cost of a false
negative is a file that gets re-added and can be deleted again, and the
cost of a false positive is work silently dropped from a commit.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


def _repo(split_result=None, raises=None):
    """A CheckoutRepository with only the one private hook bound.

    __new__ skips __init__, which wants a real connection; the wrapper
    touches nothing but self._split_deletion_debris.
    """
    from repositories.checkout_repository import CheckoutRepository
    repo = CheckoutRepository.__new__(CheckoutRepository)

    def _split(project_id, root, paths):
        if raises:
            raise raises
        return split_result

    repo._split_deletion_debris = _split
    return repo


def test_returns_only_the_debris_half():
    repo = _repo(split_result=(['work.py'], ['debris.py']))
    assert repo.deletion_debris(1, '/ws', ['work.py', 'debris.py']) \
        == ['debris.py']


def test_no_debris_is_an_empty_list():
    repo = _repo(split_result=(['work.py'], []))
    assert repo.deletion_debris(1, '/ws', ['work.py']) == []


def test_a_raising_discriminator_classifies_nothing():
    """The conservative half: everything stays work, the caller proceeds.

    _split_deletion_debris already swallows its own query errors, but it
    reads the filesystem and shells out to git on the second pass, so it
    is not error-free by construction.
    """
    repo = _repo(raises=RuntimeError('git exploded'))
    assert repo.deletion_debris(1, '/ws', ['a.py', 'b.py']) == []


def test_a_malformed_return_does_not_propagate():
    """Defends the shape, not just the exception — an IndexError here
    would reach the commit as a crash."""
    repo = _repo(split_result=())
    assert repo.deletion_debris(1, '/ws', ['a.py']) == []
