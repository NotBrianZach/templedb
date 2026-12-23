"""A claim's scope is part of its identity (migration 165).

CLAIMS_CALCULUS.md defines σ(c) = ⟨project, commit, host, inputs⟩, but
migration 116 keyed `claims` on (project_id, commit_id, statement) and
`assert_claim`'s ON CONFLICT clause then overwrote `host_name` and
`inputs_json` on every re-assertion. Two machines asserting the same
statement at the same revision therefore produced ONE claim whose host
and inputs were whoever wrote last, carrying the union of both machines'
evidence — a claim reading "this holds on host B" while resting partly
on an observation only ever made on host A.

Nothing in the live data had collapsed when this was found: host_name
and inputs_json were NULL across all 2,899 claims, because the only
producer that supplies a scope (ast_build_service) had never written
one. The fix landed while the backfill was still free.

The cost was real anyway. test_runner.py worked around this at the call
site by moving host and tree digest into the statement text, with a
comment naming the colliding constraint — scope smuggled through prose
because the key could not carry it.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def project_with_commit(bootstrap_schema):
    """A project with one branch and one commit, torn down after.

    Mirrors test_claims_carry_their_defeaters' fixture, including the
    vcs_session_heads/head_commit_id teardown order: head_commit_id is
    NOT NULL with no ON DELETE CASCADE, so cascading the project first
    leaves it dangling and fails the whole teardown.
    """
    from db_utils import execute, query_one
    slug = f"claim-scope-{os.getpid()}"
    execute("INSERT INTO projects (slug, name, git_branch) VALUES (?, ?, 'main')",
            (slug, slug))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']
    execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
            "author, commit_message, commit_timestamp) "
            "VALUES (?, ?, ?, 'test', 'seed', '2026-12-22 00:00:00')",
            (pid, bid, f"SCOPE{os.getpid():011X}"))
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


class TestScopeIsIdentity:

    def test_two_hosts_do_not_collapse_into_one_claim(
            self, project_with_commit):
        """The reported defect, reproduced through the real assert path."""
        from db_utils import query_all
        from services.claims_service import assert_claim

        pid, cid, _ = project_with_commit
        stmt = "the suite passes."

        a = assert_claim(
            project_id=pid, commit_id=cid, statement=stmt,
            warrant_kind="tests-all-passed", asserted_by="test",
            host_name="host-a", inputs={"flags": "-n8"},
            evidence=[{"kind": "TestRun", "ref": "1"}])
        b = assert_claim(
            project_id=pid, commit_id=cid, statement=stmt,
            warrant_kind="tests-all-passed", asserted_by="test",
            host_name="host-b", inputs={"flags": "-n1"},
            evidence=[{"kind": "TestRun", "ref": "2"}])

        assert a is not None and b is not None
        assert a != b, "two hosts collapsed into one claim"

        rows = query_all(
            "SELECT host_name, inputs_json FROM claims "
            "WHERE project_id=? AND commit_id=? AND statement=? "
            "ORDER BY host_name", (pid, cid, stmt))
        assert [r["host_name"] for r in rows] == ["host-a", "host-b"]

        # And neither claim inherited the other's evidence.
        for claim_id, ref in ((a, "1"), (b, "2")):
            ev = query_all(
                "SELECT evidence_ref FROM claim_evidence WHERE claim_id=?",
                (claim_id,))
            assert [e["evidence_ref"] for e in ev] == [ref]

    def test_same_scope_is_still_a_re_observation(self, project_with_commit):
        """The property the old key got right must survive the fix."""
        from db_utils import query_all
        from services.claims_service import assert_claim

        pid, cid, _ = project_with_commit
        kw = dict(project_id=pid, commit_id=cid, statement="config builds.",
                  warrant_kind="build-exit-zero", asserted_by="test",
                  host_name="host-a", inputs={"scopes": ["x"]})

        first = assert_claim(**kw)
        second = assert_claim(**kw)

        assert first == second
        rows = query_all("SELECT id FROM claims WHERE project_id=?", (pid,))
        assert len(rows) == 1

    def test_host_independent_claims_keep_upserting(self, project_with_commit):
        """Doctor's case: no host, no inputs, asserted hourly.

        This is why the sentinel is '' rather than a digest of two
        NULLs — and why the scope_hash column is NOT NULL. With
        host_name in the UNIQUE directly, SQLite's "NULLs are distinct"
        rule would make every assertion a fresh INSERT, turning 2,897
        rows into tens of thousands.
        """
        from db_utils import query_all
        from services.claims_service import assert_claim

        pid, cid, _ = project_with_commit
        kw = dict(project_id=pid, commit_id=cid,
                  statement="invariant probe holds",
                  warrant_kind="doctor-invariant", asserted_by="doctor")

        ids = {assert_claim(**kw) for _ in range(3)}

        assert len(ids) == 1
        assert len(query_all("SELECT id FROM claims WHERE project_id=?",
                             (pid,))) == 1
        assert query_all("SELECT scope_hash FROM claims WHERE project_id=?",
                         (pid,))[0]["scope_hash"] == ""

    def test_reassertion_cannot_rewrite_a_recorded_scope(
            self, project_with_commit):
        """host_name/inputs_json left the ON CONFLICT SET list.

        They are identity now, so a row matching the conflict target
        already agrees about them. Previously this assignment was the
        bug: a second host rewrote the first host's scope in place.
        """
        from db_utils import query_one
        from services.claims_service import assert_claim

        pid, cid, _ = project_with_commit
        claim_id = assert_claim(
            project_id=pid, commit_id=cid, statement="x holds.",
            warrant_kind="asserted", asserted_by="test",
            host_name="host-a", inputs={"k": 1})

        # Same scope, different attribution: the scope must be untouched.
        assert_claim(
            project_id=pid, commit_id=cid, statement="x holds.",
            warrant_kind="asserted", asserted_by="someone-else",
            host_name="host-a", inputs={"k": 1})

        row = query_one("SELECT host_name, inputs_json, asserted_by "
                        "FROM claims WHERE id=?", (claim_id,))
        assert row["host_name"] == "host-a"
        assert row["inputs_json"] == '{"k":1}'
        assert row["asserted_by"] == "someone-else"

    def test_input_key_order_is_not_a_different_scope(
            self, project_with_commit):
        """`{"a":1,"b":2}` and `{"b":2,"a":1}` are the same inputs.

        json.dumps preserves insertion order by default, so without
        canonicalisation these would hash differently and split one
        scope into two claims.
        """
        from db_utils import query_all
        from services.claims_service import assert_claim

        pid, cid, _ = project_with_commit
        one = assert_claim(
            project_id=pid, commit_id=cid, statement="y holds.",
            warrant_kind="asserted", asserted_by="test",
            inputs={"a": 1, "b": 2})
        two = assert_claim(
            project_id=pid, commit_id=cid, statement="y holds.",
            warrant_kind="asserted", asserted_by="test",
            inputs={"b": 2, "a": 1})

        assert one == two
        assert len(query_all("SELECT id FROM claims WHERE project_id=?",
                             (pid,))) == 1


class TestDefeatersLandOnTheRightScope:

    def test_undercut_targets_the_scope_it_names(self, project_with_commit):
        """A defeat observed on host B must not defeat host A's claim."""
        from db_utils import query_all
        from services.claims_service import assert_claim, undercut_claim

        pid, cid, _ = project_with_commit
        stmt = "the suite passes."
        a = assert_claim(project_id=pid, commit_id=cid, statement=stmt,
                         warrant_kind="tests-all-passed", asserted_by="test",
                         host_name="host-a")
        b = assert_claim(project_id=pid, commit_id=cid, statement=stmt,
                         warrant_kind="tests-all-passed", asserted_by="test",
                         host_name="host-b")

        undercut = undercut_claim(
            project_id=pid, commit_id=cid, statement=stmt,
            host_name="host-b",
            evidence=[{"kind": "TestRun", "ref": "99"}])

        assert undercut == b
        assert not query_all(
            "SELECT id FROM claim_evidence WHERE claim_id=? AND role='undercuts'",
            (a,)), "host A's claim was defeated by host B's observation"
        assert query_all(
            "SELECT id FROM claim_evidence WHERE claim_id=? AND role='undercuts'",
            (b,))

    def test_host_independent_undercut_still_works(self, project_with_commit):
        """Doctor's existing call site passes no host; it must keep working."""
        from services.claims_service import assert_claim, undercut_claim

        pid, cid, _ = project_with_commit
        claim_id = assert_claim(
            project_id=pid, commit_id=cid, statement="invariant p holds",
            warrant_kind="doctor-invariant", asserted_by="doctor")

        assert undercut_claim(
            project_id=pid, commit_id=cid, statement="invariant p holds",
            evidence=[{"kind": "InvariantCheck", "ref": "7"}]) == claim_id
