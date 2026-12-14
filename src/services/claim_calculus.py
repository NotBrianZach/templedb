#!/usr/bin/env python3
"""The claim calculus: what a recorded claim still says, and why.

Phase 1 (`claims_service`, migration 116) records claims. This module
*reads* them, and the reading is where the work is. Migration 159 adds
the three things phase 1's flat evidence bag cannot express —
alternative justifications, claim-to-claim support, and a computed
applicability predicate — and `label()` turns the lot into a status per
claim with the derivation attached.

Six outcomes, deliberately not collapsed
----------------------------------------
Phase 1's read surface had three (`covers_head`, older, `defeated`) and
reported several genuinely different situations as one of them. The
distinctions this module keeps:

    standing       support is intact at the claim's own scope
    contested      supporting and undercutting observations coexist
                   within the surviving route(s) and neither dominates
    undercut       every route's support was cut — directly, or because
                   a claim it DEPENDS on was defeated
    contradicted   another claim declared to assert the negation is
                   itself supported. Both come out contradicted; this is
                   an inconsistency somebody must resolve, not a gap
    inapplicable   the claim's applicability predicate says the question
                   does not arise (host retired, path deleted). A third
                   truth value, not a soft false
    unknown        nothing to judge: no route has any resolvable
                   evidence, the evidence row is gone, or the support is
                   circular. "Unverifiable" and "holds" must never be
                   the same answer

and, on a second and genuinely orthogonal axis:

    covers         the claim's revision is the revision being asked about
    historical     an earlier revision. The claim is NOT false; it has
                   stopped speaking about this question. This is the
                   distinction CLAIMS_AND_WARRANTS.md's "Why there is no
                   `valid` flag" section is about, and it is why the two
                   axes are separate fields rather than one enum: a
                   `standing`/`historical` claim and an
                   `undercut`/`covers` claim are both "not green", and
                   conflating them is how an old true report comes to
                   read as a wrong one

AND and OR, and one order for both
----------------------------------
A justification is a conjunction: every part of a route must hold. A
claim is a disjunction over its justifications: one intact route is
enough. Both combine over a single five-valued strength order

    holds > contested > unverifiable > undercut > inapplicable

with AND = min and OR = max. That the same order serves both is the
reason it is an order and not two ad-hoc tables, and the two readings
that look surprising are both intended:

  * AND: min(undercut, unverifiable) = undercut. A route with one cut
    part and one unknown part is cut — the cut is the thing that was
    actually observed.
  * OR: max(unverifiable, undercut) = unverifiable. A claim with one
    unknown route and one cut route is `unknown`, because the unknown
    route might yet hold. Reporting it as `undercut` would assert a
    defeat that only one of its routes suffered.

`inapplicable` sits at the bottom so that a single moot part makes the
route moot (AND), while a claim only comes out moot when EVERY route is
(OR). The claim's own predicate is handled separately — see below.

Why rebuttal is a second pass
-----------------------------
Support is computed first, for every claim; contradiction is applied
afterwards against those results. Not recursively, and the reason is
not performance: two claims that rebut each other have no fixpoint
under a recursive reading (each defeats the other iff the other stands),
and the honest answer there is that BOTH are contradicted and a human
has to look. A recursive reading would instead pick one arbitrarily,
depending on traversal order.

Nothing here is stored
----------------------
No status column, no `valid` flag, no sweep. The same argument
CLAIMS_AND_WARRANTS.md makes for coverage applies with more force to
status: a stored status is a cache whose invalidation is exactly the
transitive closure this module computes, so storing it buys nothing and
costs an entire class of staleness bug. What migration 159 stores is
structure (routes, dependencies, predicates); what this module computes
is the reading.

See docs/CLAIMS_CALCULUS.md for the formal semantics, the comparison
with JTMS/ATMS and provenance semirings, worked examples and cost.
"""
import json
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

from logger import get_logger

logger = get_logger(__name__)

CALCULUS_AUTHORITY = "templedb"


# ── status vocabulary ────────────────────────────────────────────────
#
# Constants rather than bare strings at the call sites: these names are
# compared against each other in a dozen places and a typo in a string
# literal would silently become "not that status", which is the quiet
# direction.

STANDING = 'standing'
CONTESTED = 'contested'
UNDERCUT = 'undercut'
CONTRADICTED = 'contradicted'
INAPPLICABLE = 'inapplicable'
UNKNOWN = 'unknown'

STATUSES = (STANDING, CONTESTED, UNDERCUT, CONTRADICTED,
            INAPPLICABLE, UNKNOWN)

# Per-route verdicts. Distinct vocabulary from claim status on purpose:
# a route is never `contradicted` (rebuttal attacks conclusions, which
# only claims have) and a claim is never `unverifiable` (it is
# `unknown`, which is the reader-facing word).
HOLDS = 'holds'
UNVERIFIABLE = 'unverifiable'

VERDICTS = (HOLDS, CONTESTED, UNVERIFIABLE, UNDERCUT, INAPPLICABLE)

# The strength order. Index = strength; AND takes the min, OR the max.
_STRENGTH = {INAPPLICABLE: 0, UNDERCUT: 1, UNVERIFIABLE: 2,
             CONTESTED: 3, HOLDS: 4}

# Route verdict -> claim status. Total over VERDICTS, so a new verdict
# cannot be added without deciding what it means for a claim.
_VERDICT_TO_STATUS = {
    HOLDS: STANDING,
    CONTESTED: CONTESTED,
    UNVERIFIABLE: UNKNOWN,
    UNDERCUT: UNDERCUT,
    INAPPLICABLE: INAPPLICABLE,
}

# Coverage axis.
COVERS = 'covers'
HISTORICAL = 'historical'
HEAD_UNKNOWN = 'head-unknown'

# Applicability axis. `unknown` is first-class: a predicate nobody
# implemented, or one whose inputs are missing, must not read as
# satisfied.
APPLICABLE = 'applicable'
APPLICABILITY_UNKNOWN = 'unknown'


def _weaker(a: str, b: str) -> str:
    """AND: a conjunctive route is only as strong as its weakest part."""
    return a if _STRENGTH[a] <= _STRENGTH[b] else b


def _stronger(a: str, b: str) -> str:
    """OR: a claim is as strong as its best surviving route."""
    return a if _STRENGTH[a] >= _STRENGTH[b] else b


# ── readiness ────────────────────────────────────────────────────────

_ready_cache: Optional[bool] = None


def ready() -> bool:
    """True once migration 159 has landed.

    Same contract and same cache as `claims_service.ready()`: callers
    need "the calculus tables are not here" to be distinguishable from
    "nothing was recorded", because the two look identical from an empty
    result set and only one of them is a bug.
    """
    global _ready_cache
    if _ready_cache is None:
        try:
            from db_utils import query_one
            _ready_cache = query_one(
                "SELECT 1 AS ok FROM sqlite_master WHERE type='table' "
                "AND name='claim_justifications'") is not None
        except Exception:
            _ready_cache = False
    return _ready_cache


def _reset_ready_cache() -> None:
    """Test seam. The real cache is correct — the answer only changes
    across a restart — but a test fixture migrates a fresh database
    inside one process, which is the one case where it isn't."""
    global _ready_cache
    _ready_cache = None


# ── applicability predicates ─────────────────────────────────────────
#
# Each returns (verdict, detail) where verdict is True / False / None.
# None means "could not determine", and it is NOT an error: a predicate
# whose inputs are missing has said something real, namely that nobody
# can tell. Returning True there would be the whole bug this module
# exists to avoid, in one line.
#
# Predicates read the CURRENT world deliberately. Applicability is the
# one part of a claim that is supposed to move: a claim's scope is fixed
# forever, and whether that scope still corresponds to anything is a
# question about now.

def _ap_always(args: dict, claim: dict) -> Tuple[Optional[bool], str]:
    """Unconditionally applicable. Explicit rather than implied by the
    absence of a row: "nobody declared a predicate" and "somebody
    declared that no condition applies" are different facts, and only
    the second licenses reading a bare `standing` as unconditional."""
    return True, "no applicability condition"


def _ap_host_is_known(args: dict, claim: dict) -> Tuple[Optional[bool], str]:
    """Applicable while the host the claim is about is still in the fleet.

    The motivating case from CLAIMS_AND_WARRANTS.md: "config for host H
    builds at revision R" when H has been decommissioned. That claim is
    not false and must not be reported as defeated — the question it
    answers has stopped arising.
    """
    host = args.get('host') or claim.get('host_name')
    if not host:
        return None, ("predicate host-is-known, but neither the predicate "
                      "args nor claims.host_name names a host")
    from db_utils import query_one
    row = query_one("SELECT 1 AS ok FROM fleet_machines WHERE machine_name = ?",
                    (host,))
    if row:
        return True, f"host {host} is still a fleet machine"
    return False, f"host {host} is no longer a fleet machine"


def _ap_file_is_tracked(args: dict, claim: dict) -> Tuple[Optional[bool], str]:
    """Applicable while the path the claim is about is still tracked.

    A claim about a file that has since been deleted is about a question
    that no longer arises. Asks `project_files` rather than the
    filesystem: TempleDB's own record of what it tracks is the authority
    this claim was made against, and a missing working-tree copy is a
    checkout state, not a retirement.
    """
    path = args.get('path')
    if not path:
        return None, "predicate file-is-tracked with no 'path' in args"
    from db_utils import query_one
    row = query_one(
        "SELECT status FROM project_files WHERE project_id = ? "
        "AND file_path = ?", (claim['project_id'], path))
    if not row:
        return False, f"{path} is not tracked in this project"
    if (row['status'] or '').lower() in ('deleted', 'removed'):
        return False, f"{path} is tracked with status={row['status']}"
    return True, f"{path} is still tracked"


APPLICABILITY = {
    'always': _ap_always,
    'host-is-known': _ap_host_is_known,
    'file-is-tracked': _ap_file_is_tracked,
}
"""Registry keyed by `claim_applicability.predicate_kind`.

An unknown key resolves to APPLICABILITY_UNKNOWN rather than raising or
defaulting to applicable — a claim whose predicate was written by a
newer build than the one reading it is exactly the case where a
confident answer is wrong.
"""


# ── evidence presence ────────────────────────────────────────────────
#
# `claim_evidence` references rows in other tables by (kind, ref) and
# nothing enforces that the row still exists: test_runs and
# invariant_checks are both swept. A supporting row whose target is gone
# supports nothing, and CLAIMS_AND_WARRANTS.md is explicit that "the
# evidence row was garbage-collected" and "the warrant holds" must never
# be the same answer. A kind absent from here has UNKNOWN presence — not
# absent. Claiming a row is missing because this module has never heard
# of its table would be a fabricated defeater.

_PRESENCE_TABLES = {
    'TestRun': ('test_runs', 'id'),
    'InvariantCheck': ('invariant_checks', 'id'),
}


def _resolve_presence(evidence_rows: Iterable[dict]) -> Dict[Tuple[str, str], Optional[bool]]:
    """(kind, ref) -> True present / False gone / None unknowable.

    One query per *kind*, not per row: doctor asserts ~45 claims a run
    and `claims status` labels thousands, so a per-row existence check
    would dominate the whole pass.
    """
    from db_utils import query_all
    by_kind: Dict[str, set] = {}
    for ev in evidence_rows:
        by_kind.setdefault(ev['evidence_kind'], set()).add(str(ev['evidence_ref']))
    out: Dict[Tuple[str, str], Optional[bool]] = {}
    for kind, refs in by_kind.items():
        spec = _PRESENCE_TABLES.get(kind)
        if not spec:
            for ref in refs:
                out[(kind, ref)] = None
            continue
        table, col = spec
        refs = sorted(refs)
        found = set()
        # Chunked: SQLITE_MAX_VARIABLE_NUMBER is 999 on some builds and
        # an InvariantCheck claim set can exceed it.
        for i in range(0, len(refs), 400):
            chunk = refs[i:i + 400]
            placeholders = ','.join('?' * len(chunk))
            rows = query_all(
                'SELECT CAST("%s" AS TEXT) AS ref FROM "%s" WHERE "%s" IN (%s)'
                % (col, table, col, placeholders), tuple(chunk))
            found.update(str(r['ref']) for r in rows)
        for ref in refs:
            out[(kind, ref)] = ref in found
    return out


# ── results ──────────────────────────────────────────────────────────

class RouteLabel(NamedTuple):
    """One justification, evaluated."""
    justification_id: Optional[int]   # None = the synthesised default
    label: str
    warrant_kind: str
    independence: str
    verdict: str
    reasons: Tuple[str, ...]
    supporting: int
    undercutting: int
    missing_evidence: int
    antecedents: Tuple[int, ...]


class ClaimLabel(NamedTuple):
    """A claim's reading. `status` is the answer; the rest is the
    derivation, which is the part that makes the answer reviewable."""
    claim_id: int
    statement: str
    revision: Optional[str]
    commit_id: int
    status: str
    support_status: str        # status before the rebuttal pass
    coverage: str
    applicability: str
    applicability_detail: Optional[str]
    routes: Tuple[RouteLabel, ...]
    cycle: Tuple[int, ...]     # empty unless this claim sits on one
    rebutted_by: Tuple[int, ...]
    reasons: Tuple[str, ...]


# ── loading ──────────────────────────────────────────────────────────

def _load(claim_ids: Optional[Iterable[int]],
          project_slug: Optional[str],
          limit: int) -> Dict[str, Any]:
    """Load a claim set plus the transitive closure of its antecedents.

    The closure is why this cannot be one join: a claim's status depends
    on claims that may be outside the requested set, at unbounded depth.
    Loading is breadth-first over `claim_antecedents`, which terminates
    because the claim set is finite and each round only adds unseen ids
    — including when the dependency graph has a cycle, which is the
    point of doing it iteratively rather than recursively.
    """
    from db_utils import query_all

    where, params = [], []
    if claim_ids is not None:
        ids = sorted({int(c) for c in claim_ids})
        if not ids:
            return _empty_load()
        where.append('c.id IN (%s)' % ','.join('?' * len(ids)))
        params.extend(ids)
    if project_slug:
        where.append('p.slug = ?')
        params.append(project_slug)

    sql = """SELECT c.id, c.statement, c.project_id, c.commit_id, c.host_name,
                    c.inputs_json, c.warrant_kind, c.warrant_gloss,
                    c.asserted_by, c.report_ref, c.created_at, c.updated_at,
                    substr(vc.commit_hash, 1, 12) AS revision
               FROM claims c
               JOIN projects p ON p.id = c.project_id
               LEFT JOIN vcs_commits vc ON vc.id = c.commit_id"""
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    # DESC, so a truncating limit keeps the NEWEST claims. Ascending
    # looked tidier and was wrong in a way that only shows up at scale:
    # with 2,533 claims and the default limit of 1,000, the two claims
    # that actually carry defeaters are the two highest ids, so an
    # ascending limit returned a thousand uneventful `standing` rows and
    # reported "0 contested" — a silent cap that reads as a clean bill of
    # health. The caller is told when the cap bites; see
    # `ClaimsCommands.status`.
    sql += ' ORDER BY c.id DESC LIMIT ?'
    params.append(limit)

    claims = {r['id']: r for r in query_all(sql, tuple(params))}
    if not claims:
        return _empty_load()

    justs: Dict[int, List[dict]] = {}
    antes: Dict[int, List[dict]] = {}

    frontier = set(claims)
    rounds = 0
    while frontier:
        rounds += 1
        ph = ','.join('?' * len(frontier))
        batch = sorted(frontier)
        for r in query_all(
                "SELECT * FROM claim_justifications WHERE claim_id IN (%s) "
                "ORDER BY id" % ph, tuple(batch)):
            justs.setdefault(r['claim_id'], []).append(r)
        jids = [j['id'] for cid in batch for j in justs.get(cid, [])]
        new: set = set()
        if jids:
            for i in range(0, len(jids), 400):
                chunk = jids[i:i + 400]
                for r in query_all(
                        "SELECT * FROM claim_antecedents WHERE "
                        "justification_id IN (%s) ORDER BY id"
                        % ','.join('?' * len(chunk)), tuple(chunk)):
                    antes.setdefault(r['justification_id'], []).append(r)
                    new.add(r['antecedent_claim_id'])
        frontier = {c for c in new if c not in claims}
        if frontier:
            ph2 = ','.join('?' * len(frontier))
            for r in query_all(
                    """SELECT c.id, c.statement, c.project_id, c.commit_id,
                              c.host_name, c.inputs_json, c.warrant_kind,
                              c.warrant_gloss, c.asserted_by, c.report_ref,
                              c.created_at, c.updated_at,
                              substr(vc.commit_hash, 1, 12) AS revision
                         FROM claims c
                         LEFT JOIN vcs_commits vc ON vc.id = c.commit_id
                        WHERE c.id IN (%s)""" % ph2, tuple(sorted(frontier))):
                claims[r['id']] = r
            # Only ids that actually resolved to a claim row continue the
            # walk. A dangling antecedent (its claim was deleted) is
            # reported by the labeller as unresolvable rather than
            # silently looping here.
            frontier = {c for c in frontier if c in claims}

    all_ids = sorted(claims)
    evidence: Dict[int, List[dict]] = {}
    applic: Dict[int, dict] = {}
    contra: Dict[int, List[dict]] = {}
    seen_contra: set = set()
    for i in range(0, len(all_ids), 400):
        chunk = all_ids[i:i + 400]
        ph = ','.join('?' * len(chunk))
        for r in query_all(
                "SELECT * FROM claim_evidence WHERE claim_id IN (%s) "
                "ORDER BY id" % ph, tuple(chunk)):
            evidence.setdefault(r['claim_id'], []).append(r)
        for r in query_all(
                "SELECT * FROM claim_applicability WHERE claim_id IN (%s)"
                % ph, tuple(chunk)):
            applic[r['claim_id']] = r
        # Symmetric: a contradiction row is stored once and read from
        # both ends, so both columns are matched and both ends get the
        # other as a rebutter. Deduped by row id, because a row whose
        # two ends land in different chunks is fetched by both.
        for r in query_all(
                "SELECT * FROM claim_contradictions WHERE claim_id IN (%s) "
                "OR other_claim_id IN (%s) ORDER BY id" % (ph, ph),
                tuple(chunk) * 2):
            if r['id'] in seen_contra:
                continue
            seen_contra.add(r['id'])
            contra.setdefault(r['claim_id'], []).append(r)
            contra.setdefault(r['other_claim_id'], []).append(r)

    presence = _resolve_presence(
        [e for rows in evidence.values() for e in rows])

    return {'claims': claims, 'justifications': justs, 'antecedents': antes,
            'evidence': evidence, 'applicability': applic,
            'contradictions': contra, 'presence': presence,
            'closure_rounds': rounds}


def _empty_load() -> Dict[str, Any]:
    return {'claims': {}, 'justifications': {}, 'antecedents': {},
            'evidence': {}, 'applicability': {}, 'contradictions': {},
            'presence': {}, 'closure_rounds': 0}


# ── the labeller ─────────────────────────────────────────────────────

def label(claim_ids: Optional[Iterable[int]] = None,
          project_slug: Optional[str] = None,
          head_commit_id: Optional[int] = None,
          limit: int = 1000) -> Dict[int, ClaimLabel]:
    """Label a claim set. Returns {claim_id: ClaimLabel}.

    `head_commit_id` is REQUIRED to get a coverage answer and is not
    resolved here. CLAIMS_AND_WARRANTS.md item 4 records that three
    places already answer "what is HEAD" three different ways; this
    module declines to be the fourth. A caller that knows which revision
    it is asking about passes it, and one that does not gets
    `coverage='head-unknown'` — which is the honest label for a question
    nobody asked, rather than a silent guess that every claim is or is
    not current.

    The returned map includes antecedent claims pulled in by the closure
    even when they were not requested, because a caller that asked about
    a dependant needs its dependencies' labels to read the answer.
    """
    if not ready():
        return {}
    data = _load(claim_ids, project_slug, limit)
    if not data['claims']:
        return {}
    return _label_loaded(data, head_commit_id)


def _label_loaded(data: Dict[str, Any],
                  head_commit_id: Optional[int]) -> Dict[int, ClaimLabel]:
    claims = data['claims']
    support: Dict[int, str] = {}
    routes_by_claim: Dict[int, Tuple[RouteLabel, ...]] = {}
    reasons_by_claim: Dict[int, List[str]] = {}
    cycles: Dict[int, Tuple[int, ...]] = {}
    applicability: Dict[int, Tuple[str, Optional[str]]] = {}

    # ---- pass 0: applicability -------------------------------------
    # Computed before support so a route can inherit an antecedent's
    # inapplicability. Independent of support by construction: a
    # predicate reads the world, never another claim.
    for cid, claim in claims.items():
        applicability[cid] = _applicability_of(claim, data['applicability'].get(cid))

    # ---- pass 1: support, depth-first over antecedents -------------
    #
    # Explicit stack rather than recursion. Depth is bounded only by the
    # dependency chain, and the one input guaranteed to be adversarial
    # is a cycle — which is also why the traversal colours nodes instead
    # of tracking a visited set: a GREY (on-stack) hit is a back edge
    # and therefore a cycle, while a BLACK hit is a diamond and
    # perfectly fine.
    GREY, BLACK = 1, 2
    state: Dict[int, int] = {}

    for root in sorted(claims):
        if state.get(root):
            continue
        stack: List[List[Any]] = [[root, 0]]
        path: List[int] = [root]
        state[root] = GREY
        while stack:
            frame = stack[-1]
            cid = frame[0]
            kids = _antecedent_ids(cid, data)
            if frame[1] < len(kids):
                child = kids[frame[1]]
                frame[1] += 1
                st = state.get(child)
                if st is None:
                    if child not in claims:
                        # Dangling antecedent: the claim row is gone.
                        # Left unlabelled on purpose — `_route_verdict`
                        # reports it as unresolvable, which is a
                        # different sentence from "circular".
                        continue
                    state[child] = GREY
                    stack.append([child, 0])
                    path.append(child)
                elif st == GREY:
                    # Back edge. Everything from `child` onward on the
                    # current path is on a cycle.
                    cyc = tuple(path[path.index(child):])
                    for member in cyc:
                        cycles.setdefault(member, cyc)
                continue
            stack.pop()
            path.pop()
            state[cid] = BLACK
            routes, verdict, why = _label_one(cid, data, support,
                                              applicability)
            routes_by_claim[cid] = routes
            support[cid] = verdict
            reasons_by_claim[cid] = why

    # ---- pass 2: rebuttal ------------------------------------------
    # Against pass-1 results, never recursively. See the module
    # docstring: mutual rebuttal has no fixpoint, and the honest answer
    # is that both parties are contradicted.
    out: Dict[int, ClaimLabel] = {}
    for cid, claim in claims.items():
        base = support.get(cid, UNKNOWN)
        status = base
        reasons = list(reasons_by_claim.get(cid, ()))
        rebutters: List[int] = []
        for row in data['contradictions'].get(cid, ()):
            other = (row['other_claim_id'] if row['claim_id'] == cid
                     else row['claim_id'])
            if other == cid:
                continue
            other_status = support.get(other)
            if other_status in (STANDING, CONTESTED):
                rebutters.append(other)
                if base in (STANDING, CONTESTED):
                    status = CONTRADICTED
                    reasons.append(
                        f"claim #{other} is declared to contradict this one "
                        f"({row['note']}) and is itself {other_status}")
                else:
                    reasons.append(
                        f"claim #{other} contradicts this one and is "
                        f"{other_status}; this claim is already {base}")
            elif other_status is not None:
                reasons.append(
                    f"claim #{other} contradicts this one but is itself "
                    f"{other_status}, so it rebuts nothing")

        # Inapplicability dominates: if the question does not arise,
        # neither does the answer. Applied after support rather than
        # before so the derivation still shows what the support WAS —
        # a moot claim that was also undercut is worth seeing.
        appl, appl_detail = applicability[cid]
        if appl == INAPPLICABLE:
            status = INAPPLICABLE
            reasons.append(f"inapplicable: {appl_detail}")
        elif appl == APPLICABILITY_UNKNOWN and status == STANDING:
            # Asymmetric on purpose. An unresolved predicate cannot
            # manufacture a defeat, so it does not touch a status that
            # is already bad news; but it does block the one reading
            # that would be asserted unconditionally.
            status = UNKNOWN
            reasons.append(
                f"support holds, but applicability is undetermined: "
                f"{appl_detail}")

        if cid in cycles:
            reasons.append(
                "support is circular: claims "
                + " -> ".join(f"#{c}" for c in cycles[cid])
                + f" -> #{cycles[cid][0]}")

        out[cid] = ClaimLabel(
            claim_id=cid,
            statement=claim['statement'],
            revision=claim.get('revision'),
            commit_id=claim['commit_id'],
            status=status,
            support_status=base,
            coverage=_coverage_of(claim, head_commit_id),
            applicability=appl,
            applicability_detail=appl_detail,
            routes=routes_by_claim.get(cid, ()),
            cycle=cycles.get(cid, ()),
            rebutted_by=tuple(sorted(set(rebutters))),
            reasons=tuple(reasons),
        )
    return out


def _coverage_of(claim: dict, head_commit_id: Optional[int]) -> str:
    if head_commit_id is None:
        return HEAD_UNKNOWN
    return COVERS if claim['commit_id'] == head_commit_id else HISTORICAL


def _applicability_of(claim: dict,
                      row: Optional[dict]) -> Tuple[str, Optional[str]]:
    if not row:
        # No declared predicate. NOT the same as 'always': nobody said
        # this claim is unconditional, so the honest report is that the
        # question was never asked, and the status axis is left alone.
        return APPLICABLE, "no applicability predicate declared"
    fn = APPLICABILITY.get(row['predicate_kind'])
    if fn is None:
        return (APPLICABILITY_UNKNOWN,
                f"no checker for predicate '{row['predicate_kind']}'")
    try:
        args = json.loads(row['predicate_args_json'] or '{}')
    except Exception:
        return (APPLICABILITY_UNKNOWN,
                f"predicate '{row['predicate_kind']}' has unreadable args")
    try:
        verdict, detail = fn(args, claim)
    except Exception as e:
        # A predicate that blew up has not said the claim applies.
        logger.debug("applicability predicate %s failed: %s",
                     row['predicate_kind'], e)
        return (APPLICABILITY_UNKNOWN,
                f"predicate '{row['predicate_kind']}' raised: {e}")
    if verdict is True:
        return APPLICABLE, detail
    if verdict is False:
        return INAPPLICABLE, detail
    return APPLICABILITY_UNKNOWN, detail


def _antecedent_ids(claim_id: int, data: Dict[str, Any]) -> List[int]:
    out: List[int] = []
    for j in data['justifications'].get(claim_id, ()):
        for a in data['antecedents'].get(j['id'], ()):
            out.append(a['antecedent_claim_id'])
    return out


def _label_one(claim_id: int, data, support,
               applicability) -> Tuple[Tuple[RouteLabel, ...], str, List[str]]:
    """Evaluate one claim's routes and fold them with OR."""
    claim = data['claims'][claim_id]
    evidence = data['evidence'].get(claim_id, [])
    declared = data['justifications'].get(claim_id, [])

    routes: List[RouteLabel] = []

    # The synthesised default route: every evidence row that was never
    # assigned to a justification. Migration 159 left all 11,515 pre-159
    # rows NULL rather than backfilling, so this is the route almost
    # every claim in the database actually has — it is not a fallback.
    default_ev = [e for e in evidence if e['justification_id'] is None]

    # A defeater with nothing to be a route: `claims_service.undercut_claim`
    # and `undercut_claims_by_warrant` write into the default bag, because
    # they predate routes and cannot know which argument an observation
    # attacks. On a claim that HAS declared routes, the result is a
    # "route" made of nothing but contrary evidence — and folding that
    # with OR would discard it, since max() takes the best route and a
    # pure defeater is the worst. So it is lifted to the claim level and
    # applied to the fold instead. Without this, declaring a second
    # justification would silently neutralise every defeater doctor has
    # ever written, which is the opposite of what adding routes is for.
    free_floating = (bool(declared) and bool(default_ev)
                     and all(e['role'] == 'undercuts' for e in default_ev))

    if (default_ev and not free_floating) or not declared:
        routes.append(_route_verdict(
            justification_id=None,
            label='default',
            warrant_kind=claim['warrant_kind'],
            independence='unassessed',
            evidence=default_ev,
            antecedent_rows=(),
            data=data, support=support, applicability=applicability))

    for j in declared:
        routes.append(_route_verdict(
            justification_id=j['id'],
            label=j['label'],
            warrant_kind=j['warrant_kind'],
            independence=j['independence'],
            evidence=[e for e in evidence
                      if e['justification_id'] == j['id']],
            antecedent_rows=data['antecedents'].get(j['id'], ()),
            data=data, support=support, applicability=applicability))

    # The OR fold, seeded from the first route rather than from a
    # constant. `max`'s identity is the BOTTOM of the lattice
    # (`inapplicable`), not `unverifiable` — seeding with the latter
    # silently floors every claim at `unverifiable`, so a claim whose
    # only route was cut came out `unknown` instead of `undercut`,
    # turning a definite defeat into a gap. `routes` is never empty: the
    # default route is appended whenever there are no declared ones.
    fold = routes[0].verdict
    for r in routes[1:]:
        fold = _stronger(fold, r.verdict)

    reasons: List[str] = []
    # `best` is kept separate from `verdict`: the free-floating defeater
    # below moves the verdict to a value no route reported, and
    # attributing the claim's reasons to a route that does not have that
    # verdict would print someone else's derivation.
    best = [r for r in routes if r.verdict == fold]
    if len(routes) > 1:
        reasons.append(
            f"{len(routes)} justification(s): "
            + ", ".join(f"{r.label}={r.verdict}" for r in routes)
            + f" — strongest wins ({fold})")
        independent = [r for r in best if r.independence == 'independent']
        if fold == HOLDS and not independent:
            reasons.append(
                "no surviving route is marked independent, so the "
                "alternatives may share a cause")
    for r in best:
        reasons.extend(r.reasons)

    verdict = fold
    if free_floating:
        # Not _weaker(fold, CONTESTED): that would leave an
        # all-unverifiable claim `unverifiable` in the presence of a
        # definite contrary observation, which reads as a gap when what
        # exists is a defeat.
        verdict = CONTESTED if fold in (HOLDS, CONTESTED) else UNDERCUT
        reasons.append(
            f"{len(default_ev)} undercutting observation(s) are attached to "
            f"the claim rather than to one route (written by a producer that "
            f"predates justifications), so they apply to all "
            f"{len(routes)} of them — {fold} -> {verdict}")

    return tuple(routes), _VERDICT_TO_STATUS[verdict], reasons


def _route_verdict(*, justification_id, label, warrant_kind, independence,
                   evidence, antecedent_rows, data, support,
                   applicability) -> RouteLabel:
    """One conjunctive route: fold its parts with AND."""
    presence = data['presence']
    reasons: List[str] = []

    supporting = [e for e in evidence if e['role'] == 'supports']
    undercutting = [e for e in evidence if e['role'] == 'undercuts']

    # A supporting row whose target is gone supports nothing. Present
    # and unknown-presence rows both still count — treating "this
    # module does not know that table" as absent would fabricate a
    # defeater, which is worse than the gap it closes.
    live_supporting = [e for e in supporting
                       if presence.get((e['evidence_kind'],
                                        str(e['evidence_ref']))) is not False]
    missing = len(supporting) - len(live_supporting)
    if missing:
        reasons.append(
            f"{missing} supporting evidence row(s) no longer exist in their "
            f"own table — the warrant cannot be re-checked against them")

    # --- evidence half ---
    if undercutting and not live_supporting:
        ev_verdict = UNDERCUT
        reasons.append(
            f"{len(undercutting)} undercutting observation(s) and no "
            f"surviving support on this route")
    elif undercutting and live_supporting:
        ev_verdict = CONTESTED
        reasons.append(
            f"{len(live_supporting)} supporting and {len(undercutting)} "
            f"undercutting observation(s) coexist on this route; neither "
            f"side is given precedence, because nothing in the data says "
            f"which is later evidence and which is a stale reading")
    elif live_supporting:
        ev_verdict = HOLDS
    elif missing:
        ev_verdict = UNVERIFIABLE
    elif antecedent_rows:
        # Pure inference: the route carries no observation of its own
        # and stands entirely on other claims. Legitimate, and the AND
        # below is what decides it.
        ev_verdict = HOLDS
    else:
        ev_verdict = UNVERIFIABLE
        reasons.append(
            "no evidence and no antecedents on this route — an assertion, "
            "not an observation")

    # --- antecedent half ---
    ante_verdict = HOLDS
    ante_ids: List[int] = []
    for row in antecedent_rows:
        aid = row['antecedent_claim_id']
        ante_ids.append(aid)
        if aid not in data['claims']:
            ante_verdict = _weaker(ante_verdict, UNVERIFIABLE)
            reasons.append(
                f"antecedent claim #{aid} no longer exists, so this route "
                f"cannot be evaluated")
            continue
        st = support.get(aid)
        if st is None:
            # Unlabelled at this point means the DFS found a back edge
            # to it: circular support. An unlabelled antecedent is never
            # "assume it holds" — that is how a cycle bootstraps itself
            # into justifying its own members.
            ante_verdict = _weaker(ante_verdict, UNVERIFIABLE)
            reasons.append(
                f"antecedent claim #{aid} is part of a support cycle "
                f"through this claim, so neither grounds the other")
            continue
        appl = applicability.get(aid, (APPLICABLE, None))[0]
        if appl == INAPPLICABLE:
            ante_verdict = _weaker(ante_verdict, INAPPLICABLE)
            reasons.append(
                f"antecedent claim #{aid} is inapplicable, so this route is "
                f"about a question that does not arise")
        elif st in (UNDERCUT, CONTRADICTED):
            ante_verdict = _weaker(ante_verdict, UNDERCUT)
            reasons.append(
                f"support defeated through antecedent claim #{aid}, which "
                f"is {st}")
        elif st == UNKNOWN:
            ante_verdict = _weaker(ante_verdict, UNVERIFIABLE)
            reasons.append(
                f"antecedent claim #{aid} is unknown, so this route "
                f"inherits the gap")
        elif st == CONTESTED:
            ante_verdict = _weaker(ante_verdict, CONTESTED)
            reasons.append(
                f"antecedent claim #{aid} is contested, so this route "
                f"inherits the conflict")
        elif st == INAPPLICABLE:
            ante_verdict = _weaker(ante_verdict, INAPPLICABLE)
            reasons.append(
                f"antecedent claim #{aid} is inapplicable")

    verdict = _weaker(ev_verdict, ante_verdict)
    return RouteLabel(
        justification_id=justification_id,
        label=label,
        warrant_kind=warrant_kind,
        independence=independence,
        verdict=verdict,
        reasons=tuple(reasons),
        supporting=len(live_supporting),
        undercutting=len(undercutting),
        missing_evidence=missing,
        antecedents=tuple(ante_ids),
    )


# ── writers ──────────────────────────────────────────────────────────
#
# Best-effort in the same sense as claims_service: the calculus is a
# side-channel and a failure to record structure must not fail the work
# that produced it. Unlike the read path these DO raise on a programmer
# error (a bad claim id is an FK violation), because a silently dropped
# dependency is a wrong answer later rather than a missing one now.

def add_justification(claim_id: int,
                      label: str,
                      warrant_kind: str,
                      asserted_by: str,
                      warrant_gloss: Optional[str] = None,
                      independence: str = 'unassessed',
                      independence_note: Optional[str] = None,
                      evidence: Iterable[dict] = ()) -> Optional[int]:
    """Create or refresh an alternative route, with its evidence.

    `independence` is the asserter's judgement about whether this route
    shares a cause with the others, and it defaults to 'unassessed'
    rather than 'independent'. Two routes that quote different evidence
    can still both rest on the same stale checkout, and a calculus that
    counted them as independent would report a claim as doubly supported
    when it is supported once.
    """
    if not ready():
        return None
    from db_utils import execute, query_one
    execute(
        """INSERT INTO claim_justifications
               (claim_id, label, warrant_kind, warrant_gloss, independence,
                independence_note, asserted_by)
             VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(claim_id, label) DO UPDATE SET
               updated_at        = datetime('now'),
               warrant_kind      = excluded.warrant_kind,
               warrant_gloss     = excluded.warrant_gloss,
               independence      = excluded.independence,
               independence_note = excluded.independence_note,
               asserted_by       = excluded.asserted_by""",
        (claim_id, label, warrant_kind, warrant_gloss, independence,
         independence_note, asserted_by))
    row = query_one(
        "SELECT id FROM claim_justifications WHERE claim_id=? AND label=?",
        (claim_id, label))
    if not row:
        return None
    jid = row['id']
    attach_evidence(claim_id, jid, evidence)
    return jid


def attach_evidence(claim_id: int, justification_id: Optional[int],
                    evidence: Iterable[dict]) -> int:
    """Point evidence rows at a route. Returns how many were written.

    `justification_id=None` writes into the default route, which is what
    `claims_service.assert_claim` has always done — this is the same
    table and the same UNIQUE key, so re-attaching existing evidence
    moves it rather than duplicating it. Moving is the right default:
    an evidence row belongs to one argument, and the UNIQUE key is
    (claim_id, kind, ref) precisely so the same observation is not
    double-counted as two supports.
    """
    from db_utils import execute
    n = 0
    for ev in evidence:
        execute(
            """INSERT INTO claim_evidence
                   (claim_id, evidence_kind, evidence_ref, role,
                    evidence_hash, justification_id)
                 VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(claim_id, evidence_kind, evidence_ref)
                 DO UPDATE SET
                   observed_at      = datetime('now'),
                   role             = excluded.role,
                   evidence_hash    = excluded.evidence_hash,
                   justification_id = excluded.justification_id""",
            (claim_id, ev['kind'], str(ev['ref']), ev.get('role', 'supports'),
             ev.get('hash'), justification_id))
        n += 1
    return n


def add_antecedent(justification_id: int, antecedent_claim_id: int,
                   status_at_declaration: Optional[str] = None) -> Optional[int]:
    """Declare that a route depends on another claim.

    Does NOT refuse a write that closes a cycle, and that is deliberate.
    A cycle can be completed by a second writer who sees no cycle from
    where it stands, so write-time rejection cannot be made complete and
    would only move the failure somewhere it is harder to see. Detection
    belongs to the reader, which is total: `label()` colours the
    traversal and reports the cycle members. What this does is warn, so
    a cycle created in one process is at least loud.
    """
    if not ready():
        return None
    from db_utils import execute, query_one
    execute(
        """INSERT INTO claim_antecedents
               (justification_id, antecedent_claim_id,
                antecedent_status_at_declaration)
             VALUES (?, ?, ?)
           ON CONFLICT(justification_id, antecedent_claim_id) DO UPDATE SET
               observed_at = datetime('now'),
               antecedent_status_at_declaration =
                   COALESCE(excluded.antecedent_status_at_declaration,
                            claim_antecedents.antecedent_status_at_declaration)""",
        (justification_id, antecedent_claim_id, status_at_declaration))
    row = query_one(
        "SELECT id, (SELECT claim_id FROM claim_justifications WHERE id = ?) "
        "AS dependant FROM claim_antecedents WHERE justification_id=? "
        "AND antecedent_claim_id=?",
        (justification_id, justification_id, antecedent_claim_id))
    if not row:
        return None
    dependant = row['dependant']
    if dependant is not None:
        _mirror_dependency(dependant, antecedent_claim_id)
        labelled = label(claim_ids=[dependant])
        if labelled.get(dependant) and labelled[dependant].cycle:
            logger.warning(
                "claim #%s now has circular support: %s", dependant,
                " -> ".join(f"#{c}" for c in labelled[dependant].cycle))
    return row['id']


def declare_contradiction(claim_id: int, other_claim_id: int, note: str,
                          declared_by: str) -> Optional[int]:
    """Record that two claims cannot both hold.

    Stored once, read from both ends. The row is ordered as given rather
    than normalised to (min, max): who noticed the conflict and which
    claim they were looking at is part of the record, and the reader is
    symmetric anyway.
    """
    if not ready():
        return None
    if claim_id == other_claim_id:
        raise ValueError("a claim cannot contradict itself")
    from db_utils import execute, query_one
    execute(
        """INSERT INTO claim_contradictions
               (claim_id, other_claim_id, note, declared_by)
             VALUES (?, ?, ?, ?)
           ON CONFLICT(claim_id, other_claim_id) DO UPDATE SET
               note        = excluded.note,
               declared_by = excluded.declared_by,
               observed_at = datetime('now')""",
        (claim_id, other_claim_id, note, declared_by))
    row = query_one(
        "SELECT id FROM claim_contradictions WHERE claim_id=? "
        "AND other_claim_id=?", (claim_id, other_claim_id))
    if row:
        _mirror_contradiction(claim_id, other_claim_id)
        return row['id']
    return None


def set_applicability(claim_id: int, predicate_kind: str,
                      args: Optional[dict], declared_by: str) -> None:
    """Declare what would make this claim's question stop arising.

    An unknown `predicate_kind` is accepted. Validating against the
    registry here would make a claim undeclarable by a build older than
    the one that added the predicate, and the reader already handles it
    correctly — unknown kind resolves to applicability `unknown`, never
    to applicable.
    """
    if not ready():
        return
    from db_utils import execute
    execute(
        """INSERT INTO claim_applicability
               (claim_id, predicate_kind, predicate_args_json, declared_by)
             VALUES (?, ?, ?, ?)
           ON CONFLICT(claim_id) DO UPDATE SET
               predicate_kind      = excluded.predicate_kind,
               predicate_args_json = excluded.predicate_args_json,
               declared_by         = excluded.declared_by,
               declared_at         = datetime('now')""",
        (claim_id, predicate_kind,
         json.dumps(args) if args is not None else None, declared_by))


# ── graph mirroring ──────────────────────────────────────────────────
#
# Via entity_projection, the one writer (docs/ENTITY_PROJECTION.md).
# `link()` is the lenient variant: a Claim node is created by
# claims_service on assertion, and if it is somehow absent the edge is
# dropped rather than raising — the relational tables above are the
# authority and the graph is a projection of them.

def _mirror_dependency(dependant_claim_id: int,
                       antecedent_claim_id: int) -> None:
    """Claim --depends-on--> Claim, the edge CLAIMS_AND_WARRANTS.md
    declared and nothing ever wrote. Direction matches the doc and
    matches every other claim edge: it leaves the claim."""
    try:
        import entity_projection as ep
        ep.link(ep.entity_id('Claim', str(dependant_claim_id)), 'depends-on',
                ep.entity_id('Claim', str(antecedent_claim_id)),
                CALCULUS_AUTHORITY)
    except Exception as e:
        # Warning, not debug. The relational row is already written and
        # the calculus reads that, so the claim's status is right either
        # way — but a graph that is quietly missing `depends-on` edges is
        # the exact shape tests/test_silent_handlers.py exists to stop:
        # `entity explore` would show a claim with no dependencies and
        # nothing would say the projection failed.
        logger.warning("depends-on edge #%s -> #%s not mirrored to the "
                       "entity graph: %s", dependant_claim_id,
                       antecedent_claim_id, e)


def _mirror_contradiction(claim_id: int, other_claim_id: int) -> None:
    """Claim --contradicts--> Claim, both directions.

    The one claim edge written symmetrically, because the relation is.
    `entity explore` walks outbound, so a single direction would leave
    exactly one of the two parties unable to show the conflict it is in
    — which is the argument `_attach_defeater` makes for emitting
    defeated-by outbound, applied to a relation that genuinely has no
    preferred end.
    """
    try:
        import entity_projection as ep
        a = ep.entity_id('Claim', str(claim_id))
        b = ep.entity_id('Claim', str(other_claim_id))
        ep.link(a, 'contradicts', b, CALCULUS_AUTHORITY)
        ep.link(b, 'contradicts', a, CALCULUS_AUTHORITY)
    except Exception as e:
        logger.warning("contradicts edge #%s <-> #%s not mirrored to the "
                       "entity graph: %s", claim_id, other_claim_id, e)


# ── read helpers for the CLI ─────────────────────────────────────────

def head_commit_id(project_slug: str) -> Optional[int]:
    """The default branch's head commit, or None.

    Named, not guessed. This is one of the three definitions
    CLAIMS_AND_WARRANTS.md item 4 records — specifically
    `EntityCommands._claim_scope`'s, the branch head of the default
    branch — chosen because it is the definition the claims in the
    database were actually scoped to, so it is the one under which
    `covers` means what a reader expects. It is NOT the newest-timestamp
    guess `claims_service.coverage` uses, and callers get it from here
    so the choice is visible at one place rather than inlined into a
    query.
    """
    try:
        from db_utils import query_one
        row = query_one(
            """SELECT c.id FROM projects p
                 JOIN vcs_branches b ON b.project_id = p.id AND b.is_default = 1
                 JOIN vcs_commits c ON c.id = b.head_commit_id
                WHERE p.slug = ?""", (project_slug,))
        return row['id'] if row else None
    except Exception as e:
        logger.debug("head commit unresolved for %s: %s", project_slug, e)
        return None


def dependants_of(claim_id: int) -> List[dict]:
    """Claims that would fall with this one. The reverse walk, one hop.

    One hop rather than transitive: the point at a terminal is "who
    should I look at next", and a transitive list of a popular
    antecedent is a wall of ids nobody reads. `label()` already does the
    transitive part in the direction that matters.
    """
    if not ready():
        return []
    from db_utils import query_all
    return query_all(
        """SELECT DISTINCT j.claim_id AS id, c.statement, j.label AS route
             FROM claim_antecedents a
             JOIN claim_justifications j ON j.id = a.justification_id
             JOIN claims c ON c.id = j.claim_id
            WHERE a.antecedent_claim_id = ?
            ORDER BY j.claim_id""", (claim_id,))


def summarise(labels: Dict[int, ClaimLabel]) -> Dict[str, int]:
    """Status tally. Every status key is present even at zero, so a
    caller rendering a summary cannot silently omit a category that
    happens to be empty this run — which is how `undercuts` went
    unnoticed for 11,698 rows."""
    out = {s: 0 for s in STATUSES}
    for lab in labels.values():
        out[lab.status] = out.get(lab.status, 0) + 1
    return out
