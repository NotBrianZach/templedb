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
import hashlib
import json
from typing import Iterable, List, Optional

from logger import get_logger

logger = get_logger(__name__)

# Authority for claim rows in the entity graph. TempleDB owns a claim's
# canonical state — the evidence it points at is owned by 'nix',
# 'agent-runtime', etc. and stays that way.
CLAIM_AUTHORITY = "templedb"

_ready_cache: Optional[bool] = None
_ready_cache_db: Optional[str] = None


def _ready() -> bool:
    """True once the claims schema this module writes has landed.

    Checks for migration 165's `scope_hash` as well as migration 116's
    table, because the deployed build routinely runs ahead of or behind
    the applied schema (TEMPLEDB_DEV_MODE, and the rebuild-then-migrate
    ordering). With only the table check, new code against a pre-165
    database throws on every INSERT — and since this module is
    deliberately best-effort, each throw is swallowed at debug level.
    Claim recording would stop dead and say nothing. Reporting "not
    ready" instead is the behaviour this function already defines for
    exactly that situation, and `ready()` is what callers use to tell
    "no claims recorded" apart from "migration not applied".

    Cached, but keyed on the database it was computed against rather
    than merely on the process: `db_utils.DB_PATH` is re-pointable, and
    the agent test suite swaps it to a database with no claims tables
    for the duration of `tests/agent/`. A process-lifetime cache
    computed during that window answers False for everything afterwards,
    and since this module is deliberately best-effort, the symptom is
    claims silently not being recorded rather than an error. See
    `finding_promotion._ready`, where the suite caught exactly that.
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
            table = query_one(
                "SELECT 1 AS ok FROM sqlite_master "
                "WHERE type='table' AND name='claims'"
            ) is not None
            _ready_cache = table and query_one(
                "SELECT 1 AS ok FROM pragma_table_info('claims') "
                "WHERE name='scope_hash'"
            ) is not None
        except Exception:
            _ready_cache = False
        _ready_cache_db = current
    return _ready_cache


def ready() -> bool:
    """Public: have the claims tables landed yet? Callers use this to
    tell "no claims recorded" apart from "migration 116 not applied"."""
    return _ready()


# ── Scope identity (migration 165) ──────────────────────────────────
#
# CLAIMS_CALCULUS.md defines σ(c) = ⟨project, commit, host, inputs⟩, but
# migration 116 keyed the table on three quarters of it and this module
# then *overwrote* the remaining quarter on every re-assertion. Two
# machines asserting the same statement at the same revision collapsed
# into one claim whose host was whoever wrote last and whose evidence
# was the union of both. Scope is identity now, and the digest below is
# what carries the half of it that SQLite's UNIQUE cannot.

_NO_SCOPE = ""


def _canonical_inputs(inputs: Optional[dict]) -> Optional[str]:
    """Serialise `inputs` so that key order cannot change the scope.

    `{"a": 1, "b": 2}` and `{"b": 2, "a": 1}` are the same inputs and
    must hash the same; `json.dumps` with default settings preserves
    insertion order and would make them two scopes. Sorted keys and
    compact separators make the text itself canonical, so the stored
    `inputs_json` and the digest computed from it can never disagree.
    """
    if inputs is None:
        return None
    return json.dumps(inputs, sort_keys=True, separators=(",", ":"))


def _scope_hash(host_name: Optional[str],
                canonical_inputs: Optional[str]) -> str:
    """Digest of the (host, inputs) half of a claim's scope.

    Returns `''` — not a hash of two NULLs — when the claim is
    host-independent and input-free. That sentinel is load-bearing in
    two directions:

      * It is what migration 165 backfilled onto all 2,899 pre-existing
        rows (every one of which has NULL host and NULL inputs), so
        doctor's hourly upsert keeps matching its own rows across the
        migration instead of inserting 2,897 duplicates.
      * It keeps the common case readable in the table. A fixed digest
        standing for "no scope" would be a magic constant nobody could
        recognise on sight.

    A NOT NULL digest rather than putting host_name and inputs_json
    directly in the UNIQUE constraint: SQLite treats NULLs as distinct
    there, so with host_name NULL every row would be unique, ON CONFLICT
    would never fire, and the upsert would silently become an insert.
    """
    if host_name is None and canonical_inputs is None:
        return _NO_SCOPE
    payload = json.dumps(
        {"host": host_name, "inputs": canonical_inputs},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def scope_hash(host_name: Optional[str] = None,
               inputs: Optional[dict] = None) -> str:
    """Public: the scope key for a (host, inputs) pair.

    Callers that need to look a claim up by its full scope — rather than
    asserting one — use this so the hashing rule lives in exactly one
    place.
    """
    return _scope_hash(host_name, _canonical_inputs(inputs))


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
        inputs_json = _canonical_inputs(inputs)
        scope = _scope_hash(host_name, inputs_json)
        execute(
            """INSERT INTO claims
                   (statement, project_id, commit_id, host_name, inputs_json,
                    scope_hash, warrant_kind, warrant_gloss, asserted_by,
                    report_ref)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(project_id, commit_id, statement, scope_hash)
                 DO UPDATE SET
                    updated_at    = datetime('now'),
                    warrant_kind  = excluded.warrant_kind,
                    warrant_gloss = excluded.warrant_gloss,
                    asserted_by   = excluded.asserted_by,
                    report_ref    = COALESCE(excluded.report_ref, claims.report_ref)""",
            (statement, project_id, commit_id, host_name, inputs_json,
             scope, warrant_kind, warrant_gloss, asserted_by, report_ref),
        )
        # host_name and inputs_json are deliberately NOT in the SET list
        # any more. They are identity now — a row that matched this
        # conflict target already agrees about them — so assigning them
        # could only ever be a no-op or a lie. It used to be the lie:
        # with scope outside the key, a second host re-asserting the
        # same sentence rewrote the first host's scope and kept its
        # evidence (migration 165).
        #
        # Re-read rather than trusting lastrowid: on the DO UPDATE path
        # it refers to no row we want.
        row = query_one(
            "SELECT id FROM claims WHERE project_id=? AND commit_id=? "
            "AND statement=? AND scope_hash=?",
            (project_id, commit_id, statement, scope),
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
                   evidence: Iterable[dict] = (),
                   host_name: Optional[str] = None,
                   inputs: Optional[dict] = None) -> Optional[int]:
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

    `host_name`/`inputs` name the SCOPE being undercut, and default to
    the host-independent one. Since migration 165 a statement can exist
    at one revision under several scopes, and a defeater has to land on
    the scope whose evidence was actually contradicted — attaching
    "the check failed on host B" to host A's claim would manufacture a
    defeat nobody observed, which is the mirror image of the collapse
    that migration removed. Every current caller is host-independent
    (doctor asserts and undercuts without a host), so the default
    reproduces today's behaviour exactly.
    """
    if not _ready() or not commit_id:
        return None
    try:
        from db_utils import query_one
        row = query_one(
            "SELECT id FROM claims WHERE project_id=? AND commit_id=? "
            "AND statement=? AND scope_hash=?",
            (project_id, commit_id, statement,
             _scope_hash(host_name, _canonical_inputs(inputs))),
        )
        if not row:
            return None
        _attach_defeater(row["id"], evidence)
        return row["id"]
    except Exception as e:
        logger.debug(f"claim not undercut ({statement!r}): {e}")
        return None


def undercut_claims_by_warrant(project_id: int,
                               commit_id: int,
                               warrant_kind: str,
                               evidence: Iterable[dict] = ()) -> List[int]:
    """Undercut every claim of one warrant kind at this revision.

    The counterpart `undercut_claim` could not express. It matches on the
    exact statement, which works for doctor -- "invariant <name> holds"
    is a fixed string -- and cannot work for a producer whose statement
    embeds what it measured. The test runner's statement names the test
    count and the tree it ran against, so a green run of 1,539 tests and
    a red run of 1,540 produce different statements at the same commit
    and the red one had no claim to find. The result was the asymmetry
    the defeater work was supposed to close, surviving in the one
    producer `CLAIMS_AND_WARRANTS.md` names first: a passing claim at
    revision R outliving a failing run at the same R, because the
    failure's statement did not spell itself the same way.

    `warrant_kind` is the right key because it is what the warrant
    registry will dispatch on in phase 2 -- a claim and its defeater
    agree about the *rule* being appealed to even when they disagree
    about the measurement.

    Returns the ids undercut, empty when nothing was asserted here. A
    proposition nobody made needs no defeater, and saying so is not an
    error.
    """
    if not _ready() or not commit_id:
        return []
    try:
        from db_utils import query_all
        rows = query_all(
            "SELECT id FROM claims WHERE project_id=? AND commit_id=? "
            "AND warrant_kind=?",
            (project_id, commit_id, warrant_kind),
        )
        evidence = list(evidence)
        out = []
        for row in rows:
            _attach_defeater(row["id"], evidence)
            out.append(row["id"])
        return out
    except Exception as e:
        logger.debug(f"claims not undercut ({warrant_kind}): {e}")
        return []


def attach_defeater(claim_id: int, evidence: Iterable[dict]) -> None:
    """Public: attach undercutting evidence to a claim by id.

    `undercut_claim` and `undercut_claims_by_warrant` both find the
    claim first and then call this. A caller that ALREADY knows the
    claim id — `finding_promotion.on_finding_retracted` holds one in
    `agent_finding_promotions.claim_id` — would otherwise have to
    re-derive a statement or warrant just to look up a row it can
    already name, and reaching for the private `_attach_defeater` would
    make the one entry point that matters the one nobody declared.
    """
    _attach_defeater(claim_id, evidence)


def _attach_defeater(claim_id: int, evidence: Iterable[dict]) -> None:
    """Write the undercutting evidence rows and the graph edge.

    Shared by both undercut entry points so the two cannot drift on the
    part that matters -- which role is written and which edge kind the
    graph gets.
    """
    from db_utils import execute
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
                _EVIDENCE_KINDS[ev["kind"]](str(ev["ref"])))
        # A distinct edge kind, not 'rests-on'. A claim does not rest
        # on the thing that defeats it, and collapsing the two would
        # make `entity explore` show a contradiction as support.
        #
        # Direction is Claim --defeated-by--> evidence, which is the
        # inverse of the `TestRun --defeats--> Claim` row in
        # CLAIMS_AND_WARRANTS.md's edge table. One relation, and the
        # implemented direction wins: every other claim edge
        # ('scoped-to', 'rests-on') leaves the claim, so emitting this
        # one the other way would make a claim's defeaters the only
        # thing `entity explore <Claim>` could not show without an
        # inbound walk. The doc's table is corrected rather than the
        # code.
        _link(_entity_id("Claim", str(claim_id)), "defeated-by", target)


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
                   authority: str = CLAIM_AUTHORITY) -> Optional[int]:
    """Project a node this module is responsible for. Returns its id.

    Was a hand-copied mirror of `EntityCommands._upsert_entity`, on the
    reasoning that "a service importing a CLI class would be the wrong
    direction". The direction was right and the copy was not: both now
    call `entity_projection`, which sits below both. Two consequences
    the copy had drifted into, and what they cost:

      * It re-stamped `observed_at` with no change detection, which the
        CLI half stopped doing on 2026-10-31 after measuring the cost —
        `entities_sync_fleet_upd` fires on ANY update of a fleet-scoped
        row and ships a cr-sqlite CRDT change to every peer. Every
        `assert_claim` rewrote its Claim node, its Commit node and each
        evidence node; `doctor entities` asserts ~45 claims per run,
        hourly.
      * It took `sync_scope` as a per-call argument defaulting to
        'fleet', with the agreement against `_SYNC_SCOPES` held together
        by a comment. The scope now comes from the one table, so adding
        an evidence kind to `_EVIDENCE_KINDS` cannot land it
        fleet-scoped by omission.

    PRESERVE, not ADOPT: this upserts a `Commit` node that `ingest git`
    owns, and asserting a claim must not relabel git's node as
    templedb's.
    """
    import entity_projection
    return entity_projection.upsert_entity(
        kind, external_ref, authority, label=label,
        on_conflict_authority=entity_projection.PRESERVE).entity_id


def _entity_id(kind: str, external_ref: str) -> Optional[int]:
    import entity_projection
    return entity_projection.entity_id(kind, external_ref)


def _link(from_id: Optional[int], kind: str, to_id: Optional[int]) -> None:
    """Refresh-or-create a claim edge, dropping unresolved endpoints.

    `entity_projection.link` keeps the lenient endpoint handling and
    adds change detection; the previous `ON CONFLICT DO UPDATE SET
    observed_at` re-stamped every existing edge on every assertion, and
    `relations_sync_fleet_upd` joins `entities` twice on every update,
    so an edge re-stamp cost more than a node one.
    """
    import entity_projection
    entity_projection.link(from_id, kind, to_id, CLAIM_AUTHORITY)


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
    # A promoted agent finding (migration 166). Labelled from
    # agent_finding_promotions rather than agent_session_sections on
    # purpose: the finding row is DELETED on retraction and the session
    # is later reaped by `ai agent gc`, so the sections table is exactly
    # the one that stops answering. The promotion row keeps the text as
    # promoted, which is also the text the claim was judged against.
    "AgentFinding": lambda ref: _agent_finding_label(ref),
}


def _agent_finding_label(ref: str) -> Optional[str]:
    """Short label for an '<session_id>/<entry_id>' finding ref."""
    try:
        from db_utils import query_one
        session_id, _, entry_id = str(ref).partition("/")
        row = query_one(
            "SELECT finding_text FROM agent_finding_promotions "
            "WHERE session_id = ? AND entry_id = ? "
            "ORDER BY promoted_at DESC LIMIT 1",
            (session_id, entry_id),
        )
        if not row or not row["finding_text"]:
            return f"finding {ref}"
        text = row["finding_text"]
        return text if len(text) <= 90 else text[:87] + "..."
    except Exception:
        return f"finding {ref}"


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
        # an invariant check ran against this machine's database. That
        # is declared once, in entity_projection.SYNC_SCOPES, and
        # machine_local_kinds_never_fleet_scope enforces it from the
        # same table — it used to be passed by hand here and merely
        # *asserted* to agree with the table.
        for ev in evidence:
            kind, ref = ev["kind"], str(ev["ref"])
            target = _entity_id(kind, ref)
            if target is None and kind in _EVIDENCE_KINDS:
                target = _upsert_entity(kind, ref, _EVIDENCE_KINDS[kind](ref))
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

    `inputs_json` is returned because a claim's statement is no longer
    the whole of its scope. A `tests-all-passed` claim now carries the
    tree digest and environment digest it was asserted under, and a
    reader who cannot see those cannot tell two claims apart that the
    UNIQUE key deliberately keeps separate.

    Known gap, deliberately not fixed here: `head` below is the newest
    commit by timestamp, project-wide and visibility-blind — the same
    guess migration 158 removed from the test runner's *pin*. It is not
    the same question (coverage asks "is this claim about the current
    revision", not "which revision did this work observe"), and
    changing it would silently re-tag every claim in the table, so it is
    named rather than quietly altered. See docs/EXECUTION_IDENTITY.md.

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
               c.inputs_json,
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
