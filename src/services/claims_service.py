#!/usr/bin/env python3
"""Claims: propositions that carry the revision they are about.

Phase 1 of docs/CLAIMS_AND_WARRANTS.md. Records claims and the evidence
rows they rest on. Warrant *checking* is phase 2 — `warrant_kind` is
stored here and nothing evaluates it yet.

Scope is deliberately not resolved in this module. `assert_claim`
requires a `commit_id` from its caller rather than deriving HEAD itself:
the caller knows which revision its work actually observed, and a
service that guessed would manufacture exactly the unearned scope this
whole design exists to prevent.

Everything here is best-effort. Claims are a side-channel — failing to
record one must never fail the work that produced the evidence. Until
migration 116 is applied these functions no-op silently (the migrator
reads site-packages/migrations, so a nix rebuild lands it).
"""
import json
from typing import Iterable, List, Optional

from logger import get_logger

logger = get_logger(__name__)

# Authority for claim rows in the entity graph. TempleDB owns a claim's
# canonical state — the evidence it points at is owned by 'nix',
# 'agent-runtime', etc. and stays that way.
CLAIM_AUTHORITY = "templedb"

_ready_cache: Optional[bool] = None


def _ready() -> bool:
    """True once migration 116 has landed. Cached — the answer only
    changes across a restart."""
    global _ready_cache
    if _ready_cache is None:
        try:
            from db_utils import query_one
            _ready_cache = query_one(
                "SELECT 1 AS ok FROM sqlite_master "
                "WHERE type='table' AND name='claims'"
            ) is not None
        except Exception:
            _ready_cache = False
    return _ready_cache


def ready() -> bool:
    """Public: have the claims tables landed yet? Callers use this to
    tell "no claims recorded" apart from "migration 116 not applied"."""
    return _ready()


def assert_claim(project_id: int,
                 commit_id: int,
                 statement: str,
                 warrant_kind: str,
                 asserted_by: str,
                 evidence: Iterable[dict] = (),
                 host_name: Optional[str] = None,
                 inputs: Optional[dict] = None,
                 warrant_gloss: Optional[str] = None,
                 report_ref: Optional[str] = None) -> Optional[int]:
    """Record a claim and the evidence it rests on. Returns the claim id.

    Claims are positive propositions the system is willing to stand
    behind, so callers assert only when their evidence supports the
    statement — a failing test run is still recorded in `test_runs` as
    evidence, it just doesn't produce a "the suite passes" claim.

    Re-asserting the same statement at the same revision is a
    re-observation, not a second claim: the row is refreshed in place.

    `evidence` items are dicts: {"kind": "TestRun", "ref": "42",
    "role": "supports", "hash": None}. `kind`/`ref` are required.
    """
    if not _ready() or not commit_id:
        return None
    try:
        from db_utils import execute, query_one
        execute(
            """INSERT INTO claims
                   (statement, project_id, commit_id, host_name, inputs_json,
                    warrant_kind, warrant_gloss, asserted_by, report_ref)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(project_id, commit_id, statement) DO UPDATE SET
                    updated_at    = datetime('now'),
                    warrant_kind  = excluded.warrant_kind,
                    warrant_gloss = excluded.warrant_gloss,
                    inputs_json   = excluded.inputs_json,
                    host_name     = excluded.host_name,
                    asserted_by   = excluded.asserted_by,
                    report_ref    = COALESCE(excluded.report_ref, claims.report_ref)""",
            (statement, project_id, commit_id, host_name,
             json.dumps(inputs) if inputs is not None else None,
             warrant_kind, warrant_gloss, asserted_by, report_ref),
        )
        # Re-read rather than trusting lastrowid: on the DO UPDATE path
        # it refers to no row we want.
        row = query_one(
            "SELECT id FROM claims WHERE project_id=? AND commit_id=? AND statement=?",
            (project_id, commit_id, statement),
        )
        if not row:
            return None
        claim_id = row["id"]

        for ev in evidence:
            execute(
                """INSERT INTO claim_evidence
                       (claim_id, evidence_kind, evidence_ref, role, evidence_hash)
                     VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(claim_id, evidence_kind, evidence_ref) DO UPDATE SET
                       observed_at   = datetime('now'),
                       role          = excluded.role,
                       evidence_hash = excluded.evidence_hash""",
                (claim_id, ev["kind"], str(ev["ref"]),
                 ev.get("role", "supports"), ev.get("hash")),
            )

        _mirror_to_graph(claim_id, project_id, commit_id, statement,
                         report_ref, evidence)
        return claim_id
    except Exception as e:
        logger.debug(f"claim not recorded ({warrant_kind}): {e}")
        return None


def undercut_claim(project_id: int,
                   commit_id: int,
                   statement: str,
                   evidence: Iterable[dict] = ()) -> Optional[int]:
    """Attach contrary evidence to an existing claim at this revision.

    The counterpart to `assert_claim`, and the thing that makes "absence
    of a claim is meaningful" actually true.

    The original reasoning was that a producer need only assert on
    success: a failing run stays in its own table as evidence, no claim
    is made, and a revision with no claim is a revision nothing stands
    behind. That holds only if the revision advances at least as often
    as the proposition's truth value changes. It does not. Doctor runs
    several times a day and HEAD moves every few days, so a claim
    asserted while a check was passing survived the same check failing
    at the same commit — the row is keyed
    (project_id, commit_id, statement) and `ON CONFLICT DO UPDATE` only
    ever refreshed it. Measured 2026-12-13: three claims scoped to
    A61FFD04B04D asserted invariants that doctor's own latest run, at
    that same revision, reported violated.

    So the claim is not deleted. Deleting it would destroy the true fact
    that the property held at this revision earlier, which is the
    history the table exists to keep. Instead it carries its own
    defeater, which is what `claim_evidence.role = 'undercuts'` was
    declared for and what nothing had ever written: 0 of 11,698 evidence
    rows carried it before this.

    Returns the claim id when one existed to undercut, else None — a
    proposition nobody asserted needs no defeater, and saying so is not
    an error.
    """
    if not _ready() or not commit_id:
        return None
    try:
        from db_utils import execute, query_one
        row = query_one(
            "SELECT id FROM claims WHERE project_id=? AND commit_id=? "
            "AND statement=?",
            (project_id, commit_id, statement),
        )
        if not row:
            return None
        claim_id = row["id"]
        for ev in evidence:
            execute(
                """INSERT INTO claim_evidence
                       (claim_id, evidence_kind, evidence_ref, role,
                        evidence_hash)
                     VALUES (?, ?, ?, 'undercuts', ?)
                   ON CONFLICT(claim_id, evidence_kind, evidence_ref)
                     DO UPDATE SET
                       observed_at   = datetime('now'),
                       role          = 'undercuts',
                       evidence_hash = excluded.evidence_hash""",
                (claim_id, ev["kind"], str(ev["ref"]), ev.get("hash")),
            )
            target = _entity_id(ev["kind"], str(ev["ref"]))
            if target is None and ev["kind"] in _EVIDENCE_KINDS:
                target = _upsert_entity(
                    ev["kind"], str(ev["ref"]),
                    _EVIDENCE_KINDS[ev["kind"]](str(ev["ref"])),
                    sync_scope='machine-local')
            # A distinct edge kind, not 'rests-on'. A claim does not rest
            # on the thing that defeats it, and collapsing the two would
            # make `entity explore` show a contradiction as support.
            _link(_entity_id("Claim", str(claim_id)), "defeated-by", target)
        return claim_id
    except Exception as e:
        logger.debug(f"claim not undercut ({statement!r}): {e}")
        return None


# ── Entity-graph mirroring ───────────────────────────────────────────
# Claims become kind='Claim' entities so the existing /entities browser
# and `templedb entity` CLI render them with no new display code.
#
# Claim and Commit entities are created here; Report and AstBuild edges
# are only linked when those entities already exist, since their ingest
# paths own them. Commit is the exception on purpose: a claim is asserted
# the moment its evidence appears, which is almost always BEFORE entity
# ingest has seen the commit, so waiting for ingest meant the scoped-to
# spine edge was silently never written. The row created here is the same
# faithful projection of vcs_commits that the ingest builds — identical
# ref, label and 'git' authority — so the two upserts converge instead of
# duplicating.

def _upsert_entity(kind: str, external_ref: str, label: Optional[str],
                   authority: str = CLAIM_AUTHORITY,
                   sync_scope: str = 'fleet') -> Optional[int]:
    """Local mirror of EntityCommands._upsert_entity (src/cli/commands/entity.py)
    — a service importing a CLI class would be the wrong direction."""
    from db_utils import execute, query_one
    existing = query_one(
        "SELECT id FROM entities WHERE kind=? AND external_ref=?",
        (kind, external_ref))
    if existing:
        execute("UPDATE entities SET label = COALESCE(?, label), "
                "observed_at = datetime('now') WHERE id = ?",
                (label, existing["id"]))
        return existing["id"]
    execute("""INSERT INTO entities
                   (kind, external_ref, source_authority, label, sync_scope)
                 VALUES (?, ?, ?, ?, ?)""",
            (kind, external_ref, authority, label, sync_scope))
    row = query_one("SELECT id FROM entities WHERE kind=? AND external_ref=?",
                    (kind, external_ref))
    return row["id"] if row else None


def _entity_id(kind: str, external_ref: str) -> Optional[int]:
    from db_utils import query_one
    row = query_one("SELECT id FROM entities WHERE kind=? AND external_ref=?",
                    (kind, external_ref))
    return row["id"] if row else None


def _link(from_id: Optional[int], kind: str, to_id: Optional[int]) -> None:
    if not from_id or not to_id:
        return
    from db_utils import execute
    execute("""INSERT INTO relations
                   (from_entity_id, kind, to_entity_id, source_authority)
                 VALUES (?, ?, ?, ?)
               ON CONFLICT(from_entity_id, kind, to_entity_id) DO UPDATE SET
                   observed_at = datetime('now')""",
            (from_id, kind, to_id, CLAIM_AUTHORITY))


def _evidence_label(table: str, ref: str, sql: str) -> Optional[str]:
    """Best-effort human label for an evidence row, or None."""
    try:
        from db_utils import query_one
        row = query_one(sql, (ref,))
        return row["label"] if row and row["label"] else None
    except Exception:
        return None


# Evidence kinds this module may project into the graph, with a label
# query each. A kind absent from here still gets a rests-on edge if an
# entity happens to exist, but is never created -- so adding a new
# evidence kind is a deliberate act, not a side effect of asserting a
# claim with a typo in it.
_EVIDENCE_KINDS = {
    "TestRun": lambda ref: _evidence_label(
        "test_runs", ref,
        "SELECT (passed || '/' || total_tests || ' passed') AS label "
        "FROM test_runs WHERE id = ?"),
    "InvariantCheck": lambda ref: _evidence_label(
        "invariant_checks", ref,
        "SELECT (check_name || ' ' || status) AS label "
        "FROM invariant_checks WHERE id = ?"),
}


def _mirror_to_graph(claim_id: int, project_id: int, commit_id: int,
                     statement: str, report_ref: Optional[str],
                     evidence: Iterable[dict]) -> None:
    try:
        from db_utils import query_one
        label = statement if len(statement) <= 90 else statement[:87] + "..."
        cid = _upsert_entity("Claim", str(claim_id), label)
        if not cid:
            return

        # Claim --scoped-to--> Commit. This edge, not the report edge, is
        # the spine: every claim has a revision, few have a report. The
        # slug comes via vcs_branches, matching how the entity ingest
        # derives the ref — joining projects directly would build a
        # different ref on any project where the two disagree, and
        # silently duplicate the entity.
        commit = query_one(
            """SELECT p.slug, c.commit_hash, c.commit_message
                 FROM vcs_commits c
                 JOIN vcs_branches b ON b.id = c.branch_id
                 JOIN projects p     ON p.id = b.project_id
                WHERE c.id = ?""", (commit_id,))
        if commit:
            summary = (commit["commit_message"] or "").split("\n", 1)[0][:80]
            _link(cid, "scoped-to",
                  _upsert_entity("Commit",
                                 f"{commit['slug']}/{commit['commit_hash']}",
                                 summary, authority="git"))

        # Report --asserts--> Claim, when a report happens to cite it.
        if report_ref:
            _link(_entity_id("Report", report_ref), "asserts", cid)

        # Claim --rests-on--> evidence.
        #
        # This used to resolve only kinds that already had entities,
        # which in practice meant AstBuild -- so with TestRun and
        # InvariantCheck being the two producers, every rests-on edge
        # silently no-op'd and claims carried only their scoped-to
        # edge. "What rests on this test run" was SQL, not a traversal,
        # which is the one thing the graph exists to avoid.
        #
        # Projecting them is not the "fabricated node" the old comment
        # warned against: a TestRun is a row in test_runs and an
        # InvariantCheck is a row in invariant_checks. Making an entity
        # for an existing typed row is exactly what every ingest
        # adapter does. Fabrication would be inventing a node for
        # evidence that was never recorded, and that case still
        # resolves to None and drops the edge.
        #
        # Both are machine-local: a test run happened on this machine,
        # an invariant check ran against this machine's database.
        # Registered in EntityCommands._SYNC_SCOPES so
        # machine_local_kinds_never_fleet_scope enforces it.
        for ev in evidence:
            kind, ref = ev["kind"], str(ev["ref"])
            target = _entity_id(kind, ref)
            if target is None and kind in _EVIDENCE_KINDS:
                target = _upsert_entity(
                    kind, ref, _EVIDENCE_KINDS[kind](ref),
                    sync_scope='machine-local')
            _link(cid, "rests-on", target)
    except Exception as e:
        logger.debug(f"claim {claim_id} not mirrored to graph: {e}")


# ── Read surface ─────────────────────────────────────────────────────

def coverage(project_slug: str, limit: int = 200) -> List[dict]:
    """Claims for a project, tagged with whether they still cover HEAD.

    Coverage is computed here and never stored. A claim at an older
    revision is not false — it has simply stopped saying anything about
    the current one, which is the honest reading and the thing that lets
    old claims keep earning their keep.

    `defeated` is the third state, and it is not the same as either.
    A claim that acquired undercutting evidence at its own revision is
    neither silent nor standing: something was observed at the very
    commit it is scoped to that contradicts it. Reporting that as
    `covers_head` — which is what happened until `undercut_claim` had a
    caller — tells the reader the opposite of what the system knows.
    `updated_at` is returned alongside `created_at` for the same reason:
    a claim re-asserted hourly for a day and a claim written once read
    identically from `created_at` alone.
    """
    if not _ready():
        return []
    from db_utils import query_all
    return query_all("""
        SELECT c.id,
               c.statement,
               c.warrant_kind,
               c.host_name,
               c.asserted_by,
               c.report_ref,
               c.created_at,
               c.updated_at,
               substr(vc.commit_hash, 1, 12) AS revision,
               (SELECT COUNT(*) FROM claim_evidence ce
                 WHERE ce.claim_id = c.id AND ce.role = 'supports') AS supporting,
               (SELECT COUNT(*) FROM claim_evidence ce
                 WHERE ce.claim_id = c.id AND ce.role = 'undercuts') AS undercutting,
               CASE WHEN EXISTS (SELECT 1 FROM claim_evidence ce
                                  WHERE ce.claim_id = c.id
                                    AND ce.role = 'undercuts')
                    THEN 1 ELSE 0 END AS defeated,
               CASE WHEN c.commit_id = head.id
                     AND NOT EXISTS (SELECT 1 FROM claim_evidence ce
                                      WHERE ce.claim_id = c.id
                                        AND ce.role = 'undercuts')
                    THEN 1 ELSE 0 END AS covers_head
          FROM claims c
          JOIN projects p   ON p.id = c.project_id
          JOIN vcs_commits vc ON vc.id = c.commit_id
          LEFT JOIN (SELECT vc2.id, vc2.project_id
                       FROM vcs_commits vc2
                       JOIN projects p2 ON p2.id = vc2.project_id
                      WHERE p2.slug = ?
                      ORDER BY vc2.commit_timestamp DESC, vc2.id DESC
                      LIMIT 1) head ON head.project_id = c.project_id
         WHERE p.slug = ?
         ORDER BY defeated DESC, covers_head DESC, c.created_at DESC
         LIMIT ?
    """, (project_slug, project_slug, limit))
