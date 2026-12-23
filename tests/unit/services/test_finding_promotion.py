"""Agent working memory becomes scoped, defeasible claim evidence.

Migration 166. TempleDB had grown two systems of evidence that did not
speak to each other: `agent_session_sections` (4,470 findings across 795
sessions, free text, session-scoped, deleted on retraction) and the
claim calculus (scoped propositions with warrants, support routes and
defeaters). Promotion is the deliberate act that moves one to the other.

The four properties under test are each inherited from a decision the
surrounding code had already made:

  * promotion is explicit, never a backfill
  * an agent's say-so stays distinguishable from a checked observation
  * references that do not resolve are counted, never read as support
  * retraction undercuts rather than erasing
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def seeded(bootstrap_schema):
    """A project, a commit, an agent session and one finding."""
    import uuid
    from db_utils import execute, query_one
    # Per-instantiation, not per-process: these share bootstrap_schema
    # with every other writing suite, and os.getpid() is only unique
    # across xdist workers, not across the tests one worker runs. See
    # test_promotion_reconciliation's fixture for what the collision
    # cost.
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    slug = f"promote-{token}"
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
            (pid, bid, f"PROMO{token[:11].upper()}"))
    cid = query_one("SELECT id FROM vcs_commits WHERE project_id = ?",
                    (pid,))['id']

    # Every name carries the same token, so nothing here can collide
    # with another worker or with this worker's next test.
    prov_name = f"fake-promote-{token}"
    execute("INSERT INTO agent_providers (name, provider_kind) VALUES (?, ?)",
            (prov_name, 'fake'))
    prov = query_one("SELECT id FROM agent_providers WHERE name = ?",
                     (prov_name,))['id']
    execute("INSERT INTO agent_sessions (session_uuid, provider_id, "
            "project_id, status) VALUES (?, ?, ?, 'completed')",
            (f"promote-uuid-{token}", prov, pid))
    sid = query_one("SELECT id FROM agent_sessions WHERE provider_id = ? "
                    "ORDER BY id DESC LIMIT 1", (prov,))['id']

    def add_finding(entry_id, text, refs=None):
        payload = {"text": text, "id": entry_id}
        if refs is not None:
            payload["refs"] = refs
        execute("INSERT INTO agent_session_sections "
                "(session_id, section, entry_id, entry_json) "
                "VALUES (?, 'findings', ?, ?)",
                (sid, entry_id, json.dumps(payload)))

    try:
        yield {"project_id": pid, "slug": slug, "commit_id": cid,
               "session_id": sid, "add_finding": add_finding}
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


class TestPromotion:

    def test_a_finding_becomes_a_scoped_claim(self, seeded):
        from db_utils import query_one
        from services import finding_promotion as fp

        seeded["add_finding"]("abc123", "The cancel path preserves price.")
        result = fp.promote(
            session_id=seeded["session_id"], entry_id="abc123",
            project_id=seeded["project_id"], commit_id=seeded["commit_id"],
            project_slug=seeded["slug"], promoted_by="test")

        assert result is not None
        claim = query_one("SELECT * FROM claims WHERE id = ?",
                          (result["claim_id"],))
        # The claim carries a revision -- that is the whole point.
        assert claim["commit_id"] == seeded["commit_id"]
        # And the agent's own words, not a rewording.
        assert claim["statement"] == "The cancel path preserves price."

    def test_promotion_is_not_a_check(self, seeded):
        """An agent's say-so must stay distinguishable from evidence.

        A promoted finding that reported warrant_kind='tests-all-passed'
        or 'build-exit-zero' would let `claims status` present an
        agent's impression as a verified observation.
        """
        from db_utils import query_one
        from services import finding_promotion as fp

        seeded["add_finding"]("w1", "Commission uses the historical rate.")
        result = fp.promote(
            session_id=seeded["session_id"], entry_id="w1",
            project_id=seeded["project_id"], commit_id=seeded["commit_id"],
            project_slug=seeded["slug"])

        claim = query_one("SELECT warrant_kind, warrant_gloss FROM claims "
                          "WHERE id = ?", (result["claim_id"],))
        assert claim["warrant_kind"] == "agent-observation"
        assert "not a check" in claim["warrant_gloss"]

    def test_the_finding_is_recorded_as_evidence(self, seeded):
        from db_utils import query_one
        from services import finding_promotion as fp

        seeded["add_finding"]("e1", "Prices are stored independently.")
        result = fp.promote(
            session_id=seeded["session_id"], entry_id="e1",
            project_id=seeded["project_id"], commit_id=seeded["commit_id"],
            project_slug=seeded["slug"])

        ev = query_one(
            "SELECT * FROM claim_evidence WHERE claim_id = ?",
            (result["claim_id"],))
        assert ev["evidence_kind"] == "AgentFinding"
        assert ev["evidence_ref"] == f"{seeded['session_id']}/e1"
        assert ev["role"] == "supports"

    def test_re_promoting_refreshes_rather_than_duplicating(self, seeded):
        from db_utils import query_all
        from services import finding_promotion as fp

        seeded["add_finding"]("r1", "A statement.")
        kw = dict(session_id=seeded["session_id"], entry_id="r1",
                  project_id=seeded["project_id"],
                  commit_id=seeded["commit_id"], project_slug=seeded["slug"])
        first = fp.promote(**kw)
        second = fp.promote(**kw)

        assert first["claim_id"] == second["claim_id"]
        rows = query_all(
            "SELECT id FROM agent_finding_promotions WHERE session_id = ? "
            "AND entry_id = ?", (seeded["session_id"], "r1"))
        assert len(rows) == 1

    def test_a_missing_finding_promotes_nothing(self, seeded):
        """Retracting or promoting a hallucinated id is not an error."""
        from services import finding_promotion as fp
        assert fp.promote(
            session_id=seeded["session_id"], entry_id="nope",
            project_id=seeded["project_id"],
            commit_id=seeded["commit_id"]) is None

    def test_promotion_requires_a_revision(self, seeded):
        """No commit, no claim -- scope is never guessed by the service."""
        from services import finding_promotion as fp
        seeded["add_finding"]("nc", "Something true.")
        assert fp.promote(
            session_id=seeded["session_id"], entry_id="nc",
            project_id=seeded["project_id"], commit_id=None) is None


class TestReferenceResolution:

    def test_an_unresolved_ref_is_counted_not_dropped(self, seeded):
        """Migration 159's 'unknown' must never read as support."""
        from services import finding_promotion as fp

        seeded["add_finding"]("u1", "Touches two files.",
                              refs=["src/nope_does_not_exist.py",
                                    "src/also_missing.py"])
        result = fp.promote(
            session_id=seeded["session_id"], entry_id="u1",
            project_id=seeded["project_id"], commit_id=seeded["commit_id"],
            project_slug=seeded["slug"])

        assert result["refs_total"] == 2
        assert result["refs_resolved"] == 0
        assert all(not r["resolved"] for r in result["refs"])
        # ...and the weakness is legible in the warrant, not hidden.
        from db_utils import query_one
        gloss = query_one("SELECT warrant_gloss FROM claims WHERE id = ?",
                          (result["claim_id"],))["warrant_gloss"]
        assert "0 of 2 reference(s) resolved" in gloss

    def test_a_real_file_ref_resolves(self, seeded):
        from db_utils import query_one
        from services import finding_promotion as fp
        import entity_projection

        entity_projection.upsert_entity(
            "File", f"{seeded['slug']}/src/real.py", "git", label="real.py")

        seeded["add_finding"]("f1", "Touches a real file.",
                              refs=["src/real.py"])
        result = fp.promote(
            session_id=seeded["session_id"], entry_id="f1",
            project_id=seeded["project_id"], commit_id=seeded["commit_id"],
            project_slug=seeded["slug"])

        assert result["refs_resolved"] == 1
        assert result["refs"][0]["kind"] == "File"

        # And the claim is edged to it, so `entity explore` shows the link.
        claim_eid = entity_projection.entity_id(
            "Claim", str(result["claim_id"]))
        file_eid = entity_projection.entity_id(
            "File", f"{seeded['slug']}/src/real.py")
        edge = query_one(
            "SELECT 1 AS ok FROM relations WHERE from_entity_id = ? "
            "AND to_entity_id = ? AND kind = 'mentions'",
            (claim_eid, file_eid))
        assert edge is not None

    def test_a_path_without_a_project_is_not_guessed(self, seeded):
        """Resolving against the wrong project is worse than admitting
        ignorance."""
        from services import finding_promotion as fp
        import entity_projection
        entity_projection.upsert_entity(
            "File", f"{seeded['slug']}/src/only.py", "git", label="only.py")

        resolved = fp.resolve_refs(["src/only.py"], project_slug=None)
        assert resolved[0]["resolved"] is False


class TestRetraction:

    def test_retracting_a_promoted_finding_undercuts_its_claim(self, seeded):
        """The property that makes the whole path trustworthy.

        Deleting the evidence instead would destroy the reason the claim
        was ever believed; leaving it untouched would let a claim keep
        resting on something its author has withdrawn.
        """
        from db_utils import query_all, query_one
        from agent import store
        from services import finding_promotion as fp

        seeded["add_finding"]("ret1", "Something later disproved.")
        result = fp.promote(
            session_id=seeded["session_id"], entry_id="ret1",
            project_id=seeded["project_id"], commit_id=seeded["commit_id"],
            project_slug=seeded["slug"])
        claim_id = result["claim_id"]

        removed = store.remove_section_entry(
            seeded["session_id"], "findings", "ret1")
        assert removed == 1

        # The claim survives, and so does its original support row.
        assert query_one("SELECT 1 AS ok FROM claims WHERE id = ?",
                         (claim_id,)) is not None
        roles = {r["role"] for r in query_all(
            "SELECT role FROM claim_evidence WHERE claim_id = ?", (claim_id,))}
        assert "undercuts" in roles

        # The promotion record is stamped, not deleted -- it really was
        # promoted, and that is history.
        promo = query_one(
            "SELECT retracted_at, finding_text FROM agent_finding_promotions "
            "WHERE session_id = ? AND entry_id = ?",
            (seeded["session_id"], "ret1"))
        assert promo["retracted_at"] is not None
        assert promo["finding_text"] == "Something later disproved."

    def test_the_evidence_outlives_the_finding(self, seeded):
        """`remove_section_entry` is a hard DELETE, which is why the
        promotion row copies the text."""
        from db_utils import query_one
        from agent import store
        from services import finding_promotion as fp

        seeded["add_finding"]("out1", "Durable conclusion.")
        fp.promote(session_id=seeded["session_id"], entry_id="out1",
                   project_id=seeded["project_id"],
                   commit_id=seeded["commit_id"],
                   project_slug=seeded["slug"])
        store.remove_section_entry(seeded["session_id"], "findings", "out1")

        assert query_one(
            "SELECT 1 AS ok FROM agent_session_sections WHERE session_id = ? "
            "AND entry_id = ?", (seeded["session_id"], "out1")) is None
        # The claim can still say what it rested on.
        from services import claims_service
        label = claims_service._agent_finding_label(
            f"{seeded['session_id']}/out1")
        assert label == "Durable conclusion."

    def test_retracting_an_unpromoted_finding_is_a_no_op(self, seeded):
        """Almost no finding is ever promoted; this is the normal path."""
        from agent import store
        from services import finding_promotion as fp

        seeded["add_finding"]("plain", "Just working memory.")
        assert fp.on_finding_retracted(
            seeded["session_id"], "plain") == []
        assert store.remove_section_entry(
            seeded["session_id"], "findings", "plain") == 1


class TestJustifications:

    def test_a_named_route_is_created_and_the_evidence_points_at_it(
            self, seeded):
        """Migration 159's OR layer, reachable from promotion."""
        from db_utils import query_one
        from services import finding_promotion as fp

        seeded["add_finding"]("j1", "Holds by inspection.")
        result = fp.promote(
            session_id=seeded["session_id"], entry_id="j1",
            project_id=seeded["project_id"], commit_id=seeded["commit_id"],
            project_slug=seeded["slug"],
            justification_label="reviewed-by-hand")

        assert result["justification_id"] is not None
        row = query_one("SELECT label, warrant_kind FROM claim_justifications "
                        "WHERE id = ?", (result["justification_id"],))
        assert row["label"] == "reviewed-by-hand"

        ev = query_one("SELECT justification_id FROM claim_evidence "
                       "WHERE claim_id = ? AND evidence_kind = 'AgentFinding'",
                       (result["claim_id"],))
        assert ev["justification_id"] == result["justification_id"]
