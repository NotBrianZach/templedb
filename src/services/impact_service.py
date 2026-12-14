#!/usr/bin/env python3
"""Impact analysis: what else is implicated by a change here, and how firmly.

`templedb impact <slug> <path>` answers "if I change this, what else is
implicated?" over the entity graph (`docs/ENTITY_GRAPH_DESIGN.md`). The
engine is in this module; `src/cli/commands/impact.py` is presentation.

Three commitments shape the design, and each is a reaction to a way the
question is usually answered badly.

1. Impact is not one direction
------------------------------
A naive blast radius walks edges outward and calls the reachable set
"affected". That is wrong per edge kind, not per graph. If I change
`src/logger.py`, the files that **import** it are implicated — the
inbound direction. The symbols it **defines** are implicated — the
outbound direction. The commits that **contain** it are inbound; the
machines those commits were deployed to are two more inbound hops
followed by an outbound one.

So every traversal step is declared with the direction impact actually
flows along that relation kind (`RULES` below), and the walker consults
the declaration rather than taking a global `--direction` flag. A rule
is admissible from a node only when the node's kind matches the rule's
anchor kind, which is also what keeps the walk from wandering into
unrelated regions of a 162k-node graph.

2. Certainty is a property of the edge's derivation
---------------------------------------------------
Every edge in the graph was derived by an adapter from some authority,
and the adapters differ enormously in how much the edge licenses. A
`Machine --ran--> Generation` edge was read off nix's own generation
list. A `Symbol --calls--> Symbol` edge was matched by *name* from a
tree-sitter parse with no type resolution, so it is one same-named
method away from being wrong. Reporting both as "reachable" loses the
only thing a reader needs in order to decide whether to act.

Each rule therefore carries a `certainty` from a four-value order

    certain > likely > possible > unreliable

and a result's certainty is the **minimum over its path** — a chain is
as good as its weakest hop, and a `certain` edge downstream of a
`possible` one does not repair it.

The walk is breadth-first, so a node is reported with its *shortest*
path, not its strongest. When a node is reachable two ways the reported
certainty is the shortest route's, which is usually also the stronger
one (fewer heuristic hops) but is not guaranteed to be. Searching for
the strongest path would be a different algorithm and is not what this
is; the limitation is pinned by a test and stated in the doc.

3. A gap must be stated, not implied by absence
------------------------------------------------
This is the one that actually bites. Every measured gap in `GAPS` below
is a case where the graph's silence reads as "nothing there" and means
"we cannot see". Three of them are severe enough that an impact report
which did not name them would be actively misleading:

  * `imports` only covers **module-level** imports. TempleDB's own code
    imports lazily inside function bodies as a convention, so 293 of its
    391 indexed `.py` files are the target of **zero** inbound import
    edges. "Nobody imports this file" is almost always false.
  * `Commit --contains--> File` is missing 17.2% of the (commit, file)
    incidences that `vcs_file_states` records, concentrated in
    **deleted** paths (53% of deletions have no File entity to point
    at). History for a removed or renamed path under-reports.
  * `Deployment --targets--> Machine` exists on **1 of 537**
    deployments, because `deployment_history.target_name` holds an
    environment name ("production", "staging") far more often than a
    host. "Not deployed anywhere" is not a finding.

Each gap is reported with the layer it degrades, the measurement behind
it, and a mitigation the reader can run. Where a cheap, honest
substitute exists, it is implemented as a **bridge**: a read of the
typed table the graph edge was projected from, labelled as such in the
output so it is never confused with a graph edge. Bridges exist because
the alternative — silently merging table reads into the graph result —
would make the graph look more complete than it is.

See `docs/IMPACT_ANALYSIS.md` for the full semantics, the gap register
with its measurement queries, and the performance example.
"""
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from logger import get_logger

logger = get_logger(__name__)

IMPACT_ENGINE_VERSION = "1.0"


# ── certainty ────────────────────────────────────────────────────────
#
# Four values, strictly ordered, combined by minimum along a path. Not
# a probability: there is no calibrated base rate to multiply, and
# inventing one would dress a judgement up as a measurement. What these
# values encode is how the edge was derived, which is a fact about the
# adapter and is checkable.

CERTAIN = 'certain'          # read from the authority, or a FK in the DB
LIKELY = 'likely'            # projected from a DB table with known shortfall
POSSIBLE = 'possible'        # heuristic match (by name, by prose)
UNRELIABLE = 'unreliable'    # measured to be mostly absent or mostly wrong

CERTAINTY_ORDER = (CERTAIN, LIKELY, POSSIBLE, UNRELIABLE)
_CERTAINTY_RANK = {c: i for i, c in enumerate(CERTAINTY_ORDER)}

CERTAINTY_GLYPH = {
    CERTAIN: '✓',
    LIKELY: '~',
    POSSIBLE: '?',
    UNRELIABLE: '!',
}


def weakest(*values: Optional[str]) -> str:
    """Combine certainties along a path: the weakest hop wins.

    An unknown value is treated as `UNRELIABLE` rather than skipped —
    a hop whose provenance we cannot name is not evidence that the
    chain is sound.
    """
    floor = len(CERTAINTY_ORDER) - 1
    worst_rank = 0
    for v in values:
        rank = floor if v is None else _CERTAINTY_RANK.get(v, floor)
        worst_rank = max(worst_rank, rank)
    return CERTAINTY_ORDER[worst_rank]


# ── layers ───────────────────────────────────────────────────────────

LAYERS = ('code', 'history', 'build', 'deploy', 'evidence', 'report',
          'agent')

LAYER_GLOSS = {
    'code':     'static structure — imports, symbols, calls',
    'history':  'which commits touched this',
    'build':    'nix generations built from those commits',
    'deploy':   'deployments carrying those commits',
    'evidence': 'claims scoped to those commits and their warrants',
    'report':   'authored reports that motivated those commits',
    'agent':    'edit intents and sessions behind those commits',
}


# ── traversal rules ──────────────────────────────────────────────────

@dataclass(frozen=True)
class Rule:
    """One admissible traversal step.

    `anchor` is the entity kind the step starts from and `traverse` is
    the direction impact flows **along this relation kind** — so a rule
    is read as "from an `anchor`, walk `traverse` over `relation` to
    reach a `peer`". `reading` is a sentence about the peer, written
    from the peer's side, because that is what the output prints.
    """
    relation: str
    anchor: str
    peer: str
    traverse: str            # 'out' | 'in'
    layer: str
    certainty: str
    reading: str
    gap: Optional[str] = None     # key into GAPS


RULES: Tuple[Rule, ...] = (
    # ---- code -------------------------------------------------------
    Rule('imports', 'File', 'File', 'in', 'code', LIKELY,
         'imports this file', gap='imports-module-level-only'),
    Rule('defines', 'File', 'Symbol', 'out', 'code', CERTAIN,
         'is defined in this file'),
    # The inverse of `defines`, needed to get from an implicated Symbol
    # back to the file a reader has to open. Without it the code layer
    # reports symbols the reader then has to locate by hand.
    Rule('defines', 'Symbol', 'File', 'in', 'code', CERTAIN,
         'declares an implicated symbol'),
    Rule('calls', 'Symbol', 'Symbol', 'in', 'code', POSSIBLE,
         'calls an implicated symbol', gap='symbol-edges-name-matched'),
    Rule('uses', 'Symbol', 'Symbol', 'in', 'code', POSSIBLE,
         'uses an implicated symbol', gap='symbol-edges-name-matched'),
    Rule('inherits', 'Symbol', 'Symbol', 'in', 'code', POSSIBLE,
         'inherits from an implicated symbol',
         gap='symbol-edges-name-matched'),

    # ---- history ----------------------------------------------------
    Rule('contains', 'File', 'Commit', 'in', 'history', LIKELY,
         'touched this file', gap='contains-loses-deletions'),

    # ---- build ------------------------------------------------------
    Rule('built-from', 'Commit', 'Generation', 'in', 'build', LIKELY,
         'was built from an implicated commit'),
    Rule('ran', 'Generation', 'Machine', 'in', 'build', CERTAIN,
         'ran an implicated generation'),

    # ---- deploy -----------------------------------------------------
    Rule('from-commit', 'Commit', 'Deployment', 'in', 'deploy', LIKELY,
         'deployed an implicated commit', gap='from-commit-project-blind'),
    Rule('targets', 'Deployment', 'Machine', 'out', 'deploy', UNRELIABLE,
         'is the declared target of an implicated deployment',
         gap='targets-is-mostly-absent'),

    # ---- evidence ---------------------------------------------------
    Rule('scoped-to', 'Commit', 'Claim', 'in', 'evidence', CERTAIN,
         'is scoped to an implicated commit'),
    Rule('rests-on', 'Claim', 'InvariantCheck', 'out', 'evidence', CERTAIN,
         'is the evidence an implicated claim rests on'),
    Rule('defeated-by', 'Claim', 'InvariantCheck', 'out', 'evidence', CERTAIN,
         'defeats an implicated claim'),

    # ---- report -----------------------------------------------------
    Rule('motivated', 'Commit', 'Report', 'in', 'report', POSSIBLE,
         'motivated an implicated commit', gap='motivated-is-auto-detected'),

    # ---- agent ------------------------------------------------------
    Rule('applied-to', 'Commit', 'EditIntent', 'in', 'agent', CERTAIN,
         'was applied as an implicated commit'),
    Rule('proposed', 'EditIntent', 'Session', 'in', 'agent', CERTAIN,
         'proposed an implicated edit intent'),
    Rule('proposed', 'EditIntent', 'AgentSession', 'in', 'agent', CERTAIN,
         'proposed an implicated edit intent'),
    Rule('opened', 'Session', 'Checkout', 'out', 'agent', CERTAIN,
         'is the workspace of an implicated session'),
)

# Index the rules by the kind they may fire from. The walk consults this
# rather than scanning all rules per node, and — more importantly — it is
# what bounds the walk: a `ToolCall` node has no rules, so the 91,475
# `invoked` edges are not reachable from any impact query.
_RULES_BY_ANCHOR: Dict[str, List[Rule]] = {}
for _r in RULES:
    _RULES_BY_ANCHOR.setdefault(_r.anchor, []).append(_r)


# ── layer reachability ───────────────────────────────────────────────
#
# A layer filter does not merely *thin* the result; it can make a layer
# unreachable outright. Every layer below `code` is entered through a
# Commit, and the only route from a File to a Commit is the `contains`
# rule, which lives in `history`. So `--layer evidence` from a path seed
# can reach nothing at all — not because nothing is implicated, but
# because the single edge that would get there was filtered out.
#
# The first version of this engine reported that case as
#
#     0 implicated node(s) … no truncation: every admissible edge
#     within depth 4 was followed
#
# which is literally true and reads as "nothing is implicated". That is
# the exact failure this command is organised against, committed by the
# command itself: silence standing in for a gap. Reachability is
# therefore computed from the rule table up front, before any query, and
# an unreachable layer is named along with the layers that would have to
# be enabled for it to become reachable.
#
# This is a property of RULES and the seed kinds alone — no database is
# touched — so it is equally valid when the walk returns nothing because
# the graph really is empty there.

def layer_reachability(
        seed_kinds: Sequence[str],
        layer_set: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Which requested layers can a walk from `seed_kinds` actually enter?

    Returns a dict with `requested`, `reachable`, and `unreachable` — the
    last being a list of `{'layer', 'requires', 'reason'}`, where
    `requires` names the *additional* layers that would have to be
    enabled. An empty `requires` means the layer is unreachable from
    these seed kinds however the filter is set, which is a statement
    about the seed, not about the flag.
    """
    requested = sorted(layer_set) if layer_set else list(LAYERS)

    def _closure(allowed: Optional[Set[str]]) -> Dict[str, Set[str]]:
        """kind -> the layers traversed on the first route that reached it."""
        seen: Dict[str, Set[str]] = {k: set() for k in seed_kinds}
        frontier = list(seed_kinds)
        while frontier:
            nxt = []
            for kind in frontier:
                for rule in _RULES_BY_ANCHOR.get(kind, ()):
                    if allowed is not None and rule.layer not in allowed:
                        continue
                    used = seen[kind] | {rule.layer}
                    if rule.peer not in seen:
                        seen[rule.peer] = used
                        nxt.append(rule.peer)
            frontier = nxt
        return seen

    def _layers_entered(closure: Dict[str, Set[str]],
                        allowed: Optional[Set[str]]) -> Set[str]:
        """Layers with at least one rule that can actually fire."""
        entered = set()
        for kind in closure:
            for rule in _RULES_BY_ANCHOR.get(kind, ()):
                if allowed is not None and rule.layer not in allowed:
                    continue
                entered.add(rule.layer)
        return entered

    filtered = _closure(layer_set)
    reachable = _layers_entered(filtered, layer_set)
    unfiltered = _closure(None)

    unreachable: List[Dict[str, Any]] = []
    for layer in requested:
        if layer in reachable:
            continue
        # Cheapest set of extra layers that would open this one up.
        best: Optional[Set[str]] = None
        for rule in RULES:
            if rule.layer != layer or rule.anchor not in unfiltered:
                continue
            need = (unfiltered[rule.anchor] | {layer}) - (layer_set or set())
            if best is None or len(need) < len(best):
                best = need
        requires = sorted(b for b in (best or ()) if b != layer)
        if requires:
            reason = (f"every route into `{layer}` from "
                      f"{'/'.join(sorted(set(seed_kinds)))} passes through "
                      + ', '.join(f"`{r}`" for r in requires))
        else:
            reason = (f"no rule in `{layer}` starts from "
                      f"{'/'.join(sorted(set(seed_kinds))) or 'the seed'} "
                      f"or from any kind reachable from it")
        unreachable.append({
            'layer': layer,
            'requires': requires,
            'reason': reason,
        })

    return {
        'requested': requested,
        'reachable': sorted(reachable),
        'unreachable': unreachable,
    }


# ── the gap register ─────────────────────────────────────────────────
#
# Every entry is a case where the graph's silence does not mean absence.
# `measured` is the query that produced the number, verbatim, so the
# claim is re-checkable rather than folklore — the numbers drift and the
# shape is the durable part. `mitigation` is something the reader can
# actually run.

@dataclass(frozen=True)
class Gap:
    code: str
    layers: Tuple[str, ...]
    statement: str
    measured: str
    measured_at: str
    mitigation: str


GAPS: Dict[str, Gap] = {g.code: g for g in (
    Gap(
        code='imports-module-level-only',
        layers=('code',),
        statement=(
            "The `imports` edge covers module-level imports only. "
            "TempleDB's own code imports lazily inside function bodies "
            "as a convention, so 'no inbound imports' usually means "
            "'not visible to the adapter', not 'nothing imports this'."
        ),
        measured=(
            "98 of 391 templedb `.py` File entities are the target of "
            "any inbound `imports` edge (25%). Spot-check: "
            "src/services/claims_service.py has 0 inbound import edges "
            "while src/cli/commands/claims.py imports `coverage` and "
            "`ready` from it inside `ClaimsCommands.list`."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "templedb search content '<module name>' — or read the "
            "`textual` bridge rows below, which are exactly this search "
            "run for you and labelled as unparsed."
        ),
    ),
    Gap(
        code='symbol-edges-name-matched',
        layers=('code',),
        statement=(
            "`calls`, `uses` and `inherits` are matched by *name* "
            "against the importing file's import map, with no type "
            "resolution. Two same-named methods on different classes "
            "are one node to this layer."
        ),
        measured=(
            "All 6,882 `calls`, 18,088 `uses` and 146 `inherits` edges "
            "come from source_authority='python' (tree-sitter), whose "
            "resolver matches a bare Name or an attribute root against "
            "imports_map — see entity.py `_resolve_relative_import` and "
            "the call-resolution pass around line 1035."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "Confirm each symbol hit against the file before acting: "
            "templedb graph callers <slug> <symbol>."
        ),
    ),
    Gap(
        code='contains-loses-deletions',
        layers=('history', 'build', 'deploy', 'evidence', 'report',
                'agent'),
        statement=(
            "`Commit --contains--> File` cannot be written when the "
            "File entity does not exist, which is the normal case for a "
            "path that was later deleted. Every layer downstream of "
            "history inherits the shortfall, because they are all "
            "reached through a Commit."
        ),
        measured=(
            "10,197 distinct (commit, file_path) incidences in "
            "vcs_file_states vs 8,405 `contains` edges = 17.2% absent. "
            "Of 1,892 'deleted' incidences, 998 (53%) have no File "
            "entity to point at; of 4,818 'modified', only 217 (4.5%)."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "The `history` layer runs the vcs_file_states bridge "
            "alongside the graph read and reports the difference as "
            "`commits_missing_from_graph`. A nonzero value there is this "
            "gap, quantified for your path."
        ),
    ),
    Gap(
        code='from-commit-project-blind',
        layers=('deploy',),
        statement=(
            "`Deployment --from-commit--> Commit` is resolved from "
            "deployment_history.commit_hash by hash prefix without "
            "constraining the project, so a short hash shared by two "
            "projects would attach to whichever matched first."
        ),
        measured=(
            "43 `from-commit` edges against 537 deployment_history rows; "
            "only 44 of those rows carry a commit_hash at all. No "
            "collision has occurred — the risk is latent and unmonitored."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "Check the Deployment's own project before acting: "
            "templedb entity explore Deployment/<id>."
        ),
    ),
    Gap(
        code='targets-is-mostly-absent',
        layers=('deploy',),
        statement=(
            "`Deployment --targets--> Machine` exists on 1 of 537 "
            "deployments. deployment_history.target_name holds an "
            "*environment* name far more often than a host, and the "
            "adapter can only emit the edge when the name happens to "
            "match a Machine. An empty machine list is not a finding."
        ),
        measured=(
            "537 Deployment entities, 1 `targets` edge. target_name "
            "distribution: production 412, staging 90, default 27, "
            "dev 6, zMothership2 1, staging-frontend 1."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "The deploy layer runs the deployment_history bridge and "
            "prints target_name verbatim, marking whether it resolves "
            "to a Machine entity. Then: templedb reconcile machine <h>."
        ),
    ),
    Gap(
        code='motivated-is-auto-detected',
        layers=('report',),
        statement=(
            "`Report --motivated--> Commit` is mostly auto-detected from "
            "commit-message prose and carries no confidence on the edge. "
            "The confidence lives in report_implementations."
        ),
        measured=(
            "91 report_implementations rows, 87 of them "
            "confidence='auto-detected'; 19 `motivated` edges in the "
            "graph."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "The report layer bridges to report_implementations and "
            "prints the confidence per link. Promote a correct one with "
            "templedb entity report-confirm <id>."
        ),
    ),
    Gap(
        code='no-editintent-file-edge',
        layers=('agent',),
        statement=(
            "ENTITY_GRAPH_DESIGN.md describes EditIntent as the span "
            "`Session <- EditIntent -> File`, but only the Session leg "
            "is projected. There is no EditIntent-to-File relation of "
            "any kind, so the graph cannot answer 'who is editing this "
            "file right now' at all."
        ),
        measured=(
            "Relation kinds between EditIntent and File: none. "
            "edit_intents.file_path is the only link and it is a TEXT "
            "column, not an edge."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "The agent layer bridges through edit_intents.file_path. "
            "The graph half of this question stays unanswerable until "
            "the File leg is projected."
        ),
    ),
    Gap(
        code='scip-is-stale',
        layers=('code',),
        statement=(
            "The `scip` adapter last ran 2026-10-06 and writes Symbol "
            "entities into the same UNIQUE(kind, external_ref) namespace "
            "as the python adapter with no authority discriminator. For "
            "a non-Python file the code layer is reporting October."
        ),
        measured=(
            "ingestion_runs: scip last started_at 2026-10-06 16:52:10 "
            "across 22 runs, against ~1,340 runs for every hourly "
            "adapter."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "Treat code-layer results for .ts/.tsx/.js paths as dated. "
            "Freshness per adapter is printed in every impact report."
        ),
    ),
    Gap(
        code='graph-is-a-projection',
        layers=('code', 'history', 'build', 'deploy', 'evidence', 'report',
                'agent'),
        statement=(
            "`ingest` is layer 2 for seven of nine adapters: it reads "
            "TempleDB's own tables, not the authority. A fresh ingest "
            "means the graph matches the tables, NOT that it matches "
            "git. Impact analysis inherits this exactly."
        ),
        measured=(
            "docs/INGEST_ADAPTERS.md, measured against entity.py: only "
            "`nix` (probes nix-store) and `scip` (reads .scip files) "
            "observe an authority directly."
        ),
        measured_at='2026-12-14',
        mitigation=(
            "templedb doctor entities / templedb reconcile machine "
            "<name> are the only commands that interrogate an authority."
        ),
    ),
)}


# ── result types ─────────────────────────────────────────────────────

@dataclass
class Hop:
    """One step of a path, as taken."""
    relation: str
    direction: str           # 'out' | 'in'
    from_ref: str
    to_ref: str
    certainty: str
    reading: str
    via: str = 'graph'       # 'graph' | 'bridge:<name>'
    gap: Optional[str] = None

    def arrow(self) -> str:
        return (f"-[{self.relation}]->" if self.direction == 'out'
                else f"<-[{self.relation}]-")

    def to_dict(self) -> Dict[str, Any]:
        return {
            'relation': self.relation,
            'direction': self.direction,
            'from': self.from_ref,
            'to': self.to_ref,
            'certainty': self.certainty,
            'reading': self.reading,
            'via': self.via,
            'gap': self.gap,
        }


@dataclass
class Node:
    """One implicated entity, with the path that implicated it."""
    kind: str
    ref: str
    label: Optional[str]
    authority: Optional[str]
    observed_at: Optional[str]
    layer: str
    distance: int
    certainty: str
    path: List[Hop] = field(default_factory=list)
    hidden_edges: int = 0           # fan-out truncated AT this node
    notes: List[str] = field(default_factory=list)

    @property
    def qualified(self) -> str:
        return f"{self.kind}/{self.ref}"

    def path_str(self) -> str:
        if not self.path:
            return '(seed)'
        return ' '.join(h.arrow() for h in self.path)

    def gaps(self) -> List[str]:
        return [h.gap for h in self.path if h.gap]

    def to_dict(self) -> Dict[str, Any]:
        return {
            'kind': self.kind,
            'ref': self.ref,
            'label': self.label,
            'source_authority': self.authority,
            'observed_at': self.observed_at,
            'layer': self.layer,
            'distance': self.distance,
            'certainty': self.certainty,
            'path': [h.to_dict() for h in self.path],
            'path_compact': self.path_str(),
            'hidden_edges': self.hidden_edges,
            'gaps': self.gaps(),
            'notes': self.notes,
        }


@dataclass
class Seed:
    kind: str
    ref: str
    exists: bool
    resolved_from: str              # how the user named it
    note: Optional[str] = None

    @property
    def qualified(self) -> str:
        return f"{self.kind}/{self.ref}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            'kind': self.kind, 'ref': self.ref, 'exists': self.exists,
            'resolved_from': self.resolved_from, 'note': self.note,
        }


@dataclass
class Recommendation:
    command: str
    why: str
    layer: str

    def to_dict(self) -> Dict[str, Any]:
        return {'command': self.command, 'why': self.why,
                'layer': self.layer}


@dataclass
class Truncation:
    """What the walk did not show, named rather than implied."""
    fanout_limit: int
    node_budget: int
    depth_limit: int
    capped_nodes: List[Dict[str, Any]] = field(default_factory=list)
    budget_exhausted: bool = False
    frontier_unexpanded: int = 0

    @property
    def any(self) -> bool:
        return bool(self.capped_nodes) or self.budget_exhausted \
            or self.frontier_unexpanded > 0

    def hidden_total(self) -> int:
        return sum(c['hidden'] for c in self.capped_nodes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'any': self.any,
            'fanout_limit': self.fanout_limit,
            'node_budget': self.node_budget,
            'depth_limit': self.depth_limit,
            'capped_nodes': self.capped_nodes,
            'hidden_edges_total': self.hidden_total(),
            'budget_exhausted': self.budget_exhausted,
            'frontier_unexpanded': self.frontier_unexpanded,
        }


@dataclass
class ImpactResult:
    seeds: List[Seed]
    nodes: List[Node]
    cycles: List[List[str]]
    truncation: Truncation
    gaps: List[Gap]
    freshness: Dict[str, Optional[str]]
    recommendations: List[Recommendation]
    stats: Dict[str, Any]
    bridges: Dict[str, Any]
    reachability: Dict[str, Any] = field(
        default_factory=lambda: {'requested': list(LAYERS),
                                 'reachable': list(LAYERS),
                                 'unreachable': []})

    def by_layer(self) -> Dict[str, List[Node]]:
        out: Dict[str, List[Node]] = {}
        for n in self.nodes:
            out.setdefault(n.layer, []).append(n)
        for v in out.values():
            v.sort(key=lambda n: (_CERTAINTY_RANK.get(n.certainty, 9),
                                  n.distance, n.kind, n.ref))
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            'engine_version': IMPACT_ENGINE_VERSION,
            'seeds': [s.to_dict() for s in self.seeds],
            'layers': {
                layer: {
                    'gloss': LAYER_GLOSS[layer],
                    'nodes': [n.to_dict() for n in nodes],
                }
                for layer, nodes in self.by_layer().items()
            },
            'nodes': [n.to_dict() for n in self.nodes],
            'cycles': self.cycles,
            'truncation': self.truncation.to_dict(),
            'gaps': [
                {
                    'code': g.code, 'layers': list(g.layers),
                    'statement': g.statement, 'measured': g.measured,
                    'measured_at': g.measured_at,
                    'mitigation': g.mitigation,
                }
                for g in self.gaps
            ],
            'freshness': self.freshness,
            'bridges': self.bridges,
            'reachability': self.reachability,
            'recommendations': [r.to_dict() for r in self.recommendations],
            'stats': self.stats,
        }


# ── seed resolution ──────────────────────────────────────────────────

def resolve_path_seed(slug: str, path: str) -> Seed:
    """`<slug>` + `<path>` → the File node, by the git adapter's encoding.

    The encoding is `<slug>/<path>` — see entity_projection. Worth being
    explicit about because `_ingest_mirrors` once keyed File as
    `<slug>:<path>` instead and created 1,968 phantom nodes that
    nothing could reach.
    """
    from db_utils import query_one
    path = path.lstrip('./')
    ref = f"{slug}/{path}"
    row = query_one(
        "SELECT id FROM entities WHERE kind='File' AND external_ref=?",
        (ref,))
    note = None
    if not row:
        tracked = query_one(
            """SELECT pf.id FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                WHERE p.slug = ? AND pf.file_path = ?""",
            (slug, path))
        if tracked:
            note = ("tracked in project_files but absent from the entity "
                    "graph — run `templedb ingest git`")
        else:
            note = "no such tracked path in this project"
    return Seed('File', ref, bool(row), f"{slug} {path}", note)


def resolve_symbol_seed(slug: str, symbol: str) -> Seed:
    """A Symbol seed. Accepts a full ref or a bare name.

    A bare name is resolved by suffix match on `:<name>`, which is
    ambiguous by construction — the same function name in two files is
    two nodes. When it is ambiguous the seed says so rather than
    picking one silently.
    """
    from db_utils import query_one, query_all, like_escape
    if symbol.count(':') >= 2:
        row = query_one(
            "SELECT id FROM entities WHERE kind='Symbol' AND external_ref=?",
            (symbol,))
        return Seed('Symbol', symbol, bool(row), symbol,
                    None if row else 'no such Symbol entity')
    pattern = f"{like_escape(slug)}:%:{like_escape(symbol)}"
    rows = query_all(
        """SELECT external_ref FROM entities
            WHERE kind='Symbol' AND external_ref LIKE ? ESCAPE '\\'
            ORDER BY external_ref LIMIT 6""",
        (pattern,))
    if not rows:
        return Seed('Symbol', f"{slug}:?:{symbol}", False, symbol,
                    'no Symbol entity with that name in this project')
    note = None
    if len(rows) > 1:
        others = ', '.join(r['external_ref'] for r in rows[1:])
        note = (f"{len(rows)} symbols share this name; analysing the "
                f"first. Others: {others}")
    return Seed('Symbol', rows[0]['external_ref'], True, symbol, note)


def resolve_commit_seed(slug: str, commit: str) -> Seed:
    """A Commit seed from a hash or prefix, constrained to the project.

    Constrained deliberately: `provenance commit` matches `'%/' || hash`
    across every project, which is the project-blind shape that
    `from-commit` also has. A prefix that matches two projects should
    not resolve to whichever row the planner reached first.
    """
    from db_utils import query_one, query_all, like_escape
    ref = commit if commit.startswith(f"{slug}/") else f"{slug}/{commit}"
    row = query_one(
        "SELECT id FROM entities WHERE kind='Commit' AND external_ref=?",
        (ref,))
    if row:
        return Seed('Commit', ref, True, commit)
    bare = ref.split('/', 1)[1]
    rows = query_all(
        """SELECT external_ref FROM entities
            WHERE kind='Commit' AND external_ref LIKE ? ESCAPE '\\'
            ORDER BY external_ref LIMIT 6""",
        (f"{like_escape(slug)}/{like_escape(bare)}%",))
    if not rows:
        return Seed('Commit', ref, False, commit,
                    'no Commit entity with that hash in this project')
    note = None
    if len(rows) > 1:
        note = (f"{len(rows)} commits share this prefix; analysing the "
                f"first — give more characters")
    return Seed('Commit', rows[0]['external_ref'], True, commit, note)


def resolve_entity_seed(spec: str) -> Seed:
    """`<Kind>/<ref>` verbatim, for kinds the other helpers don't cover."""
    from db_utils import query_one
    kind, sep, ref = spec.partition('/')
    if not sep:
        return Seed(spec, '', False, spec,
                    "expected `<Kind>/<ref>`, e.g. `Claim/2604`")
    row = query_one(
        "SELECT id FROM entities WHERE kind=? AND external_ref=?",
        (kind, ref))
    return Seed(kind, ref, bool(row), spec,
                None if row else f"no such entity: {spec}")


def changed_paths(slug: str, workspace: str) -> Tuple[List[str], List[str]]:
    """Paths in `workspace` that differ from the DB's current snapshot.

    Returns `(changed, notes)`. Compares the sha256 of each tracked
    file on disk against `file_contents.content_hash` where
    `is_current = 1`, and counts a tracked path absent from the
    workspace as changed (a deletion is a change with impact).

    Deliberately self-contained rather than reusing CommitCommand's
    `_scan_changes`: that method is a private CLI method whose return
    shape is tuned for committing, and importing a CLI class into a
    service is the wrong direction (the same reasoning that got
    `claims_service`'s hand-copied `_upsert_entity` retired).
    """
    import hashlib
    from pathlib import Path
    from db_utils import query_all

    rows = query_all(
        """SELECT pf.file_path, fc.content_hash
             FROM project_files pf
             JOIN projects p ON p.id = pf.project_id
             LEFT JOIN file_contents fc
                    ON fc.file_id = pf.id AND fc.is_current = 1
            WHERE p.slug = ?""",
        (slug,))
    if not rows:
        return [], [f"project '{slug}' has no tracked files"]

    root = Path(workspace)
    changed: List[str] = []
    notes: List[str] = []
    missing = 0
    for r in rows:
        disk = root / r['file_path']
        if not disk.exists():
            missing += 1
            changed.append(r['file_path'])
            continue
        if r['content_hash'] is None:
            notes.append(f"{r['file_path']}: no current snapshot in the DB")
            changed.append(r['file_path'])
            continue
        try:
            got = hashlib.sha256(disk.read_bytes()).hexdigest()
        except OSError as exc:
            notes.append(f"{r['file_path']}: unreadable ({exc})")
            continue
        if got != r['content_hash']:
            changed.append(r['file_path'])

    if missing and missing >= max(10, len(rows) // 2):
        # The same shape as commit's mass-deletion guard, and for the
        # same reason: this nearly always means the wrong directory was
        # handed in, not that the tree really lost half its files.
        notes.append(
            f"{missing} of {len(rows)} tracked files are absent from "
            f"{workspace} — that usually means the path is a parent of "
            f"the session workspace rather than the workspace itself")
    return sorted(set(changed)), notes


# ── the walk ─────────────────────────────────────────────────────────

class _Walker:
    """Breadth-first over RULES, with exact per-node truncation.

    One indexed query per (node, rule) rather than one batched query per
    rule per level. The batched form cannot report *which* node was
    capped, and "some edges were hidden somewhere" is the kind of
    truncation notice that reads as no notice at all. Node count is
    bounded by `node_budget`, so the query count is bounded by
    `node_budget * max_rules_per_kind` — measured in
    docs/IMPACT_ANALYSIS.md.
    """

    def __init__(self, depth: int, fanout: int, node_budget: int,
                 layers: Optional[Set[str]] = None):
        self.depth = depth
        self.fanout = fanout
        self.node_budget = node_budget
        self.layers = layers
        self.queries = 0
        self.truncation = Truncation(fanout, node_budget, depth)
        self.cycles: List[List[str]] = []

    def _edges(self, entity_id: int, rule: Rule
               ) -> Tuple[List[Dict[str, Any]], int]:
        """One hop over one rule. Returns (rows, hidden_count).

        Truncation is detected by asking for `fanout + 1` and discarding
        the extra, which is the only way to tell "exactly `fanout` edges
        exist" from "more than `fanout` exist". The ORDER BY makes a
        capped read a reproducible prefix of the uncapped one; without
        it two runs of the same query can print a different slice.

        `CROSS JOIN` is doing real work here and is not stylistic. It is
        SQLite's documented barrier against join reordering, and without
        it the planner reads `ORDER BY e.kind, e.external_ref` as an
        invitation to drive the query from `entities` through
        `sqlite_autoindex_entities_1 (kind, external_ref)` — which
        avoids a sort by walking *every entity of that kind* in ref
        order and probing `relations` for each. For `Symbol` that is
        23,297 rows scanned to return one, and it is the whole of what
        made a hop cost ~10 ms:

            EXPLAIN QUERY PLAN, plain JOIN
              SEARCH e USING INDEX sqlite_autoindex_entities_1 (kind=?)
              SEARCH r USING COVERING INDEX … (from_entity_id=? …)

            CROSS JOIN
              SEARCH r USING INDEX idx_relations_to (to_entity_id=? AND kind=?)
              SEARCH e USING INTEGER PRIMARY KEY (rowid=?)
              USE TEMP B-TREE FOR ORDER BY

        Measured on a quiet copy of the live DB (162k entities / 173k
        relations), 50 iterations: `Symbol <-calls- Symbol` went
        11.743 ms -> 0.064 ms (183x) and `File <-imports- File`
        1.04 ms -> 0.234 ms. Same rows, same order — the temp B-tree
        sorts the handful of rows the relation actually has instead of
        the index scan avoiding a sort by reading the whole kind.

        This also retires an explanation that was wrong: the first
        version of docs/IMPACT_ANALYSIS.md attributed the ~12 ms/query
        to WAL contention on a busy database and told the reader to
        benchmark against a quiet copy. A quiet copy measured
        10.463 ms/query against the live DB's 11.575 — i.e. the
        contention theory accounted for about 10% of a cost that was
        99% query plan. The lesson generalises: a per-query number
        needs an EXPLAIN before it gets an explanation.
        """
        from db_utils import query_all
        if rule.traverse == 'out':
            anchor_col, peer_col = 'r.from_entity_id', 'r.to_entity_id'
        else:
            anchor_col, peer_col = 'r.to_entity_id', 'r.from_entity_id'
        self.queries += 1
        rows = query_all(
            f"""SELECT e.id, e.kind, e.external_ref, e.label,
                       e.source_authority, e.observed_at
                  FROM relations r
                  CROSS JOIN entities e ON e.id = {peer_col}
                 WHERE {anchor_col} = ? AND r.kind = ? AND e.kind = ?
                 ORDER BY e.kind, e.external_ref
                 LIMIT ?""",
            (entity_id, rule.relation, rule.peer, self.fanout + 1))
        hidden = 0
        if len(rows) > self.fanout:
            hidden = 1          # at least one; exact count below
            rows = rows[:self.fanout]
        if hidden:
            total = query_all(
                f"""SELECT COUNT(*) AS n
                      FROM relations r
                      CROSS JOIN entities e ON e.id = {peer_col}
                     WHERE {anchor_col} = ? AND r.kind = ? AND e.kind = ?""",
                (entity_id, rule.relation, rule.peer))
            self.queries += 1
            hidden = max(0, total[0]['n'] - self.fanout)
        return rows, hidden

    def walk(self, seeds: Sequence[Tuple[int, Seed]]) -> List[Node]:
        """BFS from resolved seeds. Seeds themselves are not results."""
        results: Dict[int, Node] = {}
        seed_ids = {eid for eid, _ in seeds}
        # ref-by-id for cycle reporting, seeded with the seeds
        ref_of: Dict[int, str] = {eid: s.qualified for eid, s in seeds}
        parent: Dict[int, Optional[int]] = {eid: None for eid in seed_ids}
        visited: Set[int] = set(seed_ids)
        frontier: List[Tuple[int, Seed, List[Hop]]] = [
            (eid, s, []) for eid, s in seeds]

        for distance in range(1, self.depth + 1):
            if not frontier:
                break
            next_frontier: List[Tuple[int, Any, List[Hop]]] = []
            for eid, origin, path in frontier:
                # `origin` is a Seed on the first level and a Node after;
                # both carry `.kind` and `.qualified`, which is the whole
                # interface the walk needs from either.
                kind, from_ref = origin.kind, origin.qualified
                arrived_by = path[-1] if path else None
                for rule in _RULES_BY_ANCHOR.get(kind, ()):
                    if self.layers and rule.layer not in self.layers:
                        continue
                    # Never walk straight back out along the edge we came
                    # in on. `defines` is declared in both directions
                    # (File→Symbol to find what a file declares, and
                    # Symbol→File to locate an implicated symbol), so
                    # without this every single `defines` hop closed a
                    # two-node loop and the cycle report filled up with
                    # 13 instances of "this file defines a symbol that is
                    # defined in this file". A real cycle still reports;
                    # an inverse-rule pair is not one.
                    if (arrived_by is not None
                            and arrived_by.relation == rule.relation
                            and arrived_by.direction != rule.traverse):
                        continue
                    rows, hidden = self._edges(eid, rule)
                    if hidden:
                        self.truncation.capped_nodes.append({
                            'node': from_ref,
                            'relation': rule.relation,
                            'direction': rule.traverse,
                            'shown': self.fanout,
                            'hidden': hidden,
                        })
                    for row in rows:
                        peer_id = row['id']
                        peer_ref = f"{row['kind']}/{row['external_ref']}"
                        ref_of[peer_id] = peer_ref
                        hop = Hop(
                            relation=rule.relation,
                            direction=rule.traverse,
                            from_ref=from_ref,
                            to_ref=peer_ref,
                            certainty=rule.certainty,
                            reading=rule.reading,
                            gap=rule.gap,
                        )
                        if peer_id in visited:
                            cyc = self._cycle_through(
                                peer_id, eid, parent, ref_of)
                            if cyc:
                                self.cycles.append(cyc)
                            continue
                        if len(results) >= self.node_budget:
                            self.truncation.budget_exhausted = True
                            continue
                        visited.add(peer_id)
                        parent[peer_id] = eid
                        node = Node(
                            kind=row['kind'],
                            ref=row['external_ref'],
                            label=row['label'],
                            authority=row['source_authority'],
                            observed_at=row['observed_at'],
                            layer=rule.layer,
                            distance=distance,
                            certainty=weakest(*[h.certainty for h in path],
                                              rule.certainty),
                            path=path + [hop],
                            hidden_edges=0,
                        )
                        results[peer_id] = node
                        next_frontier.append((peer_id, node, node.path))
            if self.truncation.budget_exhausted:
                self.truncation.frontier_unexpanded = len(next_frontier)
                break
            frontier = next_frontier
        else:
            # Loop finished without `break`: the depth limit is what
            # stopped us, and whatever is in `frontier` was never
            # expanded. Saying so is the difference between "the graph
            # ends here" and "we stopped looking".
            self.truncation.frontier_unexpanded = len(frontier)

        # Attribute per-node hidden counts back onto the nodes.
        by_ref = {n.qualified: n for n in results.values()}
        for cap in self.truncation.capped_nodes:
            node = by_ref.get(cap['node'])
            if node:
                node.hidden_edges += cap['hidden']
        return list(results.values())

    @staticmethod
    def _cycle_through(peer_id: int, from_id: int,
                       parent: Dict[int, Optional[int]],
                       ref_of: Dict[int, str]) -> Optional[List[str]]:
        """If `peer_id` is an ancestor of `from_id`, name the loop.

        Revisiting a node is not in itself a cycle — a diamond revisits
        too, and reporting every diamond as a cycle would bury the real
        ones. Only an edge back to an *ancestor* closes a loop.
        """
        chain = [from_id]
        seen = {from_id}
        cur = parent.get(from_id)
        while cur is not None and cur not in seen:
            chain.append(cur)
            seen.add(cur)
            if cur == peer_id:
                break
            cur = parent.get(cur)
        if peer_id not in chain:
            return None
        idx = chain.index(peer_id)
        loop = list(reversed(chain[:idx + 1]))
        return [ref_of.get(i, str(i)) for i in loop]


# ── bridges ──────────────────────────────────────────────────────────
#
# A bridge reads the typed table a graph edge was projected from, for
# the cases where the edge is measurably incomplete. Each returns a
# plain dict and is reported in its own section — never merged into the
# graph results, because that would make the graph look more complete
# than it is.

def bridge_history(slug: str, path: str, graph_commit_refs: Set[str],
                   limit: int) -> Dict[str, Any]:
    """Commits that touched `path` per vcs_file_states.

    Authoritative in the DB's own terms (`vcs_file_states` is what the
    commit path writes), so this is the measurement that quantifies the
    `contains` shortfall *for this path* rather than in aggregate.
    """
    from db_utils import query_all
    rows = query_all(
        """SELECT c.commit_hash, c.commit_message, c.commit_timestamp,
                  v.change_type
             FROM vcs_file_states v
             JOIN vcs_commits c ON c.id = v.commit_id
             JOIN projects p ON p.id = c.project_id
            WHERE p.slug = ? AND v.file_path = ?
            ORDER BY c.commit_timestamp DESC
            LIMIT ?""",
        (slug, path, limit + 1))
    truncated = len(rows) > limit
    rows = rows[:limit]
    missing = [r for r in rows
               if f"Commit/{slug}/{r['commit_hash']}" not in graph_commit_refs]
    return {
        'source': 'vcs_file_states',
        'certainty': CERTAIN,
        'commits': [
            {
                'hash': r['commit_hash'],
                'message': (r['commit_message'] or '').split('\n')[0][:72],
                'at': r['commit_timestamp'],
                'change_type': r['change_type'],
                'in_graph': f"Commit/{slug}/{r['commit_hash']}"
                            in graph_commit_refs,
            }
            for r in rows
        ],
        'commits_missing_from_graph': len(missing),
        'truncated': truncated,
        'gap': 'contains-loses-deletions',
    }


def bridge_agent(slug: str, path: str) -> Dict[str, Any]:
    """Edit intents on `path`, and whether their session is still live.

    This is the missing File leg of the EditIntent span. The question
    "is another agent editing this file right now" has no graph answer
    at all; this is the whole of it.
    """
    from db_utils import query_all
    rows = query_all(
        """SELECT ei.id, ei.status, ei.author, ei.description,
                  ei.created_at, ei.applied_at, ei.base_revision,
                  ei.patch_summary,
                  s.id AS session_id, s.name AS session_name,
                  s.ended_at
             FROM edit_intents ei
             JOIN projects p ON p.id = ei.project_id
             LEFT JOIN vcs_sessions s ON s.id = ei.session_id
            WHERE p.slug = ? AND ei.file_path = ?
            ORDER BY ei.created_at DESC
            LIMIT 50""",
        (slug, path))
    live = [r for r in rows
            if r['status'] == 'proposed' and r['session_id'] is not None
            and r['ended_at'] is None]
    return {
        'source': 'edit_intents',
        'certainty': CERTAIN,
        'intents': [
            {
                'id': r['id'],
                'status': r['status'],
                'author': r['author'],
                'description': r['description'],
                'created_at': r['created_at'],
                'base_revision': r['base_revision'],
                'patch_summary': r['patch_summary'],
                'session': (f"#{r['session_id']} {r['session_name'] or ''}"
                            .strip() if r['session_id'] else None),
                'session_active': (r['session_id'] is not None
                                   and r['ended_at'] is None),
            }
            for r in rows
        ],
        'open_on_live_session': len(live),
        'gap': 'no-editintent-file-edge',
    }


def bridge_deploy(slug: str, commit_hashes: Sequence[str]) -> Dict[str, Any]:
    """deployment_history rows for the implicated commits.

    Prints `target_name` verbatim and says whether it resolves to a
    Machine entity, because the `targets` edge fires on 1 deployment in
    537 and an empty machine list would otherwise read as "deployed
    nowhere".
    """
    from db_utils import query_all
    if not commit_hashes:
        return {'source': 'deployment_history', 'certainty': LIKELY,
                'deployments': [], 'gap': 'targets-is-mostly-absent'}
    marks = ','.join('?' for _ in commit_hashes)
    rows = query_all(
        f"""SELECT dh.id, dh.target_name, dh.status, dh.deployment_type,
                   dh.commit_hash, dh.started_at, dh.completed_at,
                   (SELECT COUNT(*) FROM entities m
                     WHERE m.kind='Machine' AND m.external_ref =
                           dh.target_name) AS target_is_machine
              FROM deployment_history dh
              JOIN projects p ON p.id = dh.project_id
             WHERE p.slug = ? AND dh.commit_hash IN ({marks})
             ORDER BY dh.started_at DESC
             LIMIT 50""",
        tuple([slug] + list(commit_hashes)))
    return {
        'source': 'deployment_history',
        'certainty': LIKELY,
        'deployments': [
            {
                'id': r['id'],
                'target_name': r['target_name'],
                'target_resolves_to_machine': bool(r['target_is_machine']),
                'status': r['status'],
                'type': r['deployment_type'],
                'commit_hash': r['commit_hash'],
                'started_at': r['started_at'],
            }
            for r in rows
        ],
        'unresolved_targets': sum(1 for r in rows
                                  if not r['target_is_machine']),
        'gap': 'targets-is-mostly-absent',
    }


def bridge_reports(report_refs: Sequence[str],
                   commit_hashes: Sequence[str]) -> Dict[str, Any]:
    """Confidence for each Report reached, from report_implementations.

    The `motivated` edge carries no confidence, and 87 of 91 links are
    auto-detected from commit-message prose.

    Constrained to the *implicated* commits, not every commit the report
    ever linked to. Without the constraint a report that touched forty
    commits printed all forty, which reads as forty findings when the
    analysis found one.
    """
    from db_utils import query_all
    empty = {'source': 'report_implementations', 'certainty': CERTAIN,
             'links': [], 'other_links': 0,
             'gap': 'motivated-is-auto-detected'}
    if not report_refs or not commit_hashes:
        return empty
    rmarks = ','.join('?' for _ in report_refs)
    cmarks = ','.join('?' for _ in commit_hashes)
    params = tuple(report_refs) + tuple(commit_hashes)
    rows = query_all(
        f"""SELECT report_path, commit_hash, confidence, note, linked_at
              FROM report_implementations
             WHERE report_path IN ({rmarks})
               AND commit_hash IN ({cmarks})
             ORDER BY linked_at DESC LIMIT 50""",
        params)
    total = query_all(
        f"""SELECT COUNT(*) AS n FROM report_implementations
             WHERE report_path IN ({rmarks})""",
        tuple(report_refs))
    return {
        'source': 'report_implementations',
        'certainty': CERTAIN,
        'links': [dict(r) for r in rows],
        'other_links': max(0, total[0]['n'] - len(rows)),
        'auto_detected': sum(1 for r in rows
                             if r['confidence'] == 'auto-detected'),
        'gap': 'motivated-is-auto-detected',
    }


def bridge_textual(slug: str, path: str, limit: int) -> Dict[str, Any]:
    """Files whose current content mentions this module by import name.

    The mitigation for `imports-module-level-only`, run rather than
    merely recommended — but kept in its own labelled section with
    certainty `possible`, because a substring match is not a parse. A
    comment, a docstring and a real import are indistinguishable here.

    Only meaningful for Python paths; returns `applicable: False`
    otherwise rather than a misleading empty list.
    """
    from db_utils import query_all, like_escape
    if not path.endswith('.py'):
        return {'source': 'file_contents (substring)', 'applicable': False,
                'certainty': POSSIBLE, 'mentions': [],
                'reason': 'textual import probe is Python-only',
                'gap': 'imports-module-level-only'}
    stem = path.rsplit('/', 1)[-1][:-3]
    if stem == '__init__':
        parts = path.split('/')
        stem = parts[-2] if len(parts) > 1 else stem
    if not stem:
        return {'source': 'file_contents (substring)', 'applicable': False,
                'certainty': POSSIBLE, 'mentions': [],
                'reason': 'could not derive a module name',
                'gap': 'imports-module-level-only'}
    needle = f"%{like_escape(stem)}%"
    rows = query_all(
        """SELECT pf.file_path
             FROM project_files pf
             JOIN projects p ON p.id = pf.project_id
             JOIN file_contents fc ON fc.file_id = pf.id AND fc.is_current = 1
             JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
            WHERE p.slug = ?
              AND pf.file_path LIKE '%.py'
              AND pf.file_path <> ?
              AND cb.content_text LIKE ? ESCAPE '\\'
            ORDER BY pf.file_path
            LIMIT ?""",
        (slug, path, needle, limit + 1))
    truncated = len(rows) > limit
    return {
        'source': 'file_contents (substring)',
        'applicable': True,
        'certainty': POSSIBLE,
        'module_name': stem,
        'mentions': [r['file_path'] for r in rows[:limit]],
        'truncated': truncated,
        'note': ("substring match on the module stem — a comment and a "
                 "real import are indistinguishable here"),
        'gap': 'imports-module-level-only',
    }


# ── freshness ────────────────────────────────────────────────────────

def adapter_freshness() -> Dict[str, Optional[str]]:
    """Last recorded run per ingest adapter.

    Printed with every report because a layer is only as fresh as the
    adapter that wrote it, and `summary`'s ok/err counts are cumulative
    over all time — they answer a different question.
    """
    from db_utils import query_all
    rows = query_all(
        "SELECT adapter, MAX(started_at) AS last_run "
        "FROM ingestion_runs GROUP BY adapter")
    return {r['adapter']: r['last_run'] for r in rows}


# ── recommendations ──────────────────────────────────────────────────

def _recommend(slug: str, seeds: Sequence[Seed], nodes: Sequence[Node],
               bridges: Dict[str, Any],
               freshness: Dict[str, Optional[str]]) -> List[Recommendation]:
    """Checks that would settle what this analysis could only suggest.

    Each one is tied to something actually reached, so the list shrinks
    to nothing on a small result instead of printing a fixed liturgy.
    """
    recs: List[Recommendation] = []
    kinds = {}
    for n in nodes:
        kinds.setdefault(n.kind, []).append(n)

    files = [n for n in kinds.get('File', []) if n.layer == 'code']
    if files or kinds.get('Symbol'):
        recs.append(Recommendation(
            command=f"templedb test {slug} --snapshot",
            why=(f"{len(kinds.get('Symbol', []))} symbol(s) and "
                 f"{len(files)} file(s) are implicated statically; a run "
                 f"pinned to a snapshot is the only evidence that earns "
                 f"a revision"),
            layer='code'))

    machines = kinds.get('Machine', [])
    for m in machines:
        recs.append(Recommendation(
            command=f"templedb reconcile machine {m.ref}",
            why=("reached through the deploy/build layer; only reconcile "
                 "probes the machine itself"),
            layer='deploy'))
    unresolved = bridges.get('deploy', {}).get('unresolved_targets', 0)
    if unresolved:
        recs.append(Recommendation(
            command="templedb reconcile machine all",
            why=(f"{unresolved} deployment target(s) are environment "
                 f"names that resolve to no Machine entity, so the "
                 f"deploy layer cannot name the hosts"),
            layer='deploy'))

    claims = kinds.get('Claim', [])
    if claims:
        head = claims[0]
        recs.append(Recommendation(
            command=f"templedb claims explain {head.ref}",
            why=(f"{len(claims)} claim(s) are scoped to an implicated "
                 f"commit; explain shows every route and defeater"),
            layer='evidence'))
    violated = [n for n in kinds.get('InvariantCheck', [])
                if (n.label or '').endswith(('violated', 'error'))]
    if violated:
        names = sorted({(n.label or '').rsplit(' ', 1)[0]
                        for n in violated})[:3]
        for name in names:
            recs.append(Recommendation(
                command=f"templedb doctor history --check {name}",
                why="an implicated claim rests on a check that is not ok",
                layer='evidence'))

    live = bridges.get('agent', {}).get('open_on_live_session', 0)
    if live:
        recs.append(Recommendation(
            command=f"templedb vcs status {slug} --all",
            why=(f"{live} proposed edit intent(s) on this path belong to "
                 f"a session that has not ended — editing it now risks "
                 f"an intent conflict"),
            layer='agent'))

    missing = bridges.get('history', {}).get('commits_missing_from_graph', 0)
    if missing:
        recs.append(Recommendation(
            command="templedb ingest git",
            why=(f"{missing} commit(s) touched this path without a "
                 f"`contains` edge in the graph; re-projecting may close "
                 f"part of the gap (deleted paths will not close)"),
            layer='history'))

    if bridges.get('textual', {}).get('applicable') and \
            not any(n.kind == 'File' and 'imports' in
                    [h.relation for h in n.path] for n in nodes):
        mentions = bridges['textual']['mentions']
        if mentions:
            recs.append(Recommendation(
                command=f"templedb search content "
                        f"'{bridges['textual']['module_name']}'",
                why=(f"zero inbound `imports` edges but "
                     f"{len(mentions)} file(s) mention the module by "
                     f"name — the import is probably function-local"),
                layer='code'))

    seed_paths = [s for s in seeds if s.kind == 'File']
    if seed_paths and any(s.ref.endswith(('.ts', '.tsx', '.js', '.jsx'))
                          for s in seed_paths):
        recs.append(Recommendation(
            command="templedb ingest scip",
            why=(f"the code layer for TypeScript comes from the scip "
                 f"adapter, last run {freshness.get('scip')}"),
            layer='code'))

    for s in seeds:
        if not s.exists:
            recs.append(Recommendation(
                command=f"templedb entity search {s.ref.rsplit('/', 1)[-1]}",
                why=f"seed {s.qualified} is not in the graph: {s.note}",
                layer='code'))
    return recs


# ── entry point ──────────────────────────────────────────────────────

def analyze(slug: str,
            path: Optional[str] = None,
            *,
            symbol: Optional[str] = None,
            commit: Optional[str] = None,
            entity: Optional[str] = None,
            diff: Optional[str] = None,
            depth: int = 4,
            fanout: int = 12,
            node_budget: int = 400,
            layers: Optional[Sequence[str]] = None,
            bridges: bool = True,
            bridge_limit: int = 25) -> ImpactResult:
    """Analyse the impact of a change at one or more seeds.

    Exactly one seed *form* is required (`path`, `symbol`, `commit`,
    `entity` or `diff`); `diff` expands to many File seeds. Unknown
    layer names raise rather than silently filtering everything out,
    because a typo'd `--layer` that returns nothing is indistinguishable
    from a real empty result.
    """
    from db_utils import query_one

    started = time.perf_counter()
    if layers:
        bad = sorted(set(layers) - set(LAYERS))
        if bad:
            raise ValueError(
                f"unknown layer(s): {', '.join(bad)}. "
                f"Known: {', '.join(LAYERS)}")
    layer_set = set(layers) if layers else None

    seeds: List[Seed] = []
    seed_notes: List[str] = []
    if diff:
        paths, notes = changed_paths(slug, diff)
        seed_notes.extend(notes)
        for p in paths:
            seeds.append(resolve_path_seed(slug, p))
        if not paths:
            seed_notes.append(
                f"no tracked file in {diff} differs from the DB snapshot")
    if path:
        seeds.append(resolve_path_seed(slug, path))
    if symbol:
        seeds.append(resolve_symbol_seed(slug, symbol))
    if commit:
        seeds.append(resolve_commit_seed(slug, commit))
    if entity:
        seeds.append(resolve_entity_seed(entity))
    if not seeds:
        raise ValueError(
            "give one of: a path, --symbol, --commit, --entity or --diff")

    resolved: List[Tuple[int, Seed]] = []
    for s in seeds:
        row = query_one(
            "SELECT id FROM entities WHERE kind=? AND external_ref=?",
            (s.kind, s.ref))
        if row:
            resolved.append((row['id'], s))

    # Computed from RULES and the seed kinds before any query runs, so
    # it is equally valid whether the walk comes back empty because the
    # filter closed the only route in or because the graph is genuinely
    # empty there. Those two cases are indistinguishable downstream, and
    # conflating them is how a filtered query reads as a finding.
    reachability = layer_reachability([s.kind for s in seeds], layer_set)

    walk_started = time.perf_counter()
    walker = _Walker(depth=depth, fanout=fanout, node_budget=node_budget,
                     layers=layer_set)
    nodes = walker.walk(resolved) if resolved else []
    walk_ms = (time.perf_counter() - walk_started) * 1000.0

    # ---- bridges ----------------------------------------------------
    # Timed separately from the walk because they are not comparable: a
    # graph hop is two indexed lookups and the textual bridge is a LIKE
    # over every current blob in the project. Reporting one number for
    # both would make the graph traversal look slow for a cost it does
    # not incur.
    bridge_started = time.perf_counter()
    bridge_out: Dict[str, Any] = {}
    file_seeds = [s for s in seeds if s.kind == 'File']
    commit_refs = {n.qualified for n in nodes if n.kind == 'Commit'}
    commit_refs |= {s.qualified for s in seeds if s.kind == 'Commit'}
    commit_hashes = [r.split('/', 2)[-1] for r in commit_refs]
    if bridges:
        if file_seeds and (not layer_set or 'history' in layer_set):
            bridge_out['history'] = bridge_history(
                slug, file_seeds[0].ref.split('/', 1)[1], commit_refs,
                bridge_limit)
        if file_seeds and (not layer_set or 'agent' in layer_set):
            bridge_out['agent'] = bridge_agent(
                slug, file_seeds[0].ref.split('/', 1)[1])
        if not layer_set or 'deploy' in layer_set:
            bridge_out['deploy'] = bridge_deploy(slug, commit_hashes[:40])
        if not layer_set or 'report' in layer_set:
            bridge_out['reports'] = bridge_reports(
                [n.ref for n in nodes if n.kind == 'Report'],
                commit_hashes[:40])
        if file_seeds and (not layer_set or 'code' in layer_set):
            bridge_out['textual'] = bridge_textual(
                slug, file_seeds[0].ref.split('/', 1)[1], bridge_limit)
    bridge_ms = (time.perf_counter() - bridge_started) * 1000.0

    freshness = adapter_freshness()

    # ---- gaps actually in play --------------------------------------
    gap_codes: Set[str] = set()
    for n in nodes:
        gap_codes.update(n.gaps())
    for b in bridge_out.values():
        if isinstance(b, dict) and b.get('gap'):
            gap_codes.add(b['gap'])
    # Two gaps always apply when their layer was walked at all: one
    # because absence is the symptom (nothing to attach it to), one
    # because it is a property of ingest rather than of any edge.
    if not layer_set or 'agent' in layer_set:
        gap_codes.add('no-editintent-file-edge')
    gap_codes.add('graph-is-a-projection')
    if file_seeds and any(s.ref.endswith(('.ts', '.tsx', '.js', '.jsx'))
                          for s in file_seeds):
        gap_codes.add('scip-is-stale')
    if (not layer_set or 'code' in layer_set) and file_seeds \
            and not any(h.relation == 'imports'
                        for n in nodes for h in n.path):
        gap_codes.add('imports-module-level-only')
    gap_list = [GAPS[c] for c in sorted(gap_codes) if c in GAPS]

    recs = _recommend(slug, seeds, nodes, bridge_out, freshness)

    # An unreachable layer the caller explicitly asked for is the one
    # case where the fix is a flag rather than an investigation, so it
    # earns a command rather than only a notice.
    if layer_set:
        for u in reachability['unreachable']:
            if not u['requires']:
                continue
            extra = ' '.join(f"--layer {r}" for r in u['requires'])
            recs.append(Recommendation(
                command=f"templedb impact {slug} … {extra}",
                why=(f"`{u['layer']}` was requested but cannot be entered "
                     f"under this filter: {u['reason']}"),
                layer=u['layer']))

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    stats = {
        'seeds': len(seeds),
        'seeds_resolved': len(resolved),
        'nodes': len(nodes),
        'edges': sum(1 for n in nodes if n.path),
        'cycles': len(walker.cycles),
        'graph_queries': walker.queries,
        'elapsed_ms': round(elapsed_ms, 2),
        'walk_ms': round(walk_ms, 2),
        'bridge_ms': round(bridge_ms, 2),
        'ms_per_graph_query': (round(walk_ms / walker.queries, 3)
                               if walker.queries else None),
        'depth': depth,
        'fanout': fanout,
        'node_budget': node_budget,
        'layers': sorted(layer_set) if layer_set else list(LAYERS),
        'seed_notes': seed_notes,
    }
    return ImpactResult(
        seeds=seeds, nodes=nodes, cycles=walker.cycles,
        truncation=walker.truncation, gaps=gap_list, freshness=freshness,
        recommendations=recs, stats=stats, bridges=bridge_out,
        reachability=reachability,
    )
