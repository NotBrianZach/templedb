"""Two ways a doctor result meant nothing, and the roster that fixed one.

From the 2026-12-13 epistemic integrity audit.

`symbol_refs_are_authority_disjoint` was:

    SELECT external_ref, COUNT(DISTINCT source_authority)
      FROM entities WHERE kind = 'Symbol'
     GROUP BY external_ref
    HAVING COUNT(DISTINCT source_authority) > 1

`entities` is UNIQUE(kind, external_ref), so there is at most one row per
group and therefore exactly one source_authority per group. The HAVING
clause is unsatisfiable. The check returned `ok` on every run it ever had
and asserted a HEAD-covering claim each time, conveying nothing.

Its own docstring described the real failure correctly — "whichever
ingests second wins and silently relabels the other's node" — which is
ONE row whose authority changed, not two rows. And it had already
happened, on a kind nothing watched: Machine/zMothership2, nix ->
templedb, 2026-10-07, recorded in observations_archive by
trg_entities_archive_on_update.

Separately, `summary` derived its roster of invariants from
`invariant_checks GROUP BY check_name` — from what had ever been
recorded, not from what exists. commit_hash_case_is_unambiguous had been
replaced by commit_hash_is_canonical, and its last result ('ok',
2026-10-06) was still counted as a passing invariant 67 days later: 52
"tracked" against 51 in code. Because the pane dates itself by its oldest
per-check result, the ghost also kept "stalest 67d ago" permanently lit,
and a warning that never clears is read as no warning at all.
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
def clean_graph(bootstrap_schema):
    """Remove test entities and archive rows afterwards."""
    from db_utils import execute
    refs = []
    yield refs
    for kind, ref in refs:
        execute("DELETE FROM observations_archive WHERE entity_kind = ? "
                "AND entity_ref = ?", (kind, ref))
        execute("DELETE FROM entities WHERE kind = ? AND external_ref = ?",
                (kind, ref))


class TestAuthorityCollisionIsDetectable:

    def test_the_old_query_shape_was_unsatisfiable(self, cmd, clean_graph):
        """Guards the reasoning, not the bug.

        Two adapters write the same Symbol ref; the second overwrites the
        first's authority. The retired query sees nothing, because there
        is only ever one row.
        """
        from db_utils import query_one
        ref = f"test:{os.getpid()}:sym"
        clean_graph.append(('Symbol', ref))
        cmd._upsert_entity('Symbol', ref, 'python', label='from python')
        cmd._upsert_entity('Symbol', ref, 'scip-typescript', label='from ts')

        assert cmd._check_symbol_refs_are_authority_disjoint_RETIRED() == [], (
            "the retired check is supposed to be blind to this — if it now "
            "sees it, the UNIQUE constraint changed and this test is stale")
        assert query_one("SELECT source_authority FROM entities "
                         "WHERE kind = 'Symbol' AND external_ref = ?",
                         (ref,))['source_authority'] == 'scip-typescript', \
            "python's claim was silently overwritten, as documented"

    def test_the_replacement_sees_the_same_collision(self, cmd, clean_graph):
        ref = f"test:{os.getpid()}:sym2"
        clean_graph.append(('Symbol', ref))
        cmd._upsert_entity('Symbol', ref, 'python', label='from python')
        assert not any(ref in i for i in
                       cmd._check_authority_claims_are_stable())
        cmd._upsert_entity('Symbol', ref, 'scip-typescript', label='from ts')
        issues = cmd._check_authority_claims_are_stable()
        assert any(ref in i for i in issues), issues
        hit = next(i for i in issues if ref in i)
        assert 'python' in hit and 'scip-typescript' in hit

    def test_it_covers_machine_where_the_collision_actually_happened(
            self, cmd, clean_graph):
        """Symbol was never the kind at risk in practice.

        Machine is written by the fleet adapter as 'templedb' and by the
        nix-generation adapter as 'nix', into one external_ref namespace.
        """
        ref = f"zTest{os.getpid()}"
        clean_graph.append(('Machine', ref))
        cmd._upsert_entity('Machine', ref, 'nix', label='via nix generations')
        cmd._upsert_entity('Machine', ref, 'templedb', label='localhost')
        issues = cmd._check_authority_claims_are_stable()
        assert any(ref in i for i in issues), issues

    def test_an_acknowledged_flip_stops_being_reported(self, cmd, clean_graph):
        """Baselined, like file_states_have_recoverable_content.

        A check that reports an already-understood problem forever
        becomes a permanent red, and a permanent red is no signal.
        """
        from db_utils import execute, query_one
        ref = f"zAck{os.getpid()}"
        clean_graph.append(('Machine', ref))
        cmd._upsert_entity('Machine', ref, 'nix', label='a')
        cmd._upsert_entity('Machine', ref, 'templedb', label='b')
        assert any(ref in i for i in cmd._check_authority_claims_are_stable())

        row = query_one("SELECT id FROM observations_archive WHERE "
                        "entity_ref = ? AND prior_source_authority IS NOT "
                        "source_authority", (ref,))
        execute("INSERT INTO acknowledged_authority_flips "
                "(archive_id, note) VALUES (?, 'test')", (row['id'],))
        try:
            assert not any(ref in i for i in
                           cmd._check_authority_claims_are_stable())
        finally:
            execute("DELETE FROM acknowledged_authority_flips WHERE "
                    "archive_id = ?", (row['id'],))

    def test_a_label_only_change_is_not_an_authority_flip(
            self, cmd, clean_graph):
        """trg_entities_archive_on_update fires on label OR authority.

        Most of the 38,701 archive rows are label churn, and reporting
        those would bury the one row that matters.
        """
        ref = f"zLabel{os.getpid()}"
        clean_graph.append(('Machine', ref))
        cmd._upsert_entity('Machine', ref, 'nix', label='first')
        cmd._upsert_entity('Machine', ref, 'nix', label='second')
        assert not any(ref in i for i in
                       cmd._check_authority_claims_are_stable())


class TestTheRosterComesFromTheCode:

    def test_check_names_matches_the_checks_list(self, cmd):
        assert cmd.CHECK_NAMES == [n for n, _ in cmd._checks()]
        assert len(cmd.CHECK_NAMES) == len(set(cmd.CHECK_NAMES)), \
            "a duplicate name would make --check ambiguous"

    def test_the_retired_name_is_gone_from_the_roster(self, cmd):
        assert 'symbol_refs_are_authority_disjoint' not in cmd.CHECK_NAMES
        assert 'authority_claims_are_stable' in cmd.CHECK_NAMES

    def test_unknown_recorded_names_do_not_date_the_summary_pane(
            self, bootstrap_schema, cmd, capsys):
        """The ghost pinned 'stalest 67d ago' on forever.

        The pane dates itself by the OLDEST per-check result on purpose,
        so that `--check X` cannot make the whole thing look current.
        That is right, and it is exactly why one retired check from
        October kept the warning permanently lit.
        """
        from db_utils import execute
        execute("INSERT INTO invariant_checks (check_name, status, ran_at, "
                "issue_count) VALUES ('gone_forever', 'ok', "
                "'2020-01-01 00:00:00', 0)")
        for name in cmd.CHECK_NAMES:
            execute("INSERT INTO invariant_checks (check_name, status, "
                    "ran_at, issue_count) VALUES (?, 'ok', "
                    "datetime('now'), 0)", (name,))
        try:
            from cli.commands.summary import SummaryCommand
            SummaryCommand().summary(type('A', (), {'json': False})())
            out = capsys.readouterr().out
            assert f"{len(cmd.CHECK_NAMES)} invariants tracked" in out
            assert 'stalest' not in out, (
                "a retired check still dates the pane")
            assert 'gone_forever' in out, (
                "retired checks should be named, not silently dropped")
        finally:
            execute("DELETE FROM invariant_checks")
