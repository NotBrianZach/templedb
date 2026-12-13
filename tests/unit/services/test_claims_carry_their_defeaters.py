"""A claim must not outlive an observation that defeats it.

From the 2026-12-13 epistemic integrity audit. `assert_claim` keys on
(project_id, commit_id, statement) and `ON CONFLICT DO UPDATE` only ever
refreshed the row, while doctor asserted exclusively on 'ok'. The stated
justification was that "the absence of a claim for a revision is
meaningful" — which holds only if the revision advances at least as often
as the proposition's truth value changes. Doctor runs several times a day
and HEAD moves every few days, so a claim asserted while a check passed
survived the same check failing at the same commit.

Measured on the live database that day: claims #2487
(long_lived_processes_match_installed_build), #2479
(checkout_roles_are_unambiguous) and #2485 (no_new_unmaintained_columns)
were all scoped to A61FFD04B04D — simultaneously the branch head and the
newest-timestamp tip, so every HEAD definition agreed it was HEAD — while
doctor's latest run at that same revision reported all three violated.
`templedb claims list templedb` reported them among "48 covering HEAD".

Zero of the 11,698 claim_evidence rows written before this carried
role='undercuts', so the schema's contrary-evidence mechanism had never
had a writer.
"""
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def cmd(bootstrap_schema):
    from cli.commands.entity import EntityCommands
    return EntityCommands()


@pytest.fixture
def project_with_commit(bootstrap_schema):
    """A project with one branch and one commit, torn down after.

    vcs_session_heads is deleted by hand first for the reason
    conftest's seeded_project documents: head_commit_id references
    vcs_commits with no ON DELETE CASCADE and is NOT NULL, so cascading
    the project can leave it dangling and fail the whole teardown.
    """
    from db_utils import execute, query_one
    slug = f"claims-defeat-{os.getpid()}"
    execute("INSERT INTO projects (slug, name, git_branch) VALUES (?, ?, 'main')",
            (slug, slug))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']
    execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
            "author, commit_message, commit_timestamp) "
            "VALUES (?, ?, ?, 'test', 'seed', '2026-12-13 00:00:00')",
            (pid, bid, f"DEFEAT{os.getpid():010X}"))
    cid = query_one("SELECT id FROM vcs_commits WHERE project_id = ?",
                    (pid,))['id']
    try:
        yield pid, cid, slug
    finally:
        execute("DELETE FROM vcs_session_heads WHERE branch_id = ?", (bid,))
        execute("UPDATE vcs_branches SET head_commit_id = NULL WHERE id = ?",
                (bid,))
        execute("DELETE FROM claim_evidence WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claims WHERE project_id = ?", (pid,))
        execute("DELETE FROM projects WHERE id = ?", (pid,))
        # The fake `probe` check writes invariant_checks and reconciliation
        # rows into the session-scoped schema DB. Left behind, they make
        # test_checks_that_can_actually_fail see a check name with no
        # check behind it — a cross-file contamination that reads exactly
        # like the ghost-invariant bug it is testing for.
        execute("DELETE FROM invariant_checks WHERE check_name = 'probe'")
        execute("DELETE FROM reconciliation_items WHERE reconciliation_id IN "
                "(SELECT id FROM reconciliations WHERE subject_ref = 'probe')")
        execute("DELETE FROM reconciliations WHERE subject_ref = 'probe'")


def _args(check=None):
    class A:
        pass
    a = A()
    a.check = check
    a.host = None
    return a


class TestViolatedRunUndercutsTheClaim:

    def test_a_violated_recheck_undercuts_the_claim_at_that_revision(
            self, project_with_commit, cmd):
        """The regression that mattered: ok then violated, same commit."""
        from db_utils import query_all, query_one
        pid, commit_id, slug = project_with_commit

        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks',
                          return_value=[('probe', lambda: [])]):
            cmd.doctor_entities(_args())

        claim = query_one("SELECT id FROM claims WHERE statement = ?",
                          ('invariant probe holds',))
        assert claim, "the passing run did not assert a claim"

        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks',
                          return_value=[('probe', lambda: ['boom'])]):
            cmd.doctor_entities(_args())

        under = query_all(
            "SELECT * FROM claim_evidence WHERE claim_id = ? "
            "AND role = 'undercuts'", (claim['id'],))
        assert under, (
            "a violated recheck at the same revision left the claim "
            "standing with only supporting evidence")

    def test_the_claim_is_not_deleted(self, project_with_commit, cmd):
        """Retraction would destroy a true fact.

        The property did hold at this revision earlier, and that is the
        history the table exists to keep. The claim stays and carries its
        defeater.
        """
        from db_utils import query_one
        pid, commit_id, slug = project_with_commit
        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks', return_value=[('probe', lambda: [])]):
            cmd.doctor_entities(_args())
        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks',
                          return_value=[('probe', lambda: ['boom'])]):
            cmd.doctor_entities(_args())
        assert query_one("SELECT id FROM claims WHERE statement = ?",
                         ('invariant probe holds',)) is not None

    def test_an_errored_check_does_not_undercut(
            self, project_with_commit, cmd):
        """A check that could not run is not contrary evidence.

        Same reasoning _reconcile_invariant uses for refusing to settle
        on 'error'. Treating an inability to measure as a measurement is
        the mistake generated_file_matches_generator was fixed for.
        """
        from db_utils import query_all
        pid, commit_id, slug = project_with_commit

        def explode():
            raise RuntimeError("tree-sitter grammar missing")

        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks', return_value=[('probe', lambda: [])]):
            cmd.doctor_entities(_args())
        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks', return_value=[('probe', explode)]):
            cmd.doctor_entities(_args())

        assert query_all("SELECT * FROM claim_evidence WHERE role='undercuts'") == []

    def test_undercutting_a_claim_nobody_asserted_is_not_an_error(
            self, project_with_commit):
        """Most violated checks never passed at this revision at all."""
        from services.claims_service import undercut_claim
        pid, commit_id, slug = project_with_commit
        assert undercut_claim(pid, commit_id, 'invariant nothing holds',
                              [{'kind': 'InvariantCheck', 'ref': '1'}]) is None


class TestCoverageReportsTheDefeat:

    def test_a_defeated_claim_does_not_read_as_covering_head(
            self, project_with_commit, cmd):
        from services.claims_service import coverage
        pid, commit_id, slug = project_with_commit
        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks', return_value=[('probe', lambda: [])]):
            cmd.doctor_entities(_args())

        rows = [r for r in coverage(slug)
                if r['statement'] == 'invariant probe holds']
        assert rows and rows[0]['covers_head'] == 1
        assert rows[0]['defeated'] == 0

        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks',
                          return_value=[('probe', lambda: ['boom'])]):
            cmd.doctor_entities(_args())

        rows = [r for r in coverage(slug)
                if r['statement'] == 'invariant probe holds']
        assert rows[0]['defeated'] == 1
        assert rows[0]['covers_head'] == 0, (
            "a claim contradicted at its own revision still reported as "
            "covering HEAD")

    def test_defeat_uses_a_distinct_edge_kind(
            self, project_with_commit, cmd):
        """A claim does not 'rest on' the thing that defeats it.

        Collapsing the two would make `entity explore` render a
        contradiction as support.
        """
        from db_utils import query_all
        pid, commit_id, slug = project_with_commit
        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks', return_value=[('probe', lambda: [])]):
            cmd.doctor_entities(_args())
        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks',
                          return_value=[('probe', lambda: ['boom'])]):
            cmd.doctor_entities(_args())
        kinds = {r['kind'] for r in query_all(
            "SELECT DISTINCT kind FROM relations WHERE kind IN "
            "('rests-on', 'defeated-by')")}
        assert 'defeated-by' in kinds


class TestEvidenceCarriesAFingerprint:

    def test_invariant_evidence_is_hashed(
            self, project_with_commit, cmd):
        """Phase 2 needs a baseline or its first answer is 'unverifiable'.

        Every one of the 11,698 rows written before this had
        evidence_hash NULL, and the cost of that compounds with each
        claim asserted before the column is populated.
        """
        from db_utils import query_one
        pid, commit_id, slug = project_with_commit
        with patch.object(cmd, '_claim_scope', return_value=(pid, commit_id)), \
             patch.object(cmd, '_checks', return_value=[('probe', lambda: [])]):
            cmd.doctor_entities(_args())
        row = query_one(
            "SELECT evidence_hash FROM claim_evidence "
            "WHERE evidence_kind = 'InvariantCheck' LIMIT 1")
        assert row and row['evidence_hash'], \
            "InvariantCheck evidence was recorded with no fingerprint"

    def test_the_hash_distinguishes_a_pass_from_a_failure(self, cmd):
        ok = cmd._invariant_evidence_hash('ok', 0, None, None)
        bad = cmd._invariant_evidence_hash('violated', 1, ['boom'], None)
        assert ok != bad

    def test_the_hash_is_stable_across_calls(self, cmd):
        a = cmd._invariant_evidence_hash('violated', 2, ['x', 'y'], None)
        time.sleep(0.01)
        b = cmd._invariant_evidence_hash('violated', 2, ['x', 'y'], None)
        assert a == b, "a fingerprint that moves on its own cannot detect drift"
