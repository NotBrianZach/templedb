"""An authority flip must survive the archive sweep, and a sweep must
leave a record.

From the 2026-12-13 epistemic integrity audit.

`graph observations-gc` deleted `observations_archive` rows by one global
age cutoff, with no retention policy and no log. Its own docstring names
the kinds the schema report says to keep forever and then says "for now
we don't preserve those".

Two consequences. The single most valuable row in the 38,701-row table —
Machine/zMothership2, nix -> templedb, 2026-10-07, the only recorded
instance of two adapters colliding over one external_ref and the only
evidence that the hazard ENTITY_GRAPH_DESIGN.md predicts is real — was
67 days old, so the suggested 90-day default would have erased it 23 days
later. And because the DELETE was unlogged, a gap in an append-only
history was indistinguishable from an absence of events —
`entity_deletions` already makes exactly that argument for entities.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def cmd(bootstrap_schema):
    from cli.commands.entity import EntityCommands
    return EntityCommands()


@pytest.fixture
def archive(bootstrap_schema):
    from db_utils import execute
    yield
    execute("DELETE FROM observations_archive")
    execute("DELETE FROM archive_sweeps")


def _args(days, dry_run=False):
    return type('A', (), {'older_than_days': days, 'dry_run': dry_run})()


def _row(ref, was, now_, when):
    from db_utils import execute
    execute("INSERT INTO observations_archive (entity_kind, entity_ref, "
            "label, source_authority, prior_source_authority, observed_at) "
            "VALUES ('Machine', ?, 'l', ?, ?, ?)", (ref, now_, was, when))


class TestAuthorityFlipsAreNeverPruned:

    def test_an_ancient_authority_flip_survives(self, cmd, archive):
        from db_utils import query_one
        _row('zFlip', 'nix', 'templedb', '2020-01-01 00:00:00')
        cmd.graph_observations_gc(_args(1))
        assert query_one(
            "SELECT COUNT(*) AS n FROM observations_archive WHERE "
            "prior_source_authority IS NOT source_authority")['n'] == 1, \
            "the only record of an adapter collision was pruned by age"

    def test_label_churn_of_the_same_age_is_pruned(self, cmd, archive):
        """The retention is narrow on purpose: 1 row in 38,701."""
        from db_utils import query_one
        _row('zChurn', 'nix', 'nix', '2020-01-01 00:00:00')
        cmd.graph_observations_gc(_args(1))
        assert query_one("SELECT COUNT(*) AS n FROM observations_archive")['n'] == 0

    def test_dry_run_reports_what_it_will_keep(self, cmd, archive, capsys):
        _row('zFlip2', 'nix', 'templedb', '2020-01-01 00:00:00')
        _row('zChurn2', 'nix', 'nix', '2020-01-01 00:00:00')
        cmd.graph_observations_gc(_args(1, dry_run=True))
        out = capsys.readouterr().out
        assert 'Would delete 1 rows' in out
        assert 'keeping 1 authority-change row' in out

    def test_dry_run_and_delete_agree(self, cmd, archive, capsys):
        """They share one predicate so they cannot drift apart."""
        from db_utils import query_one
        for i in range(5):
            _row(f'zC{i}', 'nix', 'nix', '2020-01-01 00:00:00')
        _row('zF', 'nix', 'templedb', '2020-01-01 00:00:00')
        cmd.graph_observations_gc(_args(1, dry_run=True))
        predicted = capsys.readouterr().out
        before = query_one("SELECT COUNT(*) AS n FROM observations_archive")['n']
        cmd.graph_observations_gc(_args(1))
        after = query_one("SELECT COUNT(*) AS n FROM observations_archive")['n']
        assert f'Would delete {before - after} rows' in predicted


class TestSweepsAreAccountedFor:

    def test_a_sweep_records_what_it_removed(self, cmd, archive):
        from db_utils import query_one
        for i in range(3):
            _row(f'zS{i}', 'nix', 'nix', '2020-01-01 00:00:00')
        cmd.graph_observations_gc(_args(1))
        row = query_one("SELECT * FROM archive_sweeps ORDER BY id DESC LIMIT 1")
        assert row is not None, (
            "an unlogged DELETE leaves a gap indistinguishable from an "
            "absence of events")
        assert row['rows_removed'] == 3
        assert row['rows_before'] - row['rows_removed'] == row['rows_after']

    def test_a_dry_run_records_nothing(self, cmd, archive):
        from db_utils import query_one
        _row('zD', 'nix', 'nix', '2020-01-01 00:00:00')
        cmd.graph_observations_gc(_args(1, dry_run=True))
        assert query_one("SELECT COUNT(*) AS n FROM archive_sweeps")['n'] == 0
