"""A promoted claim must not quietly outlive its evidence.

`store.remove_section_entry` attaches a defeater when a promoted finding
is retracted, and that hook is only as good as the build the DELETING
process runs.

Measured 2026-12-23: immediately after a system-switch, the agent server
was still executing the previous store path, which predated
`finding_promotion` entirely. Retracting finding 1147/5e210cf137aa
therefore deleted the sections row and left claim #3019 reading
`standing` on evidence its own author had just withdrawn. The hook had
not failed — it was not present in the process doing the delete.

`promoted_findings_are_reconciled` is the reconciliation half: it asks
the question from the DATA rather than from the code path, which is the
only form that survives an out-of-process writer, a direct SQL deletion,
or a server running last month's build.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def promoted(bootstrap_schema):
    """A project, commit, session, finding — and that finding promoted.

    The unique token is per-INSTANTIATION, not per-process: these tests
    share `bootstrap_schema` with every other writing suite, and an
    os.getpid() suffix is only unique across xdist workers, not across
    the several tests one worker runs. The first collision cost a whole
    parallel run — a failed promote left the project row behind, the
    next test hit `UNIQUE constraint failed: projects.slug`, and the
    retry storm locked the database for eleven unrelated tests.

    Teardown is likewise unconditional. The assert that the promotion
    worked lives INSIDE the try, because `finding_promotion.promote` is
    deliberately best-effort — it swallows a locked-database error and
    returns None — so asserting on it before the cleanup is registered
    turns a transient lock into permanent leaked rows.
    """
    import uuid
    from db_utils import execute, query_one
    from services import finding_promotion as fp

    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    slug = f"reconcile-{token}"
    execute("INSERT INTO projects (slug, name, git_branch) VALUES (?, ?, 'main')",
            (slug, slug))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']
    execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
            "author, commit_message, commit_timestamp) "
            "VALUES (?, ?, ?, 'test', 'seed', '2026-12-23 00:00:00')",
            (pid, bid, f"RECON{token[:11].upper()}"))
    cid = query_one("SELECT id FROM vcs_commits WHERE project_id = ?",
                    (pid,))['id']

    prov_name = f"fake-reconcile-{token}"
    execute("INSERT INTO agent_providers (name, provider_kind) VALUES (?, ?)",
            (prov_name, 'fake'))
    prov = query_one("SELECT id FROM agent_providers WHERE name = ?",
                     (prov_name,))['id']
    execute("INSERT INTO agent_sessions (session_uuid, provider_id, "
            "project_id, status) VALUES (?, ?, ?, 'completed')",
            (f"reconcile-uuid-{token}", prov, pid))
    sid = query_one("SELECT id FROM agent_sessions WHERE provider_id = ? "
                    "ORDER BY id DESC LIMIT 1", (prov,))['id']

    try:
        execute("INSERT INTO agent_session_sections "
                "(session_id, section, entry_id, entry_json) "
                "VALUES (?, 'findings', 'rec1', ?)",
                (sid, json.dumps({"text": "A durable conclusion.",
                                  "id": "rec1"})))
        result = fp.promote(session_id=sid, entry_id='rec1', project_id=pid,
                            commit_id=cid, project_slug=slug,
                            promoted_by='test')
        assert result, "fixture could not promote"
        yield {"session_id": sid, "entry_id": "rec1",
               "claim_id": result["claim_id"], "project_id": pid}
    finally:
        execute("DELETE FROM vcs_session_heads WHERE branch_id = ?", (bid,))
        execute("UPDATE vcs_branches SET head_commit_id = NULL WHERE id = ?",
                (bid,))
        execute("DELETE FROM agent_finding_promotions WHERE session_id = ?",
                (sid,))
        execute("DELETE FROM claim_evidence WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claim_justifications WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claims WHERE project_id = ?", (pid,))
        execute("DELETE FROM agent_session_sections WHERE session_id = ?",
                (sid,))
        execute("DELETE FROM agent_sessions WHERE id = ?", (sid,))
        execute("DELETE FROM agent_providers WHERE id = ?", (prov,))
        execute("DELETE FROM projects WHERE id = ?", (pid,))


@pytest.fixture
def cmd(bootstrap_schema):
    from cli.commands.entity import EntityCommands
    return EntityCommands()


class TestReconciliation:

    def test_a_live_promotion_is_not_a_violation(self, promoted, cmd):
        """The normal state: finding present, promotion live."""
        assert cmd._check_promoted_findings_are_reconciled() == []

    def test_a_properly_retracted_promotion_is_not_a_violation(
            self, promoted, cmd):
        """A finding gone AND marked retracted is the normal END state.

        This is the case the check must NOT flag, or every correct
        retraction would read as a defect forever.
        """
        from agent import store
        store.remove_section_entry(
            promoted["session_id"], "findings", promoted["entry_id"])
        assert cmd._check_promoted_findings_are_reconciled() == []

    def test_a_finding_deleted_behind_the_hooks_back_is_caught(
            self, promoted, cmd):
        """The production failure, reproduced.

        Deleting the sections row directly is exactly what an old-build
        server, an out-of-process writer, or a stray SQL statement does:
        the row vanishes and nothing undercuts the claim.
        """
        from db_utils import execute
        execute("DELETE FROM agent_session_sections WHERE session_id = ? "
                "AND section = 'findings' AND entry_id = ?",
                (promoted["session_id"], promoted["entry_id"]))

        issues = cmd._check_promoted_findings_are_reconciled()
        assert len(issues) == 1
        assert f"claim #{promoted['claim_id']}" in issues[0]
        assert "withdrawn evidence" in issues[0]
        # The remedy has to be actionable, not just diagnostic.
        assert "on_finding_retracted" in issues[0]

    def test_the_remedy_in_the_message_actually_clears_it(
            self, promoted, cmd):
        """A check whose advice does not work is worse than none.

        `doctor`'s retire-trees advice was wrong once already; this
        pins that the quoted call both exists and greens the check.
        """
        from db_utils import execute
        from services import finding_promotion as fp
        execute("DELETE FROM agent_session_sections WHERE session_id = ? "
                "AND section = 'findings' AND entry_id = ?",
                (promoted["session_id"], promoted["entry_id"]))
        assert cmd._check_promoted_findings_are_reconciled()

        undercut = fp.on_finding_retracted(
            promoted["session_id"], promoted["entry_id"])

        assert undercut == [promoted["claim_id"]]
        assert cmd._check_promoted_findings_are_reconciled() == []

    def test_the_claim_survives_reconciliation(self, promoted, cmd):
        """Reconciling undercuts; it must not delete."""
        from db_utils import execute, query_all, query_one
        from services import finding_promotion as fp
        execute("DELETE FROM agent_session_sections WHERE session_id = ? "
                "AND section = 'findings' AND entry_id = ?",
                (promoted["session_id"], promoted["entry_id"]))
        fp.on_finding_retracted(
            promoted["session_id"], promoted["entry_id"])

        assert query_one("SELECT 1 AS ok FROM claims WHERE id = ?",
                         (promoted["claim_id"],)) is not None
        roles = {r["role"] for r in query_all(
            "SELECT role FROM claim_evidence WHERE claim_id = ?",
            (promoted["claim_id"],))}
        assert "undercuts" in roles


class TestRegistration:

    def test_the_check_is_in_the_roster(self, bootstrap_schema):
        """summary's roster comes from the code, so registration is the
        only thing that makes a check real."""
        from services import verification_service as vs
        assert 'promoted_findings_are_reconciled' in set(vs.check_names())

    def test_the_check_is_classified(self, bootstrap_schema):
        """Adding a doctor check owes a footprint or an UNSUPPORTED
        reason; this one is an anti-join across two tables."""
        from services import verification_service as vs
        assert 'promoted_findings_are_reconciled' in vs.UNSUPPORTED
