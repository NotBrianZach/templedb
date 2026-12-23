#!/usr/bin/env python3
"""Promote an agent's finding into scoped, defeasible claim evidence.

The missing link between the two systems of evidence TempleDB had grown
(migration 166 argues the case at length):

  agent_session_sections   free text an agent noticed mid-task, with
                           optional refs. Informal by construction.
  claims / claim_evidence  propositions with a scope, a warrant, AND/OR
                           support routes, defeaters and contradictions.

A finding is where knowledge enters the system; a claim is where it
becomes re-checkable and invalidatable. This module is the deliberate
act that moves one to the other.

Four properties, each inherited from a decision the surrounding code had
already made rather than invented here:

  1. Promotion is explicit. Nothing is swept up automatically; see
     migration 166 on why a 4,470-row backfill would be a lie.
  2. An agent's say-so stays distinguishable from a reproducible
     observation. Promoted claims carry warrant_kind='agent-observation',
     a sibling of migration 116's 'asserted' — never a checked warrant.
  3. References that do not resolve are counted as unresolved, never
     silently dropped and never read as support (migration 159's
     'unknown' state).
  4. Retraction undercuts, it does not erase. A retracted finding
     attaches a defeater to every claim it supported, the same way
     `undercut_claim` does, and the promotion record survives.

Everything is best-effort in the same sense claims_service is: this is a
side-channel, and failing to promote must never break the work that
produced the finding.
"""
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from logger import get_logger

logger = get_logger(__name__)

# The warrant a promoted finding appeals to. Deliberately its own kind
# rather than reusing 'asserted': both mean "no predicate evaluates
# this", but the provenance differs and `claims status` groups by
# warrant. 'asserted' is a human or a service stating something;
# 'agent-observation' is an agent reporting what it saw while working,
# which is weaker and should read as weaker.
WARRANT = "agent-observation"

# Evidence kind for the (session, entry) pair. Mirrors the AstBuild
# convention of a composite ref: '<session_id>/<entry_id>'.
EVIDENCE_KIND = "AgentFinding"

_SECTION = "findings"

_ready_cache: Optional[bool] = None
_ready_cache_db: Optional[str] = None


def _ready() -> bool:
    """True once migration 166 has landed.

    Cached, but keyed on the database the answer was computed against.
    A bare process-lifetime cache is wrong because `db_utils.DB_PATH` is
    re-pointable: the agent test suite swaps it to its own database for
    the duration of `tests/agent/`, and that database has no claims
    tables at all.

    Found by the suite itself. `store.remove_section_entry` calls into
    this module on every finding deletion, so the agent tests evaluate
    readiness against their own database, cache False — and every later
    promotion in the same xdist worker silently returned None, because
    `promote` is best-effort and a not-ready module no-ops rather than
    raising. Passing alone and failing under `-n 8` is the signature of
    exactly this shape, and the ordering only has to change once for it
    to start lying.
    """
    global _ready_cache, _ready_cache_db
    try:
        import db_utils
        current = getattr(db_utils, 'DB_PATH', None)
    except Exception:
        current = None
    if _ready_cache is None or current != _ready_cache_db:
        try:
            from db_utils import query_one
            _ready_cache = query_one(
                "SELECT 1 AS ok FROM sqlite_master WHERE type='table' "
                "AND name='agent_finding_promotions'"
            ) is not None
        except Exception:
            _ready_cache = False
        _ready_cache_db = current
    return _ready_cache


def ready() -> bool:
    """Public: has the promotion table landed yet?"""
    return _ready()


def evidence_ref(session_id: int, entry_id: str) -> str:
    """The `claim_evidence.evidence_ref` for one finding."""
    return f"{session_id}/{entry_id}"


def _text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# ── Reference resolution ─────────────────────────────────────────────


def resolve_refs(refs: Any, project_slug: Optional[str] = None
                 ) -> List[Dict[str, Any]]:
    """Resolve a finding's `refs` against the entity graph.

    A finding's refs are free text an agent typed: usually repo-relative
    file paths, sometimes tool-call ids, sometimes something that names
    nothing at all. Each is reported with a verdict rather than filtered,
    because "3 of 3 refs resolved" and "0 of 3 resolved" are different
    strengths of evidence and a reader must be able to tell which.

    `File` entities are keyed '<slug>/<path>', so a bare path can only
    be resolved when the caller names the project. Without a slug a path
    is reported unresolved rather than guessed at — a ref resolved
    against the wrong project would attach a claim to another project's
    file, which is worse than admitting ignorance.
    """
    out: List[Dict[str, Any]] = []
    if not refs:
        return out
    if isinstance(refs, str):
        refs = [refs]
    try:
        import entity_projection
    except Exception:
        entity_projection = None

    for raw in refs:
        ref = str(raw).strip()
        if not ref:
            continue
        entry: Dict[str, Any] = {"ref": ref, "kind": None, "resolved": False,
                                 "entity_id": None}
        if entity_projection is not None:
            # Tool ids are opaque strings recorded by the MCP bridge; a
            # path is anything containing a separator or a suffix. Try
            # ToolCall first only for refs that cannot be paths, so a
            # file named like an id is not mis-kinded.
            candidates: List[Tuple[str, str]] = []
            if project_slug and not ref.startswith("/"):
                candidates.append(("File", f"{project_slug}/{ref}"))
            candidates.append(("ToolCall", ref))
            candidates.append(("Symbol", ref))
            for kind, external in candidates:
                try:
                    eid = entity_projection.entity_id(kind, external)
                except Exception:
                    eid = None
                if eid:
                    entry.update({"kind": kind, "resolved": True,
                                  "entity_id": eid})
                    break
        out.append(entry)
    return out


# ── Promotion ────────────────────────────────────────────────────────


def promote(session_id: int,
            entry_id: str,
            project_id: int,
            commit_id: int,
            statement: Optional[str] = None,
            promoted_by: str = "agent",
            host_name: Optional[str] = None,
            inputs: Optional[dict] = None,
            justification_label: Optional[str] = None,
            project_slug: Optional[str] = None,
            report_ref: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Turn one finding into supporting evidence for a scoped claim.

    Returns a summary dict, or None when the finding does not exist or
    the schema is not there yet. `statement` defaults to the finding's
    own text — the agent already wrote a proposition, and rewording it
    on the agent's behalf would attribute a claim nobody made.

    `commit_id` is required and never derived here, for the reason
    claims_service gives: the caller knows which revision its work
    observed, and a service that guessed would manufacture the unearned
    scope the design exists to prevent.

    Idempotent per (finding, claim): re-promoting refreshes the
    resolution counts and the recorded text rather than creating a
    second row, so a promotion made before a ref existed can be redone
    once it does.
    """
    if not _ready() or not commit_id:
        return None
    try:
        from db_utils import execute, query_one
        from services import claims_service

        row = query_one(
            """SELECT entry_json FROM agent_session_sections
                WHERE session_id = ? AND section = ? AND entry_id = ?""",
            (session_id, _SECTION, entry_id),
        )
        if not row:
            return None
        try:
            entry = json.loads(row["entry_json"])
        except (TypeError, ValueError):
            entry = {}
        text = (entry.get("text") or "").strip()
        if not text:
            return None

        if project_slug is None:
            prj = query_one("SELECT slug FROM projects WHERE id = ?",
                            (project_id,))
            project_slug = prj["slug"] if prj else None

        resolved = resolve_refs(entry.get("refs"), project_slug=project_slug)
        n_resolved = sum(1 for r in resolved if r["resolved"])

        claim_id = claims_service.assert_claim(
            project_id=project_id,
            commit_id=commit_id,
            statement=statement or text,
            warrant_kind=WARRANT,
            warrant_gloss=(
                f"an agent recorded this as a finding in session "
                f"{session_id}; {n_resolved} of {len(resolved)} reference(s) "
                f"resolved to graph entities. No predicate evaluates it — "
                f"this is a report of what was observed, not a check"),
            asserted_by=promoted_by,
            host_name=host_name,
            inputs=inputs,
            report_ref=report_ref,
            evidence=[{"kind": EVIDENCE_KIND,
                       "ref": evidence_ref(session_id, entry_id),
                       "hash": _text_hash(text)}],
        )
        if not claim_id:
            return None

        justification_id = None
        if justification_label:
            justification_id = _ensure_justification(
                claim_id, justification_label, promoted_by)

        execute(
            """INSERT INTO agent_finding_promotions
                   (session_id, entry_id, claim_id, justification_id,
                    finding_text, finding_text_hash, refs_total,
                    refs_resolved, refs_json, promoted_by)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(session_id, entry_id, claim_id) DO UPDATE SET
                   finding_text      = excluded.finding_text,
                   finding_text_hash = excluded.finding_text_hash,
                   refs_total        = excluded.refs_total,
                   refs_resolved     = excluded.refs_resolved,
                   refs_json         = excluded.refs_json,
                   justification_id  = COALESCE(excluded.justification_id,
                                                agent_finding_promotions.justification_id),
                   promoted_by       = excluded.promoted_by,
                   promoted_at       = datetime('now'),
                   retracted_at      = NULL,
                   retracted_by      = NULL""",
            (session_id, entry_id, claim_id, justification_id, text,
             _text_hash(text), len(resolved), n_resolved,
             json.dumps(resolved), promoted_by),
        )

        if justification_id:
            # Repoint this finding's evidence row at the named route.
            execute(
                """UPDATE claim_evidence SET justification_id = ?
                    WHERE claim_id = ? AND evidence_kind = ?
                      AND evidence_ref = ?""",
                (justification_id, claim_id, EVIDENCE_KIND,
                 evidence_ref(session_id, entry_id)),
            )

        _link_resolved_refs(claim_id, resolved)

        return {
            "claim_id": claim_id,
            "session_id": session_id,
            "entry_id": entry_id,
            "statement": statement or text,
            "refs_total": len(resolved),
            "refs_resolved": n_resolved,
            "refs": resolved,
            "justification_id": justification_id,
        }
    except Exception as e:
        logger.debug(f"finding not promoted ({session_id}/{entry_id}): {e}")
        return None


def _ensure_justification(claim_id: int, label: str,
                          asserted_by: str) -> Optional[int]:
    """Create-or-fetch a named support route for this claim."""
    try:
        from db_utils import execute, query_one
        execute(
            """INSERT INTO claim_justifications
                   (claim_id, label, warrant_kind, asserted_by)
                 VALUES (?, ?, ?, ?)
               ON CONFLICT(claim_id, label) DO UPDATE SET
                   updated_at = datetime('now')""",
            (claim_id, label, WARRANT, asserted_by),
        )
        row = query_one(
            "SELECT id FROM claim_justifications WHERE claim_id=? AND label=?",
            (claim_id, label),
        )
        return row["id"] if row else None
    except Exception as e:
        logger.debug(f"justification {label!r} not created: {e}")
        return None


def _link_resolved_refs(claim_id: int, resolved: List[Dict[str, Any]]) -> None:
    """Edge the claim to each reference that actually resolved.

    Only resolved ones. An unresolved ref has no node to point at, and
    inventing one would turn "the agent typed a path that does not
    exist" into a graph node asserting that it does.
    """
    try:
        import entity_projection
        src = entity_projection.entity_id("Claim", str(claim_id))
        if not src:
            return
        for r in resolved:
            if r.get("resolved") and r.get("entity_id"):
                entity_projection.link(src, "mentions", r["entity_id"])
    except Exception as e:
        # Reported rather than swallowed at debug: the claim and its
        # evidence are already recorded by the time this runs, so a
        # failure here costs only the browsable edge — but a write that
        # fails totally and looks like a no-op is exactly what
        # tests/test_silent_handlers.py exists to stop.
        logger.warning("claim %s references not linked in the graph: %s",
                       claim_id, e)


# ── Retraction ───────────────────────────────────────────────────────


def on_finding_retracted(session_id: int, entry_id: str,
                         retracted_by: str = "agent") -> List[int]:
    """A finding was deleted — undercut every claim it supported.

    Called from `store.remove_section_entry`, which is the single
    chokepoint both `templedb_agent_finding_remove` and the Emacs
    "user deleted it" path pass through.

    The claim is NOT deleted and the evidence row is NOT removed. A
    promoted finding that the agent later retracts is the exact case
    `claim_evidence.role = 'undercuts'` exists for: the support route is
    cut, the historical fact that it was once asserted stays, and
    `claim_calculus.label()` reports the claim DEFEATED rather than
    silently losing a premise. Deleting instead would destroy the reason
    the claim was ever believed, which is the history this whole
    subsystem keeps.

    Returns the claim ids undercut. Empty is the normal case: almost no
    finding is ever promoted, and a finding nobody promoted needs no
    defeater.
    """
    if not _ready():
        return []
    try:
        from db_utils import execute, query_all
        rows = query_all(
            """SELECT id, claim_id FROM agent_finding_promotions
                WHERE session_id = ? AND entry_id = ? AND retracted_at IS NULL""",
            (session_id, entry_id),
        )
        if not rows:
            return []

        from services import claims_service
        out = []
        for r in rows:
            claims_service.attach_defeater(
                r["claim_id"],
                [{"kind": EVIDENCE_KIND,
                  "ref": evidence_ref(session_id, entry_id),
                  "hash": None}],
            )
            execute(
                """UPDATE agent_finding_promotions
                      SET retracted_at = datetime('now'), retracted_by = ?
                    WHERE id = ?""",
                (retracted_by, r["id"]),
            )
            out.append(r["claim_id"])
        logger.info(
            "finding %s/%s retracted; undercut claim(s) %s",
            session_id, entry_id, out)
        return out
    except Exception as e:
        logger.debug(f"retraction not propagated ({session_id}/{entry_id}): {e}")
        return []


# ── Read surface ─────────────────────────────────────────────────────


def promotions_for_claim(claim_id: int) -> List[dict]:
    """Every finding promoted into this claim, retracted ones included."""
    if not _ready():
        return []
    try:
        from db_utils import query_all
        return query_all(
            """SELECT * FROM agent_finding_promotions
                WHERE claim_id = ? ORDER BY promoted_at""",
            (claim_id,),
        )
    except Exception:
        return []


def promotions_for_session(session_id: int) -> List[dict]:
    """Every promotion made from one session's findings."""
    if not _ready():
        return []
    try:
        from db_utils import query_all
        return query_all(
            """SELECT p.*, c.statement, c.commit_id
                 FROM agent_finding_promotions p
                 JOIN claims c ON c.id = p.claim_id
                WHERE p.session_id = ? ORDER BY p.promoted_at""",
            (session_id,),
        )
    except Exception:
        return []
